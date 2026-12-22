"""单项工具：不建项目，直接拿结果（给智能体在自己的流程里调用）。

第一项：独立配音——给一段文字和音色，返回整段 WAV、实际时长和逐句起止时间。
- POST /api/agent/tools/tts                  开始配音（后台运行）
- GET  /api/agent/tools/tts/{task_id}        查看进度与结果（含逐句时间）
- GET  /api/agent/tools/tts/{task_id}/audio  下载整段音频
- POST /api/agent/tools/tts/{task_id}/cancel 停止
- POST /api/agent/tools/tts/{task_id}/resume 继续中断或结果不明的任务（不重复付费）
- GET  /api/agent/tools/voices               可用的配音引擎与音色
引擎与项目里的配音相同（IndexTTS-2.5 本机、Drama 3、Qwen 云端、集群），只是不写任何项目。
文件放在 workspace/agent_work/<用户>/tools/tts/<任务>/；任务按用户隔离。

付费安全：
- 所有分段在受理前算好，超出引擎或集群限制直接拒绝（不默默拆成多笔付费请求）；
- 集群任务用固定的幂等键并保存远端任务号，重启后继续查询同一任务；
- Qwen 逐段落盘，提交前留标记；提交后结果不明的段落不会自动重发，需调用方明确同意。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
import wave
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import require_user
from .qwen_tts import QWEN_VOICES, UNSUPPORTED_DIRECTION, model_for_voice, voice_supports_instructions

router = APIRouter(prefix='/api/agent/tools')
PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORK_ROOT = PROJECT_ROOT / 'workspace' / 'agent_work'
ENGINES = ('indextts25', 'drama3', 'qwen', 'cluster')
PAID_ENGINES = {'qwen', 'cluster'}  # local engines use this computer's GPU and cost nothing
LOCAL_ENGINES = {'indextts25', 'drama3'}
MAX_TEXT = 3000
MAX_SENTENCES = 80
QWEN_MAX_BYTES = 540        # same safe payload size as project Qwen dubbing (endpoint ceiling 600)
CLUSTER_MAX_CHUNKS = 20     # one cluster job holds at most 20 chunks
CLUSTER_MAX_CHUNK_CHARS = 1000
CLUSTER_MAX_TOTAL_CHARS = 5000
DRAMA3_MAX_REFERENCE_BYTES = 1500
CLUSTER_TERMINAL = {'failed', 'cancelled', 'expired'}
_TASK_ID = re.compile(r'^tts_[a-f0-9]{16}$')
_DESIGNED_VOICE = re.compile(r'designed:vd_[a-f0-9]{16}')
_ACTIVE: dict[tuple[int, str], dict] = {}
_LOCK = threading.RLock()  # also held while a resume re-reads state and claims the task (no network inside)
_LOCAL_GPU = threading.Condition()
_GPU_QUEUE: list[tuple[int, str]] = []  # head owns this tool's single local slot


class TtsRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=MAX_TEXT, description='要配音的文字；按句号、问号、感叹号、分号和换行切句')
    paragraph_ids: list[str] = Field(default_factory=list, max_length=MAX_SENTENCES,
        description='本机配音可给每个非空行指定一个唯一段落 ID；短句不会跨指定段落合并')
    split_clauses: bool = Field(default=False,
        description='仅本机：按逗号、冒号等额外分块合成，获得实测短语时间；可能影响连贯性，默认关闭')
    engine: Literal['indextts25', 'drama3', 'qwen', 'cluster'] = Field(
        description='indextts25/drama3 用本机显卡（不花钱）；qwen 用阿里云（个人 API，计费）；cluster 用 OCV 集群（号池积分，单次最多 20 句）')
    tts_voice_id: str = Field(default='', max_length=180,
                              description='indextts25/drama3 的参考音色：OCV 推荐音色 ocv:…（见 ocv_agent_tts_voices，不填用默认的男中音解说）、'
                                          '示例音色 voice_01.wav…，或 ocv_upload 回执的 result.data.asset.id 写成 upload:<id>。'
                                          '仅 Drama 3 可用本人审核通过的 designed:<id>，须确认本地复配授权')
    drama3_reference_text: str = Field(default='', max_length=2000,
                                       description='drama3：参考音频里说的原话（不超过 1500 字节）。不填时 OCV 用本机语音识别自动听写并记住')
    designed_reference_confirmed: bool = Field(default=False, strict=True,
        description='仅 Drama 3 复用本人设计音色：用户明确授权且服务条款允许时才传 true；自动使用试听 WAV 和原话')
    qwen_voice: str = Field(default='', max_length=80, description='qwen 的系统音色名（默认 Elias）或本人审核通过的 designed:<id>；不接受云端原始 ID')
    qwen_instructions: str = Field(default='', max_length=500, description='本句语气；仅用于 Qwen Audio 3.1 Flash 新音色或已审核的设计音色。默认 Elias 不支持。')
    cluster_voice_type: str = Field(default='', max_length=40, description='cluster 音色类型，见 ocv_cloud_voices')
    cluster_voice_id: str = Field(default='', max_length=200, description='cluster 音色 ID，见 ocv_cloud_voices')
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    volume: float = Field(default=1.0, ge=0.1, le=2.0)
    pitch: int = Field(default=0, ge=-12, le=12)
    emotion: str = Field(default='', max_length=200, description='IndexTTS-2.5 使用八维情绪名，集群按渠道支持；Drama 3 不支持情绪向量')
    emotion_weight: float = Field(default=0.65, ge=0, le=1)
    sentence_pause: float = Field(default=0.25, ge=0, le=2, description='句与句之间插入的静音秒数')


class RetakeSentence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    index: int = Field(ge=1, le=MAX_SENTENCES, strict=True)
    text: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT,
                             description='替换这句的文字（含标点），省略时重录原句')
    emotion: Literal['happy', 'angry', 'sad', 'afraid', 'disgusted', 'melancholic', 'surprised', 'calm'] | None = Field(
        default=None, description='仅本机 IndexTTS-2.5：用原音色、原话为单句试另一种情绪，不与改稿合用')
    emotion_weight: float | None = Field(default=None, ge=0, le=1, description='可随 emotion 指定强度，否则沿用原任务强度')


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    resend_unknown: bool = Field(default=False, description='仅 qwen：重新合成“提交后结果不明”的段落；可能对这几段重复计费')
    retake_sentences: list[RetakeSentence] = Field(default_factory=list, max_length=MAX_SENTENCES,
        description='仅已完成的本机配音：按 result.sentences 的 index（从 1 开始）补录，返回新的 task_id，保留原成品')
    start_generation: bool = Field(default=False, description=(
        '仅 cluster 且 resume_kind=first_submit 或 lookup 查找后 cluster_lookup 非空：用原请求号投递，可能是第一次付费提交'
        '（若原单其实存在只会找回、不会重复扣）；取得用户同意后传 true（创建时已计入预算，不再重复计）'))

    @model_validator(mode='after')
    def one_action(self):
        if 'retake_sentences' in self.model_fields_set and not self.retake_sentences:
            raise ValueError('补录时至少选择一句')
        if self.retake_sentences and (self.resend_unknown or self.start_generation):
            raise ValueError('本地补录不能同时请求付费重试')
        for item in self.retake_sentences:
            if item.emotion is not None or item.emotion_weight is not None:
                if not item.emotion or item.text is not None or len(self.retake_sentences) != 1:
                    raise ValueError('情绪试音须指定 emotion，一次只试一条原句，不改文字')
        if self.resend_unknown and self.start_generation:
            raise ValueError('resend_unknown（仅 Qwen）和 start_generation（仅集群）不能同时使用')
        return self


def cluster_submitted(state: dict) -> bool:
    """Whether a paid create request may have reached the cluster. A saved remote job id (also from
    older versions without the newer flags) is positive proof; a refusal that guarantees no job is not."""
    if state.get('remote_job_id'):
        return True
    return bool(state.get('cluster_submit_started')) and not state.get('cluster_submit_refused')


def resume_kind(state: dict) -> str:
    """continue: Qwen/local engines.
    query: the cluster job id is known; continuing only reads it.
    lookup: a create request may have been delivered but no id came back; continuing only searches the
            cluster's job list for the original request id (read-only) and never creates anything.
    first_submit: no job exists or it cannot be confirmed; continuing re-sends under the original request
            id (finds the job if it does exist, otherwise may be the first charge) and needs consent."""
    if state.get('engine') != 'cluster':
        return 'continue'
    if state.get('remote_job_id'):
        return 'query'
    if cluster_submitted(state):
        return 'lookup'  # always repeatable and read-only; re-sending needs start_generation after a lookup
    return 'first_submit'


def default_voice() -> str:
    """Reference voice when the caller names none: the same rule as manual and project dubbing."""
    from .indextts25_local import default_voice_id
    return default_voice_id()


def _script_rows(text: str, paragraph_ids: list[str]) -> list[dict]:
    """Keep a source character offset for each spoken character, even across merged short lines."""
    lines = [m for m in re.finditer(r'[^\n]+', text) if m.group().strip()]
    if paragraph_ids and (len(paragraph_ids) != len(lines) or len(set(paragraph_ids)) != len(lines)
                          or any(not p.strip() or p.strip() != p or len(p) > 100 for p in paragraph_ids)):
        raise ValueError('paragraph_ids 须和非空行一一对应，ID 不重复、无首尾空白，长度 1–100 字')
    rows = []
    for line_index, line in enumerate(lines):
        pid = paragraph_ids[line_index] if paragraph_ids else None
        offsets = [i for i in range(line.start(), line.end()) if text[i] != '\r']
        for match in re.finditer(r'[^。！？!?；;]+[。！？!?；;]*', line.group().replace('\r', '')):
            raw = match.group()
            part = raw.strip()
            if not re.search(r'[\w一-鿿]', part):
                continue
            start = match.start() + len(raw) - len(raw.lstrip())
            if not rows or rows[-1]['paragraph_id'] != pid or len(re.sub(r'\W', '', part)) >= 3:
                rows.append({'text': '', 'offsets': [], 'paragraph_id': pid})
            rows[-1]['text'] += part
            rows[-1]['offsets'].extend(offsets[start:start + len(part)])
        if pid and (not rows or rows[-1]['paragraph_id'] != pid):
            raise ValueError(f'段落 {pid} 没有可朗读的文字')
    return rows


def split_sentences(text: str) -> list[str]:
    return [row['text'] for row in _script_rows(text, [])]


def split_within(text: str, limit: int, measure=len) -> list[str]:
    """Pieces of one sentence, each measure() <= limit, cut after clause punctuation when possible.
    Joining the pieces gives back the sentence exactly."""
    if measure(text) <= limit:
        return [text]
    units = [u for u in re.split(r'(?<=[，,、：:；;。！？!?\s])', text) if u]
    pieces, current = [], ''
    for unit in units:
        while measure(unit) > limit:  # no punctuation inside: hard cut by size
            cut = len(unit)
            while cut > 1 and measure(unit[:cut]) > limit:
                cut -= 1
            if current:
                pieces.append(current)
                current = ''
            pieces.append(unit[:cut])
            unit = unit[cut:]
        if current and measure(current + unit) > limit:
            pieces.append(current)
            current = unit
        else:
            current += unit
    if current:
        pieces.append(current)
    if ''.join(pieces) != text or any(measure(p) > limit for p in pieces):
        raise RuntimeError('分段完整性检查失败')
    return pieces


def plan_chunks(sentences: list[str], engine: str, *, split_clauses=False) -> tuple[list[str], dict[int, list[int]]]:
    """Engine-safe synthesis chunks plus sentence -> chunk positions (1-based sentence index).
    Raises ValueError with an actionable message before anything is submitted."""
    if engine in LOCAL_ENGINES:
        from .tts_editor import _build_regeneration_plan
        try:
            chunks, positions, _ = _build_regeneration_plan({i: s for i, s in enumerate(sentences, 1)}, engine)
        except (OSError, ImportError, RuntimeError) as exc:
            raise ValueError(f'本机 {engine} 无法分段（可能未安装模型）：{exc}') from exc
        if split_clauses:
            refined, mapping = [], {}
            for i, indices in positions.items():
                start = len(refined)
                for idx in indices:
                    parts = re.split(r'(?<=[，,：:、])(?=\s*[^\s，,：:、])', chunks[idx])
                    refined.extend(parts if all(re.search(r'\w', p) for p in parts) else [chunks[idx]])
                mapping[i] = list(range(start, len(refined)))
            if len(refined) > max(160, len(chunks)):
                raise ValueError('短语合成块太多，请分批或关闭 split_clauses')
            return refined, mapping
        return chunks, positions
    if engine == 'qwen':
        limit, measure = QWEN_MAX_BYTES, (lambda value: len(value.encode('utf-8')))
    else:
        limit, measure = CLUSTER_MAX_CHUNK_CHARS, len
    chunks, positions = [], {}
    for index, sentence in enumerate(sentences, 1):
        pieces = split_within(sentence, limit, measure)
        positions[index] = list(range(len(chunks), len(chunks) + len(pieces)))
        chunks.extend(pieces)
    if engine == 'cluster':
        if len(chunks) > CLUSTER_MAX_CHUNKS:
            raise ValueError(f'集群配音单次最多 {CLUSTER_MAX_CHUNKS} 段，这段文字有 {len(sentences)} 句、'
                             f'{len(chunks)} 段；请分成每次不超过 {CLUSTER_MAX_CHUNKS} 句提交，或改用本机引擎')
        if sum(map(len, chunks)) > CLUSTER_MAX_TOTAL_CHARS:
            raise ValueError(f'集群配音单次最多 {CLUSTER_MAX_TOTAL_CHARS} 字，请分批提交')
    return chunks, positions


def _user(request: Request) -> int:
    return int(require_user(request)['id'])


def _folder(user: int, task_id: str) -> Path:
    if not _TASK_ID.fullmatch(task_id):
        raise HTTPException(400, '任务编号无效')
    return WORK_ROOT / str(user) / 'tools' / 'tts' / task_id


# ---------------------------------------------------------------- task state (shared with other tools)

STATE_LOCK = threading.RLock()  # every state.json reader and writer in this process


def read_json(path: Path) -> dict:
    for _attempt in range(20):
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
        except PermissionError:  # Windows: a writer is replacing the file right now
            time.sleep(0.05)
        except (OSError, ValueError):
            return {}
    return {}


def read_state(folder: Path) -> dict:
    with STATE_LOCK:
        return read_json(folder / 'state.json')


def write_state(folder: Path, **values):
    # Windows refuses to replace a file another thread is reading; serialize and retry briefly.
    with STATE_LOCK:
        state = {**read_json(folder / 'state.json'), **values, 'updated_at': time.time()}
        tmp = folder / f'.state-{uuid.uuid4().hex}.tmp'
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        for attempt in range(20):
            try:
                tmp.replace(folder / 'state.json')
                return
            except PermissionError:
                if attempt == 19:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.05)


_state, _write = read_state, write_state  # older names


# ---------------------------------------------------------------- audio helpers

def _wav_seconds(path: Path) -> float:
    with wave.open(str(path), 'rb') as audio:
        return audio.getnframes() / float(audio.getframerate())


def assemble(parts: list[Path], destination: Path, pause: float, *, frame_offsets=False) -> list[dict]:
    """Join sentence WAVs with silence between them; returns start/end of each sentence."""
    with wave.open(str(parts[0]), 'rb') as first:
        params = first.getparams()
    gap = b'\x00' * int(round(pause * params.framerate)) * params.nchannels * params.sampwidth
    timings = []
    with wave.open(str(destination), 'wb') as output:
        output.setparams(params)
        for index, part in enumerate(parts):
            with wave.open(str(part), 'rb') as audio:
                if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (
                        params.nchannels, params.sampwidth, params.framerate):
                    raise RuntimeError(f'第 {index + 1} 句音频格式不一致')
                frames = audio.readframes(audio.getnframes())
            if not frames:
                raise RuntimeError(f'第 {index + 1} 句音频为空')
            start = output.tell()
            output.writeframes(frames)
            end = output.tell()
            timing = {'start': round(start / params.framerate, 3), 'end': round(end / params.framerate, 3)}
            if frame_offsets:
                timing.update(start_frame=start, end_frame=end)
            timings.append(timing)
            if index + 1 < len(parts) and gap:
                output.writeframes(gap)
    return timings


def _audio_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as src:
        for data in iter(lambda: src.read(1024 * 1024), b''):
            h.update(data)
    return h.hexdigest()


def _copy_sentence(source: Path, dest: Path, row: dict):
    """Reuse the exact PCM, excluding the previous inter-sentence padding."""
    with wave.open(str(source), 'rb') as src, wave.open(str(dest), 'wb') as out:
        start, end = row['start_frame'], row['end_frame']
        if not 0 <= start < end <= src.getnframes():
            raise ValueError('原任务句级音频边界无效，请检查原文件')
        out.setparams(src.getparams())
        src.setpos(start)
        pcm = src.readframes(end - start)
        if len(pcm) != (end - start) * src.getnchannels() * src.getsampwidth():
            raise ValueError('原任务音频不完整')
        out.writeframes(pcm)


def _local_timeline(result, data, files, plan, positions, original):
    """Exact chunk spans come from WAVs, not transcription or interpolation."""
    rows = _script_rows(data.text, data.paragraph_ids)
    with wave.open(result['file'], 'rb') as output:
        rate = output.getframerate()
    result.update(sample_rate=rate, audio_sha256=_audio_digest(Path(result['file'])))
    paragraphs = {}
    for row, sentence in zip(rows, result['sentences']):
        index, offsets, pid = sentence['index'], row['offsets'], row['paragraph_id']
        sentence.update(char_start=offsets[0], char_end=offsets[-1] + 1, chunks=[])
        if pid:
            sentence['paragraph_id'] = pid
            para = paragraphs.setdefault(pid, {'paragraph_id': pid, 'start': sentence['start'],
                                                'char_start': sentence['char_start']})
            para.update(end=sentence['end'], char_end=sentence['char_end'])
        if original:
            old = original['sentences'][index - 1]
            start_delta = (sentence['start_frame'] - old['start_frame']) / rate
            end_delta = (sentence['end_frame'] - old['end_frame']) / rate
            sentence.update(retaken=index in positions, start_delta=round(start_delta, 6),
                            end_delta=round(end_delta, 6), duration_delta=round(end_delta - start_delta, 6))
        if index in positions:
            spans = []
            for p in positions[index]:
                with wave.open(str(files[p]), 'rb') as audio:
                    spans.append((plan['chunks'][p], audio.getnframes()))
        else:
            spans = [(c['text'], c['end_frame'] - c['start_frame']) for c in old['chunks']]
        char, frame = 0, sentence['start_frame']
        for text, count in spans:
            end_char, end_frame = char + len(text), frame + count
            if not text or count <= 0 or text != row['text'][char:end_char]:
                raise ValueError('配音分块与原稿不一致')
            sentence['chunks'].append(dict(text=text, char_start=offsets[char], char_end=offsets[end_char-1] + 1,
                start_frame=frame, end_frame=end_frame, start=round(frame / rate, 3), end=round(end_frame / rate, 3)))
            char, frame = end_char, end_frame
        if char != len(offsets) or frame != sentence['end_frame']:
            raise ValueError('配音分块未覆盖原稿或音频')
    if paragraphs:
        result['paragraphs'] = list(paragraphs.values())
    if original:
        result.update(retake_of=plan['retake_of'], duration_delta=result['sentences'][-1]['end_delta'])


class Cancelled(RuntimeError):
    pass


class UnknownOutcome(RuntimeError):
    """Paid submission may have happened but the result is not known; never resent automatically."""


def _check(task: dict):
    if task.get('cancelled'):
        raise Cancelled('已停止')


# ---------------------------------------------------------------- engines

def _local_command(data: TtsRequest, user: int, task_id: str, work: Path, chunks_path: Path,
                   *, preview: Path | None = None) -> list[str]:
    script = work / 'script.txt'
    script.write_text('\n'.join(json.loads(chunks_path.read_text(encoding='utf-8'))), encoding='utf-8')
    command = [sys.executable, str(PROJECT_ROOT / 'module1_agent_director.py'),
               '--text', str(script), '--job-id', f'{task_id}_agent_tool', '--tts-engine', data.engine,
               '--chunks-json', str(chunks_path), '--output-dir', str(work / 'output'),
               '--segment-archive-dir', str(work / 'segments'),
               '--tts-speed', str(data.speed), '--tts-volume', str(data.volume), '--tts-pitch', str(data.pitch),
               '--tts-parallelism', '1', '--user-id', str(user)]
    command += ['--tts-voice-id', data.tts_voice_id or default_voice()]
    if data.engine == 'drama3':
        if preview is not None:
            command += ['--tts-voice-path', str(preview)]
        command += ['--drama3-reference-text', data.drama3_reference_text]
    if data.emotion.strip():
        command += ['--tts-emotion', data.emotion.strip(), '--tts-emotion-weight', str(data.emotion_weight)]
    return command


def kill_tree(process: subprocess.Popen):
    """The director starts model processes of its own; stop all of them, not just the wrapper."""
    try:
        import psutil
        parent = psutil.Process(process.pid)
        children = parent.children(recursive=True)
        for item in [*children, parent]:
            try:
                item.kill()
            except psutil.Error:
                pass
        psutil.wait_procs([*children, parent], timeout=10)
    except Exception:  # noqa: BLE001 - fall back to the wrapper only
        if process.poll() is None:
            process.kill()


_COMPLETION = re.compile(r'^\[(?:DRAMA3|TTS_PROGRESS)\] (?:本地配音|配音进度) (\d+)/(\d+)(?: 完成|：)')


def _run_local(command: list[str], task: dict):
    process = subprocess.Popen(command, cwd=str(PROJECT_ROOT), env={**os.environ, 'PYTHONIOENCODING': 'utf-8'}, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding='utf-8', errors='replace',
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    task['process'] = process
    tail = []
    done = 0
    for line in process.stdout:
        tail = (tail + [line.rstrip()])[-20:]
        match = _COMPLETION.match(line)
        if match:
            current, total = map(int, match.groups())
            if total == task['total_chunks'] and done < current <= total:
                done = current
                try:
                    write_state(task['folder'], done_chunks=done, last_chunk_at=time.time(),
                                progress=f'本机合成已完成 {done}/{total} 段')
                except OSError:
                    # A missed progress update must not release the GPU slot while the child is alive.
                    pass
        if task.get('cancelled'):
            kill_tree(process)
    process.wait()
    _check(task)
    if process.returncode != 0:
        raise RuntimeError('配音进程失败：' + ' | '.join(t for t in tail[-5:] if t)[-600:])


def _manifest_files(work: Path, count: int) -> list[Path]:
    from .tts_editor import SEGMENT_MANIFEST
    generated = json.loads((work / 'segments' / SEGMENT_MANIFEST).read_text(encoding='utf-8')).get('segments') or []
    if len(generated) != count:
        raise RuntimeError('配音结果与分段计划不一致')
    return [work / 'segments' / str(row['filename']) for row in generated]


def _synthesize_local(folder: Path, user: int, task_id: str, data: TtsRequest, chunks: list[str], task: dict):
    work = folder / 'work'
    key = (user, task_id)
    task.update(folder=folder, total_chunks=len(chunks))
    write_state(folder, phase='waiting_gpu', resource=None, progress='等待本机显卡（单项配音一次只跑一条）')
    with _LOCAL_GPU:
        _GPU_QUEUE.append(key)
    try:
        with _LOCAL_GPU:
            while _GPU_QUEUE[0] != key:
                _check(task)
                _LOCAL_GPU.wait(timeout=.5)
        _check(task)
        preview = None
        if data.engine == 'drama3' and _DESIGNED_VOICE.fullmatch(data.tts_voice_id):
            # Recheck after waiting for the GPU. This is not an upload or an ASR request.
            preview, text = _drama_preview(data, user)
            write_state(folder, drama3_reference_text_used=text, drama3_reference_text_source='本人设计音色的试听原话')
            data = data.model_copy(update={'drama3_reference_text': text})
            _check(task)
        elif data.engine == 'drama3' and not data.drama3_reference_text.strip():
            write_state(folder, phase='transcribing', resource='local_gpu', progress='正在用本机语音识别听写参考音频里的原话（不花钱）')
            from .indextts25_local import load_indextts25_config, resolve_voice_reference
            from .voice_reference_text import reference_text_for
            voice = resolve_voice_reference(load_indextts25_config(), data.tts_voice_id or default_voice(), user_id=user)
            text = reference_text_for(voice, WORK_ROOT / str(user) / 'tools' / 'voice_texts')
            write_state(folder, drama3_reference_text_used=text, drama3_reference_text_source='本机语音识别')
            data = data.model_copy(update={'drama3_reference_text': text})
            _check(task)
        write_state(folder, phase='synthesizing', resource='local_gpu', progress=f'正在本机合成 {len(chunks)} 段')
        shutil.rmtree(work / 'segments', ignore_errors=True)
        _run_local(_local_command(data, user, task_id, work, work / 'chunks.json', preview=preview), task)
    finally:
        with _LOCAL_GPU:
            _GPU_QUEUE.remove(key)
            _LOCAL_GPU.notify_all()
    return _manifest_files(work, len(chunks))


CLUSTER_REFUSALS = {'Queue quota exceeded', 'Concurrent job quota exceeded'}  # raised before any job exists


def cluster_identity(client, user: int) -> dict | None:
    """Stable identity of the cluster account a request is sent from (no secrets): the cluster only
    de-duplicates a request id within one account, so lookups, re-sends and cancels must use it too."""
    try:
        session = client.sessions.get(user)
        account = _session_account(session)
        base = str(getattr(client.config, 'base_url', '') or '').rstrip('/')
    except Exception:  # noqa: BLE001
        return None
    if not account or not base:
        return None
    local, _, domain = str((session.user or {}).get('email') or '').partition('@')
    label = f'{local[:2]}***@{domain}' if domain and len(local) > 2 else f'账号 {account[:8]}'
    return {'account_id': account, 'base_url': base, 'label': label}


class ClusterAccountChanged(RuntimeError):
    """The signed-in cluster account is not the one this task was sent from."""


def _session_account(session) -> str:
    return str((getattr(session, 'user', None) or {}).get('id') or '')


class PinnedSessionStore:
    """Session store of one task, holding only the bound cluster account's session.

    The shared store follows whoever is signed in now; a task must keep sending as the account it was
    bound to — for the first create, polling, list paging, downloads, cancel and the 401 refresh retry
    alike. Tokens rotated by either side are shared only while both hold the same account; a session
    of any other account is never adopted."""

    def __init__(self, base, user: int, account_id: str, session):
        self.base, self.user, self.account_id, self.session = base, int(user), account_id, session

    def lock_for(self, user_id: int):
        return self.base.lock_for(self.user)

    def get(self, user_id: int):
        with self.base.lock_for(self.user):
            shared = self.base.get(self.user)
            if shared is not None and _session_account(shared) == self.account_id:
                self.session = shared  # same account: keep in step with its latest tokens
            return self.session

    def set(self, user_id: int, session) -> None:
        if _session_account(session) != self.account_id:
            from .cloud_client import CloudApiError
            raise CloudApiError('集群返回了另一个账号的登录信息，已停止，避免用错账号', status_code=401,
                                code='CLOUD_ACCOUNT_CHANGED')
        with self.base.lock_for(self.user):
            self.session = session
            shared = self.base.get(self.user)
            # Refreshing an in-flight task must not undo an explicit logout.
            if shared is not None and _session_account(shared) == self.account_id:
                self.base.set(self.user, session)

    def clear(self, user_id: int) -> None:
        with self.base.lock_for(self.user):
            stale = self.session
            self.session = None
            shared = self.base.get(self.user)
            if shared is not None and stale is not None and shared.access_token == stale.access_token:
                self.base.clear(self.user)


def pinned_cluster_client(client, user: int, bound: dict):
    """A CloudClient whose every request (including token refresh) uses the bound account and address.
    Test doubles that are not CloudClient instances are returned unchanged."""
    from .cloud_client import CloudClient
    if not isinstance(client, CloudClient):
        return client
    if str(client.config.base_url).rstrip('/') != bound.get('base_url'):
        raise ClusterAccountChanged('集群服务地址和发单时不同，请恢复原地址后再继续')
    session = client.sessions.get(user)
    if _session_account(session) != bound.get('account_id'):
        raise ClusterAccountChanged('登录状态发生变化，请切回原账号后再继续或取消')
    return CloudClient(user, config=client.config,
                       session_store=PinnedSessionStore(client.sessions, user, bound['account_id'], session))


def account_problem(state: dict, current: dict | None) -> str:
    """'' when the task may use the current cluster account; otherwise what the user should do."""
    bound = state.get('cluster_account')
    if not bound:
        return ''  # older task, or nothing sent yet
    if current:
        if current['base_url'] != bound.get('base_url'):
            return '集群服务地址已变更，请恢复创建配音时的地址，并切回原账号后再继续'
        if current['account_id'] == bound.get('account_id'):
            return ''
    if not cluster_submitted(state):
        return (f'这条配音绑定了集群账号 {bound.get("label") or bound.get("account_id")}，尚未提交给集群。'
                '请切回原账号后再确认是否开始付费生成')
    return (f'这条配音是用集群账号 {bound.get("label") or bound.get("account_id")} 发出的，当前登录的不是这个账号。'
            '请切回原账号后再继续或取消；在别的账号下查不到原单，不代表原单没有创建或没有扣积分')


class ClusterNotConfirmed(RuntimeError):
    """A read-only search did not find the original cluster job (this is not proof of no charge)."""


def find_cluster_job(client, client_job_id: str, *, page_size: int = 100, max_pages: int = 10):
    """Read-only search of the user's cluster jobs by request id: (job_id, '') when found, else
    (None, 'absent') when every job was checked, (None, 'inconclusive') when that was not possible."""
    try:
        for page in range(1, max_pages + 1):
            answer = client.list_jobs(page=page, page_size=page_size)
            items = answer.get('items') or []
            for item in items:
                if str(item.get('client_job_id') or '') == client_job_id and item.get('job_id'):
                    return str(item['job_id']), ''
            total = int(answer.get('total') or 0)
            if len(items) < page_size or page * page_size >= total:
                return None, 'absent'
    except Exception:  # noqa: BLE001 - unreachable or an older cluster: cannot tell
        return None, 'inconclusive'
    return None, 'inconclusive'


def _synthesize_cluster(folder: Path, user: int, task_id: str, data: TtsRequest, chunks: list[str], task: dict,
                        allow_create: bool = True):
    from .cloud_client import CloudApiError, cloud_client_for
    from .cloud_tts import CloudTtsCancelled, CloudTtsQueueFull, synthesize_cloud_tts
    work = folder / 'work'
    state = read_state(folder)
    # Fixed idempotency key (task id, attempt 1) and the saved remote job id: a resume after a crash or
    # restart finds the same cloud job instead of creating and billing a second one.
    request = {'tts_engine': 'cluster', 'cluster_voice_type': data.cluster_voice_type or 'preset',
               'cluster_voice_id': data.cluster_voice_id, 'tts_speed': data.speed, 'tts_volume': data.volume,
               'tts_pitch': data.pitch, 'tts_emotion': data.emotion, 'tts_emotion_weight': data.emotion_weight,
               '_cloud_tts_attempt': int(state.get('cluster_attempt') or 1),
               '_cloud_job_id': state.get('remote_job_id') or ''}

    def remote(remote_id, payload):
        status = str((payload or {}).get('status') or '').strip().lower()
        known = read_state(folder)
        if remote_id and (remote_id != known.get('remote_job_id') or status != known.get('remote_status')):
            write_state(folder, remote_job_id=remote_id, remote_status=status)
    shared_client = cloud_client_for(user)
    current = cluster_identity(shared_client, user)
    problem = account_problem(state, current)
    if problem:
        raise ClusterAccountChanged(problem)
    bound = state.get('cluster_account')
    if not bound and not request['_cloud_job_id'] and not cluster_submitted(state):
        if current is None:
            raise RuntimeError('无法确认当前登录的集群账号（未登录或缺少账号编号），没有提交；请重新登录集群后再试')
        write_state(folder, cluster_account=current)  # bound before the first paid request can leave
        bound = current
    # Every request of this task goes out as the bound account, even if another one signs in meanwhile.
    client = pinned_cluster_client(shared_client, user, bound) if bound else shared_client
    key = f'{task_id}-agent-tool:tts:v{request["_cloud_tts_attempt"]}'
    if not request['_cloud_job_id'] and not allow_create:
        # A plain "continue" without a job id: look for the original request, never create one.
        found, verdict = find_cluster_job(client, key)
        if not found:
            write_state(folder, cluster_lookup=verdict)
            raise ClusterNotConfirmed(verdict)
        write_state(folder, remote_job_id=found, cluster_lookup='')
        request['_cloud_job_id'] = found

    class MarkingClient:
        """Records that the paid create request is about to leave, before it is sent. A missing remote
        job id alone does not prove nothing was sent (the answer can be lost in flight)."""
        def __getattr__(self, name):
            return getattr(client, name)

        def create_job(self, *args, **kwargs):
            # Cancel and "claim the right to send" are one locked transition: a cancel that arrives
            # first prevents the request; once claimed, the request counts as possibly delivered.
            with _LOCK:
                if task.get('cancelled'):
                    raise CloudTtsCancelled('用户已停止生成')
                task['submit_claimed'] = True
            write_state(folder, cluster_submit_started=True, cluster_submit_refused=False, cluster_lookup='')
            try:
                return client.create_job(*args, **kwargs)
            except CloudApiError as exc:
                if exc.status_code == 429 and str(exc).strip() in CLUSTER_REFUSALS:
                    # The cluster checks these before creating anything: no job, no credit hold.
                    write_state(folder, cluster_submit_started=False, cluster_submit_refused=True)
                raise
    try:
        synthesize_cloud_tts(client=MarkingClient(), local_job_id=f'{task_id}-agent-tool', request=request,
                             output_dir=work / 'output', segment_archive_dir=work / 'segments', temp_dir=work / 'temp',
                             is_cancelled=lambda: bool(task.get('cancelled')),
                             on_progress=lambda percent, message: write_state(folder, progress=str(message)[:200]),
                             on_log=lambda line: None, on_remote_job=remote, chunks_override=chunks)
    except CloudTtsCancelled as exc:
        raise Cancelled('已停止，并已请求集群取消该任务') from exc
    except CloudTtsQueueFull as exc:
        # "Queue quota exceeded" on create is the cluster's guarantee that no job and no credit hold exist.
        write_state(folder, cluster_submit_started=False, cluster_submit_refused=True)
        raise RuntimeError('集群队列已满，明确拒绝了这次提交：没有创建任务，也没有扣积分') from exc
    except CloudApiError as exc:
        if read_state(folder).get('cluster_submit_refused'):
            raise RuntimeError('集群并发名额已满，明确拒绝了这次提交：没有创建任务，也没有扣积分') from exc
        raise
    return _manifest_files(work, len(chunks))


def _synthesize_qwen(folder: Path, user: int, data: TtsRequest, chunks: list[str], task: dict, resend_unknown: bool):
    """One request per chunk; every stage is saved so a later run never pays twice for the same chunk:

    chunk_N.sending        request about to be sent (no answer yet)
    chunk_N.accepted.json  synthesized and billed; holds the private signed link to fetch it again
    chunk_N.source.wav     raw audio fetched, waiting for local processing
    chunk_N.wav            done
    A chunk that was sent without an answer, or whose link has expired, is resynthesized only when the
    caller explicitly agrees (resend_unknown=true): that may be billed again."""
    from module1_agent_director import _apply_audio_controls, _normalize_qwen_audio, _normalize_qwen_loudness
    from .qwen_tts import (QwenTtsDownloadError, QwenTtsError, QwenTtsUnknown, _incomplete_audio,
                           _submit_designed_synthesis, detect_language_type, fetch_audio, submit_synthesis)
    parts_dir = folder / 'work' / 'qwen'
    parts_dir.mkdir(parents=True, exist_ok=True)
    files = [parts_dir / f'chunk_{index:03d}.wav' for index in range(1, len(chunks) + 1)]

    def paths(target):
        return (target.with_suffix('.sending'), target.with_suffix('.accepted.json'),
                target.with_suffix('.source.wav'), target.with_suffix('.expired'))

    blocked = []
    for index, target in enumerate(files, 1):
        sending, accepted, source, expired = paths(target)
        if target.is_file() or source.is_file():
            continue
        if expired.exists() or (sending.exists() and not accepted.is_file()):
            blocked.append(index)
    if blocked and not resend_unknown:
        raise UnknownOutcome(f'第 {"、".join(map(str, blocked))} 段已提交但结果不明或音频链接已失效，可能已经计费；'
                             '为避免重复计费没有自动重新合成')
    language = detect_language_type('\n'.join(chunks))
    for index, (chunk, target) in enumerate(zip(chunks, files), 1):
        if target.is_file():
            continue
        sending, accepted, source, expired = paths(target)
        _check(task)
        if source.is_file() and accepted.is_file() and _incomplete_audio(source):
            source.unlink()  # a truncated file left by an older version: fetch the same audio again
        if not source.is_file():
            if index in blocked or not accepted.is_file():
                # Binding is needed only for a new POST, never to finish an accepted download.
                # Keep any old uncertainty markers until this specific segment can actually run.
                binding = _qwen_binding(data, user) if _DESIGNED_VOICE.fullmatch(data.qwen_voice) else None
                _check(task)
                write_state(folder, progress=f'Qwen 合成第 {index}/{len(chunks)} 段')
                sending.write_text(str(time.time()), encoding='utf-8')
                if index in blocked:
                    # The new guard must exist before retiring an expired, paid result.
                    accepted.unlink(missing_ok=True)
                    expired.unlink(missing_ok=True)
                try:
                    if binding is not None:
                        audio = _submit_designed_synthesis(binding, text=chunk, instructions=data.qwen_instructions)
                    else:
                        audio = submit_synthesis(text=chunk, instructions=data.qwen_instructions,
                                                 voice=data.qwen_voice or 'Elias', language_type=language)
                except QwenTtsUnknown as exc:
                    raise UnknownOutcome(f'第 {index} 段：{exc}') from exc
                except QwenTtsError as exc:
                    sending.unlink(missing_ok=True)  # the service refused it: nothing was produced
                    raise RuntimeError(f'第 {index} 段 Qwen 合成失败：{exc}') from exc
                tmp = accepted.with_suffix('.tmp')
                tmp.write_text(json.dumps(audio), encoding='utf-8')
                tmp.replace(accepted)
                sending.unlink(missing_ok=True)
            write_state(folder, progress=f'Qwen 取回第 {index}/{len(chunks)} 段音频')
            try:
                fetch_audio(json.loads(accepted.read_text(encoding='utf-8')), source)
            except QwenTtsDownloadError as exc:
                if exc.expired:
                    expired.write_text(str(time.time()), encoding='utf-8')
                    raise UnknownOutcome(f'第 {index} 段已合成计费，但音频链接已失效；重新合成会再次计费') from exc
                raise RuntimeError(f'第 {index} 段：{exc}；用 resume 再次取回，不会重新合成') from exc
        tmp = target.with_suffix('.tmp.wav')
        _normalize_qwen_audio(source, tmp, preserve_onset=True)
        _normalize_qwen_loudness(tmp)
        _apply_audio_controls(tmp, speed=data.speed, volume=data.volume, pitch=data.pitch)
        tmp.replace(target)
        source.unlink(missing_ok=True)
        accepted.unlink(missing_ok=True)  # the signed link is no longer needed
    return files


# ---------------------------------------------------------------- worker

def _worker(folder: Path, user: int, task_id: str, task: dict, resend_unknown: bool = False,
            allow_create: bool = True):
    from .tts_editor import _concat_wavs
    data = TtsRequest.model_validate_json((folder / 'request.json').read_text(encoding='utf-8'))
    plan = read_json(folder / 'work' / 'plan.json')
    sentences, chunks = plan['sentences'], plan['chunks']
    positions = {int(key): value for key, value in plan['positions'].items()}
    work = folder / 'work'
    final: dict
    try:
        local = data.engine in LOCAL_ENGINES
        original = None
        write_state(folder, status='running', error='', progress='准备合成',
                    **(_queued_progress(len(chunks)) if local else {}))
        if data.engine == 'cluster':
            files = _synthesize_cluster(folder, user, task_id, data, chunks, task, allow_create)
        elif data.engine == 'qwen':
            files = _synthesize_qwen(folder, user, data, chunks, task, resend_unknown)
        else:
            if plan.get('retake_of'):
                source = _folder(user, plan['retake_of'])
                original = read_state(source)['result']
                if original['audio_sha256'] != plan['original_sha256']:
                    raise ValueError('补录来源音频有变，请核对原任务')
                for index, old in enumerate(original['sentences'], 1):
                    if index not in positions:
                        _check(task)
                        _copy_sentence(source / 'audio.wav', work / f'sentence_{index:03d}.wav', old)
                if _audio_digest(source / 'audio.wav') != plan['original_sha256']:
                    raise ValueError('补录来源音频有变，请核对原任务')
            # A single take must not change the default delivery of later retakes.
            delivery = data.model_copy(update=plan['delivery']) if plan.get('delivery') else data
            files = _synthesize_local(folder, user, task_id, delivery, chunks, task)
            last = read_state(folder).get('last_chunk_at')
            write_state(folder, phase='assembling', resource='cpu', progress='正在拼接配音并计算字幕时间',
                        done_chunks=len(chunks), last_chunk_at=last or time.time())
        _check(task)
        parts = []
        for index in range(1, len(sentences) + 1):
            sources = [files[p] for p in positions.get(index, [])]
            part = work / f'sentence_{index:03d}.wav'
            if len(sources) == 1:
                shutil.copy2(sources[0], part)
            elif sources:
                _concat_wavs(sources, part)
            parts.append(part)
        _check(task)
        timings = assemble(parts, folder / 'audio.wav', data.sentence_pause, frame_offsets=local)
        result = {'duration': round(_wav_seconds(folder / 'audio.wav'), 3), 'file': str(folder / 'audio.wav'),
                  'bytes': (folder / 'audio.wav').stat().st_size,
                  'sentences': [{'index': i, 'text': text, **timing}
                                for i, (text, timing) in enumerate(zip(sentences, timings), 1)]}
        if local:
            _local_timeline(result, data, files, plan, positions, original)
        (folder / 'timings.json').write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding='utf-8')
        _check(task)
        final = dict(status='completed', progress='', result=result, resume_available=False)
    except Cancelled as exc:
        final = dict(status='cancelled', error=str(exc), progress='', resume_available=data.engine == 'qwen')
        known = read_state(folder)
        remote_status = known.get('remote_status')
        if data.engine == 'cluster' and not cluster_submitted(known):
            # Stopped before the paid request ever left: nothing to fetch later, nothing billed.
            final.update(status='cancelled', resume_available=False, error='已停止，尚未提交给集群，没有产生费用')
        elif data.engine == 'cluster' and remote_status in CLUSTER_TERMINAL:
            final.update(status='cancelled' if remote_status == 'cancelled' else 'failed', resume_available=False,
                         error='集群已确认取消' if remote_status == 'cancelled' else f'集群任务已结束（{remote_status}）')
        elif data.engine == 'cluster':
            # Unconfirmed, completed or still in flight: keep the original job (same key) reachable.
            final.update(status='stopped', resume_available=True, error=(
                '集群在取消前已经完成（已按用量扣积分），可用 resume 取回音频' if remote_status == 'completed' else
                '已停止本地等待，但集群没有确认取消，原任务可能仍在运行并计费；可用 resume 继续查询，或再次取消'))
    except ClusterAccountChanged as exc:
        final = dict(status='stopped', progress='', resume_available=True, error=str(exc)[:800])
    except ClusterNotConfirmed as exc:
        bound = bool(read_state(folder).get('cluster_account'))
        final = dict(status='unknown', progress='', resume_available=True, error=(
            ('在发单账号的集群任务列表里没有找到这一单' if bound else
             '在当前集群账号的任务列表里没有找到这一单（这条任务没有记录发单账号，无法确认是不是同一个账号）')
            if str(exc) == 'absent' else '暂时无法确认集群里是否有这一单（查询失败或任务太多）')
            + '；这只是查询结果，不能据此认定没有扣积分',
            resume_hint='可以稍后再普通继续，它只会再查一次、不会建单；确认要重新投递时，征得用户同意后传 '
                        'start_generation=true（用原请求号：原单若存在只会找回，不会重复扣；否则就是第一次付费提交）')
    except UnknownOutcome as exc:
        final = dict(status='unknown', error=str(exc)[:800], progress='', resume_available=True,
                     resume_hint='确认可以接受这几段可能重复计费后，resume 时传 resend_unknown=true')
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        known = read_state(folder)
        remote_status = known.get('remote_status')
        if data.engine == 'cluster' and not cluster_submitted(known):
            # Nothing was created (e.g. the queue was full): continuing would be a first paid submission.
            final = dict(status='failed', error=str(exc)[:800], progress='', resume_available=True,
                         resume_hint='继续会是一次新的付费提交（不是查询原任务）；取得用户同意后 resume 传 start_generation=true')
        elif data.engine == 'cluster' and remote_status in CLUSTER_TERMINAL:
            # The cloud job itself has ended: querying it again can never produce audio.
            final = dict(status='cancelled' if remote_status == 'cancelled' else 'failed', error=str(exc)[:800],
                         progress='', resume_available=False)
        else:
            final = dict(status='failed', error=str(exc)[:800], progress='',
                         resume_available=data.engine in {'cluster', 'qwen'})
    if data.engine in LOCAL_ENGINES:
        final.update(phase=final['status'], resource=None)
    if final.get('resume_available'):
        final['resume_kind'] = resume_kind({**read_state(folder), 'engine': data.engine})
    else:
        final['resume_kind'] = None
    with _LOCK:  # final state and leaving _ACTIVE together: readers never see a stale "interrupted"
        try:
            write_state(folder, **final)
        finally:
            _ACTIVE.pop((user, task_id), None)
    if final['status'] == 'completed':
        shutil.rmtree(work, ignore_errors=True)


def _claim(user: int, task_id: str) -> dict:
    """Register the single run of a task (re-entrant with _LOCK held by the caller)."""
    with _LOCK:
        if (user, task_id) in _ACTIVE:
            raise HTTPException(409, '该任务正在运行')
        task: dict = {}
        _ACTIVE[(user, task_id)] = task
        return task


def _start(folder: Path, user: int, task_id: str, task: dict, *, resend_unknown=False, allow_create=True):
    threading.Thread(target=_worker, args=(folder, user, task_id, task, resend_unknown, allow_create),
                     daemon=True).start()


def _launch(folder: Path, user: int, task_id: str, resend_unknown: bool = False):
    _start(folder, user, task_id, _claim(user, task_id), resend_unknown=resend_unknown)


def _voice_upload_dir(user: int) -> Path:
    return (WORK_ROOT.parent / 'editor').resolve() / f'user_{user}' / 'uploads'


def _validate_design_route(data: TtsRequest):
    refs = (data.tts_voice_id, data.qwen_voice, data.cluster_voice_id, data.cluster_voice_type)
    if not data.designed_reference_confirmed and not any(
            value.strip().lower().startswith(('designed:', 'vd_')) for value in refs):
        return
    if data.cluster_voice_type or data.cluster_voice_id or data.drama3_reference_text or data.emotion:
        raise ValueError('设计音色不得混用集群音色、情绪向量或手填参考原话。')
    if (data.engine == 'qwen' and _DESIGNED_VOICE.fullmatch(data.qwen_voice)
            and not data.tts_voice_id and not data.designed_reference_confirmed):
        return
    if (data.engine == 'drama3' and _DESIGNED_VOICE.fullmatch(data.tts_voice_id)
            and not data.qwen_voice and not data.qwen_instructions):
        if not data.designed_reference_confirmed:
            raise ValueError('请先确认用户授权且服务条款允许本地复配，再传 designed_reference_confirmed=true。')
        return
    raise ValueError('设计音色仅用本人完整的 designed:<id> 引用。Qwen 只填 qwen_voice；'
                     'Drama 3 只填 tts_voice_id 并确认本地复配授权。')


def _qwen_binding(data: TtsRequest, user: int) -> tuple:
    from .agent_voice_design import resolve_qwen
    from .qwen_tts import AUDIO_MODEL
    _validate_design_route(data)
    connection, voice_id, model = resolve_qwen(user, data.qwen_voice)
    if not voice_id or model != AUDIO_MODEL:
        raise ValueError('无法确认设计音色的绑定模型，未提交合成。')
    return connection, voice_id, model


def _drama_preview(data: TtsRequest, user: int) -> tuple[Path, str]:
    from .agent_voice_design import resolve_drama
    from .drama3_local import validate_reference_audio
    _validate_design_route(data)
    path, text = resolve_drama(user, data.tts_voice_id)
    if not text.strip() or len(text.encode('utf-8')) > DRAMA3_MAX_REFERENCE_BYTES:
        raise ValueError('设计音色的试听原话为空或超过 1500 字节，不能用于本地复配。')
    validate_reference_audio(path)
    return path, text


def _precheck(data: TtsRequest, user: int) -> dict | None:
    """Return the checked cluster identity before planning/queueing can race with a login change."""
    # Never silently substitute a default (possibly billable) voice for a misplaced reference.
    if ((data.engine != 'qwen' and data.qwen_voice)
            or (data.engine not in LOCAL_ENGINES and data.tts_voice_id)
            or (data.engine != 'cluster' and data.cluster_voice_id)):
        raise ValueError('音色字段与所选引擎不符。Qwen 用 qwen_voice；本机用 tts_voice_id；集群用 cluster_voice_id。')
    _validate_design_route(data)
    if data.engine == 'cluster':
        if not data.cluster_voice_id:
            raise ValueError('集群配音需要 cluster_voice_id；先用 ocv_cloud_voices 查看可用音色')
        from .cloud_client import cloud_client_for
        from .cloud_tts import cloud_voice_payload
        cloud_voice_payload({'cluster_voice_type': data.cluster_voice_type or 'preset',
                             'cluster_voice_id': data.cluster_voice_id})
        client = cloud_client_for(user)
        if not client.config.configured:
            raise ValueError('集群云端地址尚未配置，无法使用集群配音')
        identity = cluster_identity(client, user)
        if not identity:
            raise ValueError('无法确认当前登录的集群账号，没有提交；请在 OCV 里重新登录集群后再试')
        return identity
    elif data.engine == 'qwen':
        if _DESIGNED_VOICE.fullmatch(data.qwen_voice):
            _qwen_binding(data, user)
            return
        if not os.getenv('DASHSCOPE_API_KEY', '').strip():
            raise ValueError('还没有配置 Qwen 配音的 API Key：请用户在 OCV 语音参数里保存 DASHSCOPE_API_KEY')
        if data.qwen_voice.strip() and data.qwen_voice.strip() not in QWEN_VOICES:
            raise ValueError('请从 ocv_agent_tts_voices 中重新选择 Qwen 系统音色。')
        if data.qwen_instructions.strip() and not voice_supports_instructions(data.qwen_voice):
            raise ValueError(UNSUPPORTED_DIRECTION)
    else:
        if data.engine == 'drama3':
            reference = data.drama3_reference_text.strip()
            if reference and len(reference.encode('utf-8')) > DRAMA3_MAX_REFERENCE_BYTES:
                raise ValueError('drama3_reference_text 超过 1500 字节；请换 3–30 秒的短参考音频')
            from .drama3_local import ready
            if not ready():
                raise ValueError('本机 Drama 3 组件未安装完整；可改用 indextts25 或其他引擎')
            if _DESIGNED_VOICE.fullmatch(data.tts_voice_id):
                _drama_preview(data, user)
                return
        from .indextts25_local import load_indextts25_config, resolve_voice_reference
        config = load_indextts25_config()
        voice_id = (data.tts_voice_id or default_voice()).strip()
        try:
            voice = resolve_voice_reference(config, voice_id, user_id=user)
            if voice_id.startswith('upload:'):
                expected = _voice_upload_dir(user) / voice_id.removeprefix('upload:').strip()
                if voice != expected or voice.stat().st_nlink != 1:
                    raise FileNotFoundError
        except (OSError, RuntimeError):
            if voice_id.startswith('upload:'):
                raise ValueError('找不到当前用户的上传音色，请核对上传回执里的 result.data.asset.id') from None
            raise


def _queued_progress(total):
    return dict(phase='queued', resource=None, done_chunks=0, total_chunks=total, last_chunk_at=None)


@router.post('/tts')
def start_tts(data: TtsRequest, request: Request):
    return _new_tts(data, _user(request))


def _new_tts(data: TtsRequest, user: int, *, retake=None, selected=None):
    local = data.engine in LOCAL_ENGINES
    if not local and (data.paragraph_ids or data.split_clauses or retake):
        raise HTTPException(422, '段落 ID、短语分块和单句补录仅用于本机配音')
    if local and not data.tts_voice_id:
        data = data.model_copy(update={'tts_voice_id': default_voice()})
    try:
        sentences = [r['text'] for r in _script_rows(data.text, data.paragraph_ids)]
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not sentences:
        raise HTTPException(422, '文字里没有可朗读的内容')
    if len(sentences) > MAX_SENTENCES:
        raise HTTPException(422, f'一次最多 {MAX_SENTENCES} 句，请分批配音')
    try:
        account = _precheck(data, user)
        indices = selected or list(range(1, len(sentences) + 1))
        chunks, planned = plan_chunks([sentences[i-1] for i in indices], data.engine, split_clauses=data.split_clauses)
        positions = {i: planned[p] for p, i in enumerate(indices, 1)}
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)[:500]) from exc
    task_id = 'tts_' + uuid.uuid4().hex[:16]
    folder = _folder(user, task_id)
    (folder / 'work').mkdir(parents=True, exist_ok=True)
    (folder / 'request.json').write_text(data.model_dump_json(indent=1), encoding='utf-8')
    plan = {'sentences': sentences, 'chunks': chunks, 'positions': positions, **(retake or {})}
    (folder / 'work' / 'plan.json').write_text(json.dumps(plan, ensure_ascii=False), encoding='utf-8')
    (folder / 'work' / 'chunks.json').write_text(json.dumps(chunks, ensure_ascii=False), encoding='utf-8')
    write_state(folder, task_id=task_id, status='queued', engine=data.engine, sentence_count=len(sentences),
                chunk_count=len(chunks), characters=sum(map(len, chunks)), paid=data.engine in PAID_ENGINES,
                created_at=time.time(), **({'cluster_account': account} if data.engine == 'cluster' else {}),
                **(_queued_progress(len(chunks)) if local else {}), **(retake or {}))
    _launch(folder, user, task_id)
    return {'task_id': task_id, 'status': 'queued', 'sentence_count': len(sentences), 'chunk_count': len(chunks),
            'message': '已开始配音；用 ocv_agent_tts_status 查询结果。'}


def _live_state(user: int, task_id: str) -> tuple[Path, dict]:
    folder = _folder(user, task_id)
    with _LOCK:
        state = read_state(folder)
        active = (user, task_id) in _ACTIVE
    if not state:
        raise HTTPException(404, '配音任务不存在')
    if state.get('status') in {'queued', 'running'} and not active and state.get('remote_status') in CLUSTER_TERMINAL:
        state = {**state, 'status': 'cancelled' if state['remote_status'] == 'cancelled' else 'failed',
                 'resume_available': False, 'error': f'集群任务已结束（{state["remote_status"]}）'}
    elif (state.get('status') in {'queued', 'running'} and not active and state.get('engine') == 'cluster'
          and not cluster_submitted(state)):
        state = {**state, 'status': 'interrupted', 'resume_available': False,
                 'error': 'OCV 重启时还没提交给集群，没有产生费用；需要的话请重新提交'}
    elif state.get('status') in {'queued', 'running'} and not active:
        note = {'cluster': '用 resume 继续查询原集群任务，不会重新扣费',
                'qwen': '用 resume 继续，已完成的段落不会重新合成'}.get(state.get('engine'),
                                                                  '本机配音不计费，用 resume 重新合成')
        state = {**state, 'status': 'interrupted', 'resume_available': True, 'resume_kind': resume_kind(state),
                 'error': 'OCV 重启，任务中断；' + note}
    if state.get('engine') in LOCAL_ENGINES:
        if state.get('status') == 'interrupted':
            state.update(phase='interrupted', resource=None)
        if active:
            with _LOCAL_GPU:
                key = (user, task_id)
                if _GPU_QUEUE and _GPU_QUEUE[0][0] == user:
                    state['gpu_task_id'] = _GPU_QUEUE[0][1]
                if key in _GPU_QUEUE[1:]:
                    state['queue_position'] = _GPU_QUEUE.index(key)
    return folder, state


@router.get('/tts/{task_id}')
def tts_status(task_id: str, request: Request):
    return _live_state(_user(request), task_id)[1]


@router.get('/tts/{task_id}/audio')
def tts_audio(task_id: str, request: Request):
    folder, state = _live_state(_user(request), task_id)
    if state.get('status') != 'completed' or not (folder / 'audio.wav').is_file():
        raise HTTPException(404, '音频尚未生成')
    return FileResponse(folder / 'audio.wav', media_type='audio/wav')


@router.post('/tts/{task_id}/cancel')
def tts_cancel(task_id: str, request: Request):
    user = _user(request)
    folder, state = _live_state(user, task_id)
    with _LOCK:
        task = _ACTIVE.get((user, task_id))
        if task is not None:
            task['cancelled'] = True
            process = task.get('process')
    if task is None:
        if (state.get('engine') == 'cluster' and state.get('remote_job_id') and state.get('status') != 'completed'
                and state.get('remote_status') not in CLUSTER_TERMINAL):
            return _cancel_remote(folder, user, state)  # e.g. OCV restarted while the cloud job runs
        return {**state, 'message': '任务没有在运行，无需停止'}
    if process and process.poll() is None:
        kill_tree(process)
    return {'task_id': task_id, 'status': 'cancelling',
            'message': {'cluster': '已请求集群取消；已完成的部分仍按实际用量扣积分',
                        'qwen': '正在合成的这一段会完成（已计费），之后停止'}.get(state.get('engine'), '已停止本机合成')}


def _cancel_remote(folder: Path, user: int, state: dict) -> dict:
    """Cancel a saved cloud job without a local worker. Only a confirmed answer counts as stopped."""
    from .cloud_client import CloudApiError, cloud_client_for
    shared_client = cloud_client_for(user)
    problem = account_problem(state, cluster_identity(shared_client, user))
    if problem:
        return {**state, 'message': problem}
    try:
        client = (pinned_cluster_client(shared_client, user, state['cluster_account'])
                  if state.get('cluster_account') else shared_client)
    except ClusterAccountChanged as exc:
        return {**state, 'message': str(exc)}
    try:
        answer = client.cancel_job(state['remote_job_id'])
    except (CloudApiError, OSError, ValueError) as exc:
        return {**state, 'status': state.get('status'), 'message': f'取消请求未得到集群确认：{str(exc)[:200]}；稍后再试'}
    remote = str((answer or {}).get('status') or '').strip().lower()
    if remote == 'completed':
        write_state(folder, remote_status=remote)
        return {**state, 'message': '集群任务在取消前已经完成（已按用量扣积分），可用 resume 取回结果'}
    if remote in CLUSTER_TERMINAL:
        write_state(folder, remote_status=remote, status='cancelled' if remote == 'cancelled' else 'failed',
                    resume_available=False, error=f'集群任务已{"取消" if remote == "cancelled" else "结束"}')
        return {**read_state(folder), 'message': f'集群已确认：{remote}'}
    return {**state, 'message': f'已发送取消请求，集群当前状态为 {remote or "未知"}，尚未确认停止；稍后查询'}


def _retake(user: int, task_id: str, changes: list[RetakeSentence]) -> dict:
    """Completed takes are immutable. A punch-in creates a new local-only task."""
    folder, state = _live_state(user, task_id)
    if state.get('engine') not in LOCAL_ENGINES or state.get('status') != 'completed':
        raise HTTPException(409, '仅可补录已完成的本机配音任务')
    result = state.get('result') or {}
    previous = result.get('sentences') or []
    if not previous or not result.get('audio_sha256') or not (folder / 'audio.wav').is_file():
        raise HTTPException(409, '原任务缺少完整音频或逐句采样点记录，不能安全补录')
    wanted = {item.index: item.text for item in changes}
    if len(wanted) != len(changes) or max(wanted) > len(previous):
        raise HTTPException(422, '请按原任务 result.sentences 的 index 选择补录句，不可重复或越界')
    try:
        source = TtsRequest.model_validate(read_json(folder / 'request.json'))
        if source.engine != state['engine'] or not source.tts_voice_id:
            raise ValueError('原任务本地引擎或音色无法核实')
        text = source.text
        for i in sorted(wanted, reverse=True):
            if wanted[i] is not None:
                row = previous[i-1]
                text = text[:row['char_start']] + wanted[i] + text[row['char_end']:]
        if len(text) > MAX_TEXT:
            raise ValueError('补录后文稿超过字数上限')
        rows = _script_rows(text, source.paragraph_ids)
        if len(rows) != len(previous) or any(
                r['text'] != (wanted.get(i) or old['text']) or r['paragraph_id'] != old.get('paragraph_id')
                for i, (r, old) in enumerate(zip(rows, previous), 1)):
            raise ValueError('补录文字须保留句子和段落边界，请检查句末标点及空白')
        update = {'text': text}
        if not _DESIGNED_VOICE.fullmatch(source.tts_voice_id):
            update['drama3_reference_text'] = state.get('drama3_reference_text_used') or source.drama3_reference_text
        source = source.model_copy(update=update)
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)[:500]) from exc
    retake = {'retake_of': task_id, 'original_sha256': result['audio_sha256']}
    if changes[0].emotion is not None:
        if source.engine != 'indextts25':
            raise HTTPException(422, '仅本机 IndexTTS-2.5 支持指定情绪；Drama 3 可用原声原话重新试录')
        retake['delivery'] = changes[0].model_dump(include={'emotion', 'emotion_weight'}, exclude_none=True)
    return _new_tts(source, user, selected=sorted(wanted), retake=retake)


@router.post('/tts/{task_id}/resume')
def tts_resume(task_id: str, request: Request, data: ResumeRequest | None = None):
    user = _user(request)
    data = data or ResumeRequest()
    if data.retake_sentences:
        return _retake(user, task_id, data.retake_sentences)
    # Re-read, validate and claim in one locked step; a refused request changes nothing.
    with _LOCK:
        folder, state = _live_state(user, task_id)
        if (user, task_id) in _ACTIVE:
            raise HTTPException(409, '该任务正在运行')
        if state.get('status') == 'completed':
            return {**state, 'message': '已完成，无需继续'}
        if not state.get('resume_available'):
            raise HTTPException(409, '这个任务不能继续（例如集群任务已取消）；请新建一个配音任务')
        engine, kind = state.get('engine'), resume_kind(state)
        if engine == 'cluster' and state.get('cluster_account'):
            from .cloud_client import cloud_client_for
            problem = account_problem(state, cluster_identity(cloud_client_for(user), user))
            if problem:
                raise HTTPException(409, problem)
        can_resend = engine == 'cluster' and (kind == 'first_submit' or (kind == 'lookup' and state.get('cluster_lookup')))
        if data.resend_unknown and engine != 'qwen':
            raise HTTPException(422, 'resend_unknown 只用于 Qwen 配音；这个任务的引擎是 ' + str(engine))
        if data.start_generation and not can_resend:
            raise HTTPException(422, 'start_generation 只用于原单不存在或查不到的集群配音；这个任务是 '
                                     f'{engine}（resume_kind={kind}），按普通继续即可')
        if kind == 'first_submit' and not data.start_generation:
            raise HTTPException(409, '这条集群配音的原单不存在或无法确认，继续会用原请求号重新投递，可能是第一次付费提交，'
                                     '不是查询；取得用户同意后传 start_generation=true')
        task = _claim(user, task_id)
        # Only the request that won the claim writes: callers see "queued" as soon as this returns.
        write_state(folder, status='queued', progress='继续中', error='',
                    **(_queued_progress(state['chunk_count']) if engine in LOCAL_ENGINES else {}))
    _start(folder, user, task_id, task, resend_unknown=data.resend_unknown,
           allow_create=engine != 'cluster' or data.start_generation)
    if data.start_generation:
        kind = 'first_submit'
    message = {'first_submit': '已用原请求号重新投递（若原单存在只会找回；否则是第一次付费提交，创建时已计入预算）',
               'query': '继续查询原集群任务，不会新建付费任务',
               'lookup': '只在集群任务列表里查找原单，找不到也不会新建任务'}.get(
                   kind, '继续原任务，已完成的部分不会重复付费')
    return {'task_id': task_id, 'status': 'running', 'resume_kind': kind, 'message': message}


def _uploaded_voice_page(user: int, upload_id: str, offset: int, limit: int) -> dict:
    """List actual files without editor.list_uploads' directory creation or database backfill."""
    from . import db

    suffixes = {'.wav', '.mp3', '.flac'}
    wanted = upload_id.removeprefix('upload:')
    if upload_id and (re.search(r'[/\\:\x00-\x1f]', wanted) or Path(wanted).suffix.lower() not in suffixes):
        raise HTTPException(422, 'upload_id 请填上传回执中的音频 id（WAV/MP3/FLAC），不要填路径或网址。')
    root = _voice_upload_dir(user)
    found = []
    if root.is_dir() and root.resolve() == root:
        for path in root.iterdir():
            if (wanted and path.name != wanted) or path.suffix.lower() not in suffixes:
                continue
            try:
                info = path.lstat()
            except OSError:  # removed during enumeration
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                found.append((info.st_mtime_ns, path.name))
    # Editor upload ids have random prefixes; use them only to break timestamp ties.
    found.sort(reverse=True)
    page = [name for _, name in found[offset:offset + limit]]
    names = {name: re.sub(r'^[0-9a-f]{10}_', '', name) for name in page}
    if page and db.db_status()['ready']:
        # The stored id is sanitized (e.g. a Chinese filename may become <uuid>_asset.wav).
        # Use only the basename of original_name, matched by owner AND storage path.
        try:
            rows = db.list_media_assets(user_id=user, role='editor_upload')
        except Exception:  # noqa: BLE001 - optional display metadata; keep receipt ids usable
            rows = []
        for row in rows:
            path = PROJECT_ROOT / str(row.get('storage_path') or '')
            if path.parent == root and path.name in names:
                display = PureWindowsPath(str(row.get('original_name') or '')).name
                if display and display != path.name:
                    names[path.name] = display
    items = [{'id': f'upload:{name}', 'name': names[name]} for name in page]
    more = offset + limit < len(found)
    return {'items': items, 'total': len(found), 'offset': offset, 'limit': limit,
            'truncated': more, 'next_offset': offset + limit if more else None}


