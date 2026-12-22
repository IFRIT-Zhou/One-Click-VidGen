"""Native Tela subprocess worker. Filename retained for existing Launcher fingerprints."""
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import time

from .local_tela import ROOT, RECIPES, canonical, command, layout, require_ready


def _tela_event(line):
    """Recognize native CLI milestones, never relay log text (paths, prompts) to an agent."""
    line = re.sub(rb"\x1b\[[0-9;?]*[a-zA-Z]", b"", line).strip().lower()
    line = line.removeprefix(b".:=#").strip().removeprefix(b"[tela:perf]").strip()
    step = re.match(rb"(?:phase=\w+ .*?)?step[= ]+(\d{1,3})/(\d{1,3})\b", line)
    if step:
        current, total = map(int, step.groups())
        if 0 < current <= total:
            return "sampling", f"本地 Tela · 采样步骤 {current}/{total}"
    if re.match(rb"decod(?:e|ing)(?:\s|$)", line):
        return "decoding", "本地 Tela · 解码画面"
    if re.match(rb"encod(?:e|ing)(?:\s|$)", line):
        return "loading", "本地 Tela · 编码参考素材"
    if re.match(rb"(?:loaded |loading |load:|active config:)", line):
        return "loading", "本地 Tela · 加载模型"
    if line.startswith(b"sfumato") and b"ready in " in line:
        return "loading", "本地 Tela · 引擎已就绪"
    return None


class _TelaProgress:
    """An alive monitor is not evidence of another sampling step."""
    def __init__(self, publish):
        self.publish = publish
        self.last_event = None
        self.next_heartbeat = 0
        self.offset = 0
        self.partial = b""

    def report(self, phase, message):
        now = time.monotonic()
        event = phase, message
        if self.last_event != event:
            self.last_event = event
            self.last_progress_at = time.time()
        elif now < self.next_heartbeat:
            return
        self.next_heartbeat = now + 5
        try:
            self.publish(phase=phase, progress=message, heartbeat_at=time.time(),
                         last_progress_at=self.last_progress_at)
        except OSError:
            # The status file can be locked briefly on Windows. Retry on the
            # next heartbeat instead of killing a healthy child for telemetry.
            pass

    def heartbeat(self):
        if self.last_event:
            self.report(*self.last_event)

    def read_log(self, path):
        # Tail only the current child's output. Redirected CLI output can be
        # buffered or unavailable on Windows; do not infer progress from time.
        try:
            with path.open("rb") as stream:
                stream.seek(self.offset)
                data = stream.read(65536)
                self.offset = stream.tell()
        except OSError:
            return
        if not data:
            return
        lines = re.split(rb"[\r\n]", self.partial + data)
        self.partial = lines.pop()[-512:]
        for line in reversed(lines):
            event = _tela_event(line)
            if event:
                self.report(*event)
                break


def _run(argv, env, work, stop, timeout):
    stop()
    deadline = time.monotonic() + timeout
    with (work / "run.log").open("wb") as log, subprocess.Popen(
            argv, env=env, cwd=work, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        try:
            while child.poll() is None:
                stop()
                if time.monotonic() >= deadline:
                    raise TimeoutError("本地 Tela 生成超时，已停止，可重新生成")
                try:
                    child.wait(timeout=.25)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    stop()
    if child.returncode:
        with (work / "run.log").open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 2400))
            detail = stream.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"本地 {Path(argv[0]).name} 失败（{child.returncode}）：{detail[-750:]}")


def _reference_audio_command(ffmpeg, audio_path, frames):
    # Tela renders whole 24 fps frame groups, not the narration's exact length.
    # An undersized reference can make H3 repeat speech mid-sentence. Pad only
    # the temporary input at the tail; never stretch or trim the source WAV.
    samples = frames * 48000 // 24
    return [*ffmpeg, "-i", str(audio_path.resolve()), "-vn", "-af",
            f"aresample=48000,apad=whole_len={samples}", "-c:a", "pcm_s16le", "voice.wav"]


