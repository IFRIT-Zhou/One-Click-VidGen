"""Native Tela subprocess worker. Filename retained for existing Launcher fingerprints."""
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time

from .local_tela import ROOT, RECIPES, canonical, command, layout, require_ready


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
           seed=-1, audio_path=None, reference_audio_lipsync=False, should_stop=None, progress=None):
    from .managed_comfyui import standalone_gpu_lease

    def stop():
        if should_stop and should_stop():
            raise InterruptedError("本地 Tela 生成已停止")

    stop()
    require_ready()
    if not prompt.strip() or not image_path.is_file() or (audio_path and not audio_path.is_file()):
        raise ValueError("请检查 Tela 提示词、核心图和本镜配音是否齐备")
    width, height = dimensions
    (w, h), _, frames = layout(width, height, duration)
    if progress:
        progress("等待本机显卡 · Tela " + RECIPES[canonical(profile_id)])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with standalone_gpu_lease(cancelled=should_stop, timeout=7200), tempfile.TemporaryDirectory(
            prefix="tela_", dir=output_path.parent) as tmp:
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
        _run(command(profile_id, width, height, duration,
                     seed if seed >= 0 else secrets.randbits(32), bool(audio_path)), env, work, stop, 7200)
        _run([*ffmpeg, "-xerror", "-i", "raw.mp4", "-map", "0:v:0", "-map", "0:a?",
              "-map_metadata", "-1", "-c:a", "copy", "-vf", f"crop={width}:{height},setsar=1",
              "-c:v", "libx264", "-crf", "12", "-preset", "veryfast", "-threads", "5",
              "-movflags", "+faststart", "result.mp4"], env, work, stop, 300)
        stop()
        result = work / "result.mp4"
        if not result.is_file() or not result.stat().st_size:
            raise RuntimeError("Tela 未输出有效视频，请检查引擎环境")
        result.replace(output_path)