@router.get('/voices')
def voices(request: Request,
           upload_id: Annotated[str, Query(max_length=180, description='按本人 ocv_upload 回执的 result.data.asset.id 精确查找，可带 upload: 前缀')] = '',
           offset: Annotated[int, Query(ge=0, description='上传音色从第几条开始取，从 0 起，最近上传的在前')] = 0,
           limit: Annotated[int, Query(ge=1, le=50, description='本页最多返回多少条上传音色')] = 50):
    user = _user(request)
    from .indextts25_local import VOICE_IDS, load_indextts25_config, voice_presets
    from .drama3_local import ready as drama3_ready
    from .qwen_tts import DEFAULT_VOICE
    # File checks only. A missing or unreadable optional component must not hide other voices.
    def component_ready(check):
        try:
            return check()
        except (OSError, ValueError, RuntimeError):
            return None

    uploaded = _uploaded_voice_page(user, upload_id, offset, limit)
    presets = voice_presets()
    recommended = [{'id': v['id'], 'name': v.get('name', ''), 'gender': v.get('gender', ''),
                    'description': v.get('description', ''), 'default': v['id'] == presets['default']}
                   for v in presets['voices']]
    return {
        'engines': {
            'indextts25': {'component_ready': component_ready(lambda: load_indextts25_config().ready),
                           'cost': '本机显卡，不计费', 'voice_field': 'tts_voice_id',
                           'recommended': recommended, 'default': default_voice(),
                           'voices': list(VOICE_IDS), 'voices_note': 'voice_01–12 是模型自带示例，没有听感描述，优先用 recommended',
                           'uploaded': [item['id'] for item in uploaded['items']], 'uploaded_page': uploaded},
            'drama3': {'component_ready': component_ready(drama3_ready),
                       'cost': '本机显卡，不计费（需已安装 Drama 3 组件）', 'voice_field': 'tts_voice_id',
                       'designed_voice': '本人设计音色审核通过，用户明确授权且条款允许时，传 tts_voice_id="designed:<id>" '
                                         '及 designed_reference_confirmed=true。使用 3–30 秒试听及原话，不填参考文字；'
                                         '本地复配效果可能与云端不同。',
                       'voices': '常规音色与 indextts25 相同（推荐、示例与上传音色；见 engines.indextts25.uploaded_page），另支持设计音色',
                       'reference_text': 'drama3_reference_text 填参考音频里说的原话；不填时 OCV 用本机语音识别自动听写，'
                                         '结果在状态的 drama3_reference_text_used 里，同一段音频只识别一次'},
            'qwen': {'cost': '阿里云个人 API，基础版按字符、3.1 Flash 按输入和输出 Token 计费',
                     'voice_field': 'qwen_voice', 'default': DEFAULT_VOICE,
                     'voices': [{'id': name, 'description': label, 'model': model_for_voice(name),
                                 'supports_instructions': voice_supports_instructions(name)}
                                for name, label in QWEN_VOICES.items()],
                     'designed_voice': '可另用本人审核通过的 qwen_voice="designed:<id>"，支持 qwen_instructions，'
                                       '沿用绑定模型，合成新台词另计费。不接受云端原始音色 ID。',
                     'note': '使用系统音色时，语气说明 qwen_instructions 仅可搭配 supports_instructions=true 的新音色；'
                             '旧语气模型已下线，不擅自清空描述或换声。'},
            'cluster': {'cost': '集群配音每开始的 200 字计一档，积分单价以服务端报价和结算为准', 'voice_field': 'cluster_voice_id',
                        'limit': f'单次最多 {CLUSTER_MAX_CHUNKS} 句（长句会占多段），更长请分批',
                        'note': '音色列表用 ocv_cloud_voices 读取，并填写 cluster_voice_type'},
        },
        'component_note': 'component_ready 仅检查本机组件文件，null 表示无法核实。未测试显卡、具体音色或外部服务；不可用时不要擅自改用付费渠道。',
        'design_hint': '想按文字创造新声音，先查 ocv_agent_voice_design_options；已有设计音色用 ocv_agent_voice_design_list 找回本人 voice_ref。',
        'upload_hint': '自己的参考音色用 ocv_upload 上传（WAV/MP3/FLAC），把上传回执里的 id（result.data.asset.id）直接写成 '
                       'tts_voice_id="upload:<id>"，无需出现在首页。可用 query.upload_id 精确核对，或按 uploaded_page.next_offset '
                       '传 query.offset 翻页；同名音色以 items[].id 为准，不能用原文件名代替。',
    }