def render(profile_id, *, prompt, image_path, duration, dimensions, output_path,
           seed=-1, audio_path=None, reference_audio_lipsync=False, should_stop=None, progress=None,
           deliver_original_voice=False, tela_progress=None):
    from .managed_comfyui import standalone_gpu_lease

    monitor = _TelaProgress(tela_progress) if tela_progress else None

    def stop():
        if should_stop and should_stop():
            raise InterruptedError("本地 Tela 生成已停止")
        if monitor:
            monitor.heartbeat()

    stop()
    require_ready()
    if not prompt.strip() or not image_path.is_file() or (audio_path and not audio_path.is_file()):
        raise ValueError("请检查 Tela 提示词、核心图和本镜配音是否齐备")
    width, height = dimensions
    (w, h), _, frames = layout(width, height, duration)
    if progress:
        progress("等待本机显卡 · Tela " + RECIPES[canonical(profile_id)])
    if monitor:
        monitor.report("waiting_gpu", "本地 Tela · 等待本机显卡")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wait_options = {"on_wait": monitor.heartbeat} if monitor else {}
    with standalone_gpu_lease(cancelled=should_stop, timeout=7200, **wait_options), tempfile.TemporaryDirectory(
            prefix="tela_", dir=output_path.parent) as tmp:
        if monitor:
            monitor.report("preparing", "本地 Tela · 准备参考素材")
        work = Path(tmp).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("TELA_")}
        env.update(TELA_CACHE=str(work / "cache"), TELA_MODELS=str(ROOT / "models/tela"),
                   COMFYUI_MODELS="off", TEMP=str(work), TMP=str(work))
        binary = ROOT / "tools/ffmpeg/bin/ffmpeg.exe"
        ffmpeg = [str(binary if binary.is_file() else shutil.which("ffmpeg") or "ffmpeg"),
                  "-nostdin", "-v", "error", "-n"]
        vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x141923,setsar=1")
        _run([*ffmpeg, "-i", str(image_path.resolve()), "-vf", vf, "-frames:v", "1", "ref.png"],
             env, work, stop, 60)
        if audio_path and reference_audio_lipsync:
            _run(_reference_audio_command(ffmpeg, audio_path, frames), env, work, stop, 60)
        elif audio_path:
            shutil.copyfile(audio_path, work / "voice.wav")
        (work / "prompt.txt").write_text(prompt, encoding="utf-8")
        if progress:
            progress(f"Tela {RECIPES[canonical(profile_id)]} · {width} × {height} · {frames} 帧"
                     + (" · 使用本镜配音" if audio_path else ""))

        def poll_engine():
            stop()
            monitor.read_log(work / "run.log")

        if monitor:
            monitor.report("unknown", "本地 Tela · 等待引擎报告阶段，当前进度未知")
        _run(command(profile_id, width, height, duration,
                     seed if seed >= 0 else secrets.randbits(32), bool(audio_path)), env, work,
             poll_engine if monitor else stop, 7200)
        if monitor:
            monitor.report("packaging", "本地 Tela · 封装视频" + ("与原配音" if deliver_original_voice else ""))
        # Project export mixes its own narration. Standalone clips must instead
        # carry the unpadded recording, never the model's generated voice.
        video_filter = f"crop={width}:{height},setsar=1"
        if deliver_original_voice:
            # FFmpeg 7 can write a zero-duration last frame after trim. Keep the
            # native Tela 24 fps so the picture covers the entire unpadded voice.
            audio_args = ["-i", str(audio_path.resolve()), "-map", "0:v:0", "-map", "1:a:0",
                          "-c:a", "aac", "-b:a", "192k", "-r:v", "24", "-fps_mode:v", "cfr"]
            video_filter += f",trim=duration={duration:.8f},setpts=PTS-STARTPTS"
        else:
            audio_args = ["-map", "0:v:0", "-map", "0:a?", "-c:a", "copy"]
        _run([*ffmpeg, "-xerror", "-i", "raw.mp4", *audio_args,
              "-map_metadata", "-1", "-vf", video_filter,
              "-c:v", "libx264", "-crf", "12", "-preset", "veryfast", "-threads", "5",
              "-movflags", "+faststart", "result.mp4"], env, work, stop, 300)
        stop()
        result = work / "result.mp4"
        if not result.is_file() or not result.stat().st_size:
            raise RuntimeError("Tela 未输出有效视频，请检查引擎环境")
        result.replace(output_path)