# Local, read-only: reuse a BGM already in the signed-in user's editor uploads.
_MUSIC_LOCK = threading.Lock()


class MusicAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    audio_id: str = Field(max_length=150, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9._-]*\.[a-zA-Z0-9]+$',
                          description='当前用户 ocv_upload 回执的 asset.id 或 ocv_uploads 中音频的 id，不接受路径或网址')
    start_s: float = Field(default=0, ge=0, le=86400, description='从原音频第几秒开始分析')
    duration_s: float = Field(default=60, ge=0.25, le=300, description='分析秒数，到文件结尾即止。较长音乐请分段分析')
    fps: float = Field(default=30, ge=1, le=120, description='目标剪辑帧率，决定重音对应的帧号')
    target_s: float | None = Field(default=None, ge=0.25, le=600, description='可选：将本选段剪至几秒，仅建议单次回接或跳剪的试听点，不改音频')


class AuditionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    task_id: str = Field(pattern=r'^tts_[0-9a-f]{16}$', description='本人的本机原配音任务')
    candidates: list[str] = Field(min_length=1, max_length=2, description='直接从该原版补录同一句的候选任务号，按试听顺序')
    index: int = Field(ge=1, le=MAX_SENTENCES, description='原句序号，从 1 开始')
    context_s: float = Field(default=2, ge=0, le=5, description='目标句前后各保留的秒数，0 为单句')
    music_id: str | None = Field(default=None, max_length=150, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9._-]*\.[a-zA-Z0-9]+$',
                                 description='可选，本人已上传的配乐 id；各版从相同位置混入')
    music_start_s: float = Field(default=0, ge=0, le=86400)


def _audition_excerpt(user, task_id, options, baseline):
    folder = _folder(user, task_id)
    if folder.resolve() != WORK_ROOT.resolve() / str(user) / 'tools' / 'tts' / task_id:
        raise ValueError
    path = folder / 'audio.wav'
    for item in (path, folder / 'state.json'):
        if item.resolve(strict=True) != folder.resolve() / item.name or item.stat().st_nlink != 1:
            raise ValueError
    state = read_state(folder)
    result = state['result']
    rows = result['sentences']
    if (state['task_id'] != task_id or state['status'] != 'completed' or state['engine'] not in LOCAL_ENGINES
            or options.index > len(rows) or path.stat().st_size > 256 * 1024 * 1024
            or result['audio_sha256'] != _audio_digest(path)):
        raise ValueError
    if baseline is not None and (
        state.get('retake_of') != options.task_id or state['engine'] != baseline['engine']
        or state.get('original_sha256') != baseline['result']['audio_sha256']
        or [r['index'] for r in rows if r.get('retaken')] != [options.index]
        or [r['text'] for r in rows] != [r['text'] for r in baseline['result']['sentences']]
    ):
        raise HTTPException(422, '请选择从同一原版直接补录、仅重录指定原句且未改文字的版本。')
    row = rows[options.index - 1]
    with wave.open(str(path), 'rb') as audio:
        rate = audio.getframerate()
        left, right = row['start_frame'], row['end_frame']
        if (not 8000 <= rate <= 48000 or audio.getsampwidth() != 2 or audio.getnchannels() != 1
                or not 0 <= left < right <= audio.getnframes() or row['index'] != options.index):
            raise ValueError
        pad = round(options.context_s * rate)
        start, end = max(0, left - pad), min(audio.getnframes(), right + pad)
        if end - start > 24 * rate:
            raise HTTPException(422, '每版试听含上下文最多 24 秒，请减小 context_s 或直接下载整段。')
        audio.setpos(start)
        pcm = audio.readframes(end - start)
        if len(pcm) != (end - start) * 2:
            raise ValueError
        return state, rate, pcm


def _uploaded_music(user: int, audio_id: str):
    from .editor import EDITOR_DIR, media_kind, upload_path
    if media_kind(Path(audio_id)) != 'audio':
        raise HTTPException(422, '请选择已上传的背景音乐文件，不要传视频、图片或字幕。')
    try:
        root = EDITOR_DIR.resolve() / f'user_{user}' / 'uploads'
        source = upload_path(user, audio_id, create=False)
        if source != root / audio_id or not source.is_file() or source.stat().st_nlink != 1:
            raise FileNotFoundError
        return source
    except (OSError, RuntimeError):
        raise HTTPException(404, '找不到该音频，请从当前账号的已上传素材中选择背景音乐。') from None


@router.post('/tts/audition', response_class=Response)
def tts_audition(data: AuditionRequest, request: Request):
    """Render a listening copy only. Never call a voice engine or promote a take."""
    import numpy as np
    from .music_analysis import _decode, _RATE

    ids = [data.task_id, *data.candidates]
    if len(set(ids)) != len(ids) or any(not _TASK_ID.fullmatch(i) for i in ids):
        raise HTTPException(422, '请选择不同的本机任务号。')
    user = _user(request)
    original, clips = None, []
    try:
        for task in ids:
            state, rate, pcm = _audition_excerpt(user, task, data, original)
            if original is None:
                original, sample_rate = state, rate
            elif rate != sample_rate:
                raise ValueError
            clips.append(np.frombuffer(pcm, dtype='<i2'))
    except (KeyError, IndexError, TypeError, OSError, RuntimeError, ValueError, EOFError, wave.Error):
        raise HTTPException(422, '请核对本人已完成的本机配音、句子序号、音频文件及逐句采样点。') from None
    music = None
    if data.music_id:
        source = _uploaded_music(user, data.music_id)
        length = max(map(len, clips))
        try:
            background = _decode(source, data.music_start_s, length / sample_rate)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if len(background) + 1 < length * _RATE / sample_rate:
            raise HTTPException(422, '配乐剩余时长不足，请调整音乐起点。')
        music = np.interp(np.arange(length) * _RATE / sample_rate, np.arange(len(background)), background)
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as out:
        out.setparams((1, 2, sample_rate, 0, 'NONE', 'not compressed'))
        for i, clip in enumerate(clips):
            if i:
                out.writeframes(b'\0\0' * round(.75 * sample_rate))
            if music is not None:
                clip = np.clip(.83 * clip + 4096 * music[:len(clip)], -32768, 32767).astype('<i2')
            out.writeframes(clip.tobytes())
    return Response(content=buf.getvalue(), media_type='audio/wav', headers={'Cache-Control': 'no-store'})


@router.post('/music/analyze')
def music_analyze(data: MusicAnalysisRequest, request: Request):
    from .music_analysis import analyze_music
    source = _uploaded_music(_user(request), data.audio_id)
    if not _MUSIC_LOCK.acquire(blocking=False):
        raise HTTPException(429, '本机正在分析另一段音乐，请稍后再试。')
    try:
        return analyze_music(source, start_s=data.start_s, duration_s=data.duration_s, fps=data.fps,
                             target_s=data.target_s)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        _MUSIC_LOCK.release()
