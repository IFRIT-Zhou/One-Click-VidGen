# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 Zhou Ruoyu and He Yun
# AGPL-3.0 Section 7 terms: ../../ADDITIONAL_TERMS.md

from .cloud_image_channel import DEFAULT_IMAGE_SIZE, ImageMethod, ImageSize, apizn_canvas
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import pymysql
import requests
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from .auth import COOKIE_NAME, current_user_from_request, local_auth_enabled, local_user, require_user, sign_session
from .config import _parse_env_lines, save_project_env_values
from .local_access import WorkspaceMediaFiles, local_request_boundary
from .cloud_client import CloudApiError, cloud_client_for, load_cloud_config, tts_queue_accepting
from .cloud_tts import build_quote_payload
from .diagnostics import create_diagnostic_package
from .db import (
    authenticate_user,
    create_user,
    db_status,
    ensure_local_user,
    init_database,
    list_media_assets,
    sole_user_id,
)
from .gemini_client import (
    LANGUAGE_PROVIDER_OPTIONS,
    language_base_url,
    language_model_allowed,
    language_provider_configured,
    language_provider_models,
    language_provider_status,
)
from .indextts25_local import (
    EMOTIONS,
    default_voice_id,
    load_indextts25_config,
    resolve_voice_reference,
    voice_presets,
)
from .local_tts_component import component_status as local_tts_component_status, start_install as start_local_tts_install
from .qwen_tts import DEFAULT_VOICE as DEFAULT_QWEN_VOICE, UNSUPPORTED_DIRECTION, voice_supports_instructions
from .drama3_local import ready as drama3_ready, validate_reference_audio as validate_drama3_reference_audio
from .editor import (
    edit_store,
    list_uploads,
    render_artifact_path,
    save_upload,
    upload_path,
)
from .pipeline import (
    JOBS_DIR, OUTPUT_DIR, PROJECT_ROOT, GenerationCancelled, SUBTITLE_VIDEO_STYLES,
    initialize_step_workflow, is_step_workflow_v2, normalize_project_name,
    persist_step_workflow_state, render_standalone_subtitle_video, step_workflow_output_dir,
    store, system_subtitle_fonts, validate_step_audio_snapshot, validate_visual_coverage,
    user_reference_image_path, user_upload_path,
)
from . import poster_review, poster_rescue
from .visual_editor import IMAGE_EXTENSIONS, visual_editor
from .tts_editor import tts_editor
from module4_video_render import (
    CONTENT_MODE_SCIENCE,
    CONTENT_MODE_PURE_SCIENCE,
    CONTENT_MODE_GENERAL,
    CONTENT_MODE_STORY,
    DEFAULT_VISUAL_PROMPT_SYSTEM,
    GENERAL_VISUAL_PROMPT_SYSTEM,
    GENERAL_VISUAL_STYLE,
    DEFAULT_GLOBAL_CHARACTER_PROMPT,
    DEFAULT_VISUAL_STYLE,
    SCIENCE_GLOBAL_CHARACTER_PROMPT,
    SCIENCE_VISUAL_PROMPT_SYSTEM,
    SCIENCE_VISUAL_STYLE,
    PURE_SCIENCE_VISUAL_PROMPT_SYSTEM,
    PURE_SCIENCE_VISUAL_STYLE,
    build_visual_prompt_system,
)
from bgm_mixer import mix_bgm_into_videos
from story_agents import (
    AGENT0_SYSTEM_PROMPT,
    PURE_SCIENCE_AGENT0_SYSTEM_PROMPT,
    PURE_SCIENCE_TIMELINE_AGENT_SYSTEM_PROMPT,
    TIMELINE_AGENT_SYSTEM_PROMPT,
)

MAX_SCRIPT_CHARACTERS = 12_000
SERVER_STARTED_AT = time.time()


def _project_config_values() -> dict[str, str]:
    """Return effective configuration using the same precedence as runtime code."""
    values = _parse_env_lines(PROJECT_ROOT / ".env")
    values.update({key: value for key, value in os.environ.items() if value is not None})
    return values


def _ffmpeg_preflight() -> tuple[bool, str]:
    portable_dir = PROJECT_ROOT / "tools" / "ffmpeg" / "bin"
    portable_ffmpeg = portable_dir / "ffmpeg.exe"
    portable_ffprobe = portable_dir / "ffprobe.exe"
    if portable_ffmpeg.is_file() and portable_ffprobe.is_file():
        return True, "便携 FFmpeg 与 FFprobe 完整"
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg and ffprobe:
        return True, f"系统 FFmpeg 与 FFprobe 可用（{ffmpeg}）"
    missing = [name for name, path in (("FFmpeg", ffmpeg), ("FFprobe", ffprobe)) if not path]
    return False, f"缺少 {' 和 '.join(missing)}"


def _open_windows_explorer(path: Path, *, select_file: bool = False) -> None:
    """Open Explorer visibly even when the backend itself was launched hidden."""
    if os.name != "nt":
        raise OSError("Windows Explorer is only available on Windows")
    target = path.resolve()
    if not target.exists():
        raise FileNotFoundError(str(target))
    # The portable launcher starts backend consoles with a hidden window.
    # A child created with Popen can inherit that hidden startup state.  Ask the
    # Windows shell explicitly for SW_SHOWNORMAL so Explorer is actually shown,
    # and validate ShellExecuteW's documented <= 32 failure result.
    import ctypes

    shell_execute = ctypes.windll.shell32.ShellExecuteW
    shell_execute.restype = ctypes.c_void_p
    if select_file:
        executable = "explorer.exe"
        parameters = f'/select,"{target}"'
    else:
        executable = str(target)
        parameters = None
    result = shell_execute(None, "open", executable, parameters, None, 1)
    result_code = int(result or 0)
    if result_code <= 32:
        raise OSError(f"Windows ShellExecuteW failed with code {result_code}")


class BgmTrackRequest(BaseModel):
    asset_id: str = Field(min_length=1, max_length=180)
    volume_db: float = Field(default=-10, ge=-60, le=6)


class GenerateRequest(BaseModel):
    intro_video_id: str = Field(default='', max_length=180)
    outro_video_id: str = Field(default='', max_length=180)
    @field_validator("tts_voice_id", mode="before")
    @classmethod
    def migrate_null_local_voice(cls, value):
        # Older cluster revoicing saved this irrelevant local field as null.
        # Keep the schema strict otherwise; cluster_voice_id is never changed.
        return "voice_05.wav" if value is None else value

    project_name: str = Field(default="", max_length=80)
    script: str = ""
    module1_only: bool = False
    subtitle_only: bool = False
    subtitle_use_correction: bool = True
    content_mode: Literal["urban_suspense", "science_explainer", "pure_science", "general"] = "urban_suspense"
    director_strategy: Literal["stable", "enhanced_beta"] = "stable"
    scene_references_enabled: bool = True
    skip_tts: bool = False
    source_audio_id: str | None = None
    skip_text_correction: bool = False
    auto_split_long_text: bool = True
    split_text_threshold: int = Field(default=3000, ge=800, le=12000)
    tts_voice_id: str = Field(default_factory=lambda: default_voice_id(), max_length=180)
    tts_speed: float = Field(default=1, ge=0.5, le=2)
    tts_volume: float = Field(default=1, ge=0.1, le=10)
    tts_pitch: int = Field(default=0, ge=-12, le=12)
    tts_parallelism: int = Field(default=1, ge=1, le=3)
    # ``indextts2`` remains accepted only to migrate historical presets and
    # archived requests. New local work always runs IndexTTS-2.5.
    tts_engine: Literal["indextts2", "indextts25", "cluster", "qwen", "drama3"] = "indextts25"
    drama3_reference_text: str = Field(default='', max_length=2000)
    tts_emotion: str | None = Field(default=None, max_length=30)
    tts_emotion_weight: float = Field(default=0.65, ge=0, le=1)
    tts_english_normalization: bool = False
    tts_pronunciation: str | None = Field(default=None, max_length=200)
    # ``uploaded`` is the name used by the currently deployed cloud API.
    # ``custom`` remains accepted for compatibility with the written contract
    # and parameter presets saved by earlier client versions.
    cluster_voice_type: Literal["preset", "uploaded", "custom"] = "preset"
    cluster_voice_id: str | None = Field(default=None, max_length=180)
    qwen_tts_instructions: str | None = Field(default=None, max_length=1600)
    qwen_tts_voice: str = Field(default=DEFAULT_QWEN_VOICE, min_length=1, max_length=80)
    qwen_tts_optimize_instructions: bool = False
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    visual_style: str = "video-edit-agent"
    visual_backend: str | None = "poster"
    use_cloud_image_pool: bool = False
    language_route: Literal['project', 'cloud', 'personal'] = 'project'
    method: ImageMethod = "running"
    size: ImageSize = DEFAULT_IMAGE_SIZE
    image_profile_id: str | None = Field(default=None, max_length=80)
    image_resolution: Literal["1k", "2k", "4k"] | None = '2k'
    video_render_variant: Literal["subtitles", "raw", "both"] = "both"
    image_transition: Literal['none','layered','brush','pencil','dissolve','black','white','left','right','up','down'] = 'none'
    video_orientation: Literal['landscape', 'portrait'] = 'landscape'
    subtitle_layouts: dict[str, Any] = Field(default_factory=dict)
    bgm_enabled: bool = False
    bgm_tracks: list[BgmTrackRequest] = Field(default_factory=list)
    bgm_fade_enabled: bool = False
    bgm_fade_duration: float = Field(default=1, ge=0.1, le=30)
    step_mode: bool = False
    dynamic_video: bool = False
    # Keep the same persisted, resumable stage workflow while allowing OCV to
    # accept each successful review gate on the user's behalf.
    dynamic_auto_advance: bool = False
    dynamic_text_mode: Literal['text_assisted', 'visual_first', 'medical_paper'] = 'text_assisted'
    video_generation_backend: Literal['api', 'comfyui', 'cloud_h3'] = 'api'
    comfyui_profile_id: str = Field(default='', max_length=80)
    comfyui_h3_prompt_agent: bool = False
    comfyui_reference_audio: bool = False
    presenter_mode: bool = False
    presenter_reference_id: str = Field(default='', max_length=200)
    visual_prompt_mode: Literal["simple", "full"] = "simple"
    visual_pacing_preset: Literal["auto", "slow", "standard", "fast", "custom"] = "standard"
    dynamic_max_shot_duration: int = Field(default=14, ge=4, strict=True)
    dynamic_cluster_duration_recommended: bool = True
    visual_min_duration: float | None = Field(default=None, ge=4, le=20)
    visual_target_duration: float | None = Field(default=None, ge=5, le=30)
    visual_max_duration: float | None = Field(default=None, ge=6, le=40)
    visual_max_slides: int | None = Field(default=None, ge=1, le=12)
    visual_style_prompt: str | None = Field(default=None, max_length=1000)
    global_character_prompt: str | None = Field(default=None, max_length=2000)
    protagonist_reference_image_id: str | None = Field(default=None, max_length=180)
    reference_image_ids: list[str] = Field(default_factory=list, max_length=6)
    reference_image_notes: dict[str, str] = Field(default_factory=dict, max_length=6)
    reference_image_labels: dict[str, str] = Field(default_factory=dict, max_length=6)
    reference_image_kinds: dict[str, str] = Field(default_factory=dict, max_length=6)
    story_environment_prompt: str | None = Field(default=None, max_length=2000)
    visual_prompt_system: str | None = Field(default=None, max_length=4000)
    agent0_prompt_system: str | None = Field(default=None, max_length=12000)
    agent1_prompt_system: str | None = Field(default=None, max_length=12000)

    @model_validator(mode='after')
    def check_image_canvas(self):
        if self.use_cloud_image_pool and self.method == 'apizn':
            _, self.size = apizn_canvas(
                '9:16' if self.video_orientation == 'portrait' else '16:9',
                self.size if 'size' in self.model_fields_set else None,
                self.image_resolution if 'image_resolution' in self.model_fields_set else None)
            self.image_resolution = '1k'
        return self


class ParameterPresetRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    parameters: dict[str, Any]


class StepWorkflowAdvanceRequest(BaseModel):
    action: Literal["confirm_audio", "start_visual", "preview_prompts", "confirm_prompts", "confirm_visual", "start_render"]
    parameters: dict[str, Any] = Field(default_factory=dict)


class StepWorkflowSubtitleRequest(BaseModel):
    updates: dict[str, str] = Field(min_length=1, max_length=300)


class RetryTtsRequest(BaseModel):
    parameters: dict[str, Any] = Field(default_factory=dict)


class SwitchTtsRequest(BaseModel):
    model_config = {"extra": "forbid"}
    parameters: dict[str, Any]
    expected_tts_engine: Literal["indextts2", "indextts25", "cluster", "qwen", "drama3"]
    confirm_remote_tts: bool = Field(default=False, strict=True)


class AgentPromptPresetRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    visual_prompt_system: str = Field(min_length=1, max_length=4000)
    agent0_prompt_system: str | None = Field(default=None, max_length=12000)
    agent1_prompt_system: str | None = Field(default=None, max_length=12000)
    agent2_director_theme: str | None = Field(default=None, max_length=40)
    content_mode: Literal["urban_suspense", "science_explainer", "pure_science", "general"] | None = None


class VisualRedrawRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=12000)
    # This override belongs only to the redraw request. It is deliberately
    # separate from the saved image API settings and job-wide configuration.
    image_resolution: Literal["1k", "2k", "4k"] | None = None
    # One existing project frame can be locked as reference image 1.  Local
    # uploads follow it as images 2-4.
    reference_macro_ids: list[str] = Field(default_factory=list, max_length=1)
    reference_upload_ids: list[str] = Field(default_factory=list, max_length=3)
    use_scene_reference: bool = True


class VisualBaselineRequest(BaseModel):
    prompt: str | None = Field(default=None, max_length=12000)


class SubtitleRenderRequest(BaseModel):
    style: Literal["black_white_outline", "white_black_outline", "yellow_bg_black", "white_bg_black", "navy_bg_white"] = "navy_bg_white"
    font_name: str = Field(default="Microsoft YaHei", min_length=1, max_length=100)
    bgm_enabled: bool = False
    bgm_tracks: list[BgmTrackRequest] = Field(default_factory=list)
    bgm_fade_enabled: bool = False
    bgm_fade_duration: float = Field(default=1, ge=0.1, le=30)


class VisualRenderRequest(BaseModel):
    intro_video_id: str | None = Field(default=None, max_length=180)
    outro_video_id: str | None = Field(default=None, max_length=180)
    image_transition: Literal['none','layered','brush','pencil','dissolve','black','white','left','right','up','down'] = 'none'
    mode: Literal["subtitles", "raw", "both"] = "both"
    video_orientation: Literal['landscape', 'portrait'] | None = None
    subtitle_layouts: dict[str, Any] | None = None
    # None means "keep using the BGM already archived with this project".
    # Supplying True/False explicitly replaces or clears that archive.
    bgm_enabled: bool | None = None
    bgm_tracks: list["VisualBgmTrackRequest"] = Field(default_factory=list)
    bgm_fade_enabled: bool = False
    bgm_fade_duration: float = Field(default=1, ge=0.1, le=30)


class VisualBgmTrackRequest(BaseModel):
    asset_id: str | None = Field(default=None, max_length=180)
    archived_filename: str | None = Field(default=None, max_length=180)
    volume_db: float = Field(default=-10, ge=-60, le=6)
    duration_seconds: float | None = Field(default=None, ge=0, le=86400)


class VisualTimingAdjustRequest(BaseModel):
    action: Literal["extend_prev", "extend_next", "shrink_prev", "shrink_next"]


class VisualTimingHistoryRequest(BaseModel):
    history_id: str = Field(min_length=1, max_length=260)


class VisualPictureInsertRequest(BaseModel):
    source_macro_id: str = Field(min_length=1, max_length=180)
    first_slide_id: str = Field(min_length=1, max_length=180)


class VisualSubtitleUpdateRequest(BaseModel):
    updates: dict[str, str] = Field(min_length=1, max_length=200)


class VisualSubtitleHistoryRequest(BaseModel):
    history_id: str = Field(min_length=1, max_length=120)


class VisualSubtitleBoundaryPreviewRequest(BaseModel):
    left_slide_id: str = Field(min_length=1, max_length=180)


class VisualSubtitleBoundaryApplyRequest(BaseModel):
    left_slide_id: str = Field(min_length=1, max_length=180)
    boundary: float = Field(ge=0, le=86400)


class VisualSubtitleHideRequest(BaseModel):
    slide_id: str = Field(min_length=1, max_length=180)
    mode: Literal["blank", "merge_previous", "merge_next"]


class VisualSubtitleRestoreRequest(BaseModel):
    slide_id: str = Field(min_length=1, max_length=180)
    force: bool = False


class VisualSubtitleSplitRequest(BaseModel):
    slide_id: str = Field(min_length=1, max_length=180)
    left_text: str = Field(min_length=1, max_length=1200)
    right_text: str = Field(min_length=1, max_length=1200)
    boundary: float = Field(ge=0, le=86400)


class TtsSegmentRegenerateRequest(BaseModel):
    indices: list[int] = Field(min_length=1, max_length=20)
    tts_text_overrides: dict[int, str] = Field(default_factory=dict)
    subtitle_text_overrides: dict[int, str] = Field(default_factory=dict)
    tts_voice_id: str | None = Field(default=None, max_length=180)
    tts_speed: float | None = Field(default=None, ge=0.5, le=2)
    tts_volume: float | None = Field(default=None, ge=0.1, le=10)
    tts_pitch: int | None = Field(default=None, ge=-12, le=12)
    tts_parallelism: int | None = Field(default=None, ge=1, le=3)
    tts_emotion: str | None = Field(default=None, max_length=30)
    tts_emotion_weight: float | None = Field(default=None, ge=0, le=1)
    cluster_voice_type: Literal["preset", "uploaded", "custom"] | None = None
    cluster_voice_id: str | None = Field(default=None, max_length=180)
    qwen_voice: str | None = Field(default=None, max_length=80)
    qwen_instructions: str | None = Field(default=None, max_length=1600)


class TtsBoundaryPauseRequest(BaseModel):
    left_index: int = Field(ge=1)
    seconds: float = Field(ge=0, le=30)


class TtsRebuildAudioRequest(BaseModel):
    pauses: dict[int, float] = Field(default_factory=dict)
    subtitle_text_overrides: dict[int, str] = Field(default_factory=dict)
    subtitle_only_overrides: dict[int, str] = Field(default_factory=dict)
    expected_revision: int | None = Field(default=None, ge=0)


class TtsSubtitleOnlyRequest(BaseModel):
    updates: dict[int, str]
    expected_revision: int | None = Field(default=None, ge=0)


class TtsStructureRequest(BaseModel):
    action: Literal['insert', 'delete']
    expected_revision: int = Field(ge=0)
    indices: list[int] = Field(default_factory=list, max_length=200)
    anchor_index: int | None = Field(default=None, ge=1)
    position: Literal['before', 'after'] = 'after'
    text: str = Field(default='', max_length=1200)
    pause_after: float = Field(default=0, ge=0, le=30)


class TtsTokenCountRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=24)


class TtsResegmentPart(BaseModel):
    text: str = Field(min_length=1, max_length=1200)
    tts_text: str | None = Field(default=None, max_length=1200)
    pause_after: float = Field(default=0, ge=0, le=30)


class TtsResegmentRequest(BaseModel):
    sync_text: bool = False
    start_index: int = Field(ge=1)
    replace_count: Literal[1, 2]
    parts: list[TtsResegmentPart] = Field(min_length=1, max_length=24)
    tts_voice_id: str | None = Field(default=None, max_length=180)
    tts_speed: float | None = Field(default=None, ge=0.5, le=2)
    tts_volume: float | None = Field(default=None, ge=0.1, le=10)
    tts_pitch: int | None = Field(default=None, ge=-12, le=12)
    tts_parallelism: int | None = Field(default=None, ge=1, le=3)
    tts_emotion: str | None = Field(default=None, max_length=30)
    tts_emotion_weight: float | None = Field(default=None, ge=0, le=1)
    cluster_voice_type: Literal["preset", "uploaded", "custom"] | None = None
    cluster_voice_id: str | None = Field(default=None, max_length=180)
    qwen_voice: str | None = Field(default=None, max_length=80)
    qwen_instructions: str | None = Field(default=None, max_length=1600)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    name: str | None = Field(default=None, max_length=120)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=200)


class CloudRegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    captcha_token: str | None = Field(default=None, max_length=2048)


class CloudLoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)


class CloudRecoveryEmailRequest(BaseModel):
    email: EmailStr


class CloudRecoveryConfirmRequest(CloudRecoveryEmailRequest):
    code: str = Field(pattern=r"^[0-9]{6}$")
    password: str = Field(min_length=10, max_length=200)


class CloudRechargeRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=120)
    payment_provider: str = Field(min_length=1, max_length=40)


class ApiKeySettingsRequest(BaseModel):
    language_provider: Literal[
        "gemini", "runninghub", "gemini_official",
        "anthropic", "anthropic_official",
        "deepseek", "deepseek_official",
        "openai", "openai_official",
        "qwen", "qwen_official",
        "kimi", "kimi_official",
        "glm", "glm_official", "custom"
    ] | None = None
    language_model: str | None = Field(default=None, max_length=256)
    language_api_base_url: str | None = Field(default=None, max_length=2048)
    language_api_key: str | None = Field(default=None, max_length=2048)
    custom_llm_thinking_mode: Literal["follow", "disabled", "enabled"] | None = None
    custom_llm_reasoning_compat: bool | None = None
    custom_llm_reply_timeout: int | None = Field(default=None, ge=10, le=600)
    image_api_base_url: str | None = Field(default=None, max_length=2048)
    image_model: str | None = Field(default=None, max_length=256)
    image_resolution: str | None = Field(default=None, max_length=64)
    image_api_key: str | None = Field(default=None, max_length=2048)
    image_api_keys: list[str] = Field(default_factory=list, max_length=10)
    image_concurrency_mode: Literal["auto", "manual"] | None = None
    image_per_key_concurrency: int | None = Field(default=None, ge=1, le=16)
    image_total_concurrency: int | None = Field(default=None, ge=1, le=64)
    qwen_tts_api_key: str | None = Field(default=None, max_length=2048)


class EditRequest(BaseModel):
    video_id: str
    audio_id: str | None = None
    subtitle_id: str | None = None
    trim_start: float = Field(default=0, ge=0)
    trim_end: float = Field(default=0, ge=0)
    video_volume: float = Field(default=1, ge=0, le=3)
    audio_volume: float = Field(default=0.8, ge=0, le=3)
    audio_offset: float = Field(default=0, ge=0)
    burn_subtitles: bool = True


app = FastAPI(title="Voice Over Video API")
from .announcements import router as announcements_router
app.include_router(announcements_router)
from .image_studio import router as image_studio_router
app.include_router(image_studio_router)
if local_auth_enabled():
    from .drama3_component import router as drama3_component_router
    app.include_router(drama3_component_router)
_realita_studio = None
if local_auth_enabled() and os.getenv("OCV_REALITA_STUDIO", "1") == "1":
    from . import realita_studio as _realita_studio
    app.include_router(_realita_studio.router)
from .comfyui_bridge import router as comfyui_bridge_router
app.include_router(comfyui_bridge_router)
from .managed_comfyui import router as managed_comfyui_router
app.include_router(managed_comfyui_router)
from .video_studio import router as video_studio_router
app.include_router(video_studio_router)
from .codex_bridge import router as codex_bridge_router
app.include_router(codex_bridge_router)
from .video_model_config import router as video_model_config_router
from .video_generation import router as video_generation_router
from .video_export import reconcile_completed_projects, router as video_export_router
app.include_router(video_model_config_router)
app.include_router(video_generation_router)
app.include_router(video_export_router)
from .storyboard_preview import router as storyboard_preview_router
app.include_router(storyboard_preview_router)
from .image_layer_packs import router as image_layer_pack_router
app.include_router(image_layer_pack_router)
from .vibe_preview import router as vibe_preview_router
app.include_router(vibe_preview_router)
from .vibe_routing import router as vibe_routing_router
from .vibe_design import router as vibe_design_router
from .vibe_adoption import router as vibe_adoption_router
app.include_router(vibe_routing_router)
app.include_router(vibe_design_router)
app.include_router(vibe_adoption_router)
from .vibe_config import router as vibe_config_router
from .vibe_cloud import router as vibe_cloud_router
from .vibe_shotcraft_gallery import router as vibe_shotcraft_gallery_router
app.include_router(vibe_config_router)
app.include_router(vibe_cloud_router)
app.include_router(vibe_shotcraft_gallery_router)
from .vibe_anchored.service import router as vibe_anchored_router
app.include_router(vibe_anchored_router)
from .image_route_default import router as image_route_default_router
app.include_router(image_route_default_router)
from .ocv_mcp_endpoint import router as ocv_mcp_endpoint_router
app.include_router(ocv_mcp_endpoint_router)
from .agent_ops import router as agent_ops_router
app.include_router(agent_ops_router)
from .agent_budget import router as agent_budget_router
app.include_router(agent_budget_router)
from .service_nodes import router as service_nodes_router
app.include_router(service_nodes_router)
from .agent_shot_kit import router as agent_shot_kit_router, toolbox_router as agent_toolbox_router
app.include_router(agent_shot_kit_router)
app.include_router(agent_toolbox_router)
from .agent_review import router as agent_review_router
app.include_router(agent_review_router)
from .seam_review import router as seam_review_router
app.include_router(seam_review_router)
from .agent_tools import router as agent_tools_router
app.include_router(agent_tools_router)
from .agent_voice_design import router as agent_voice_design_router
app.include_router(agent_voice_design_router)
from .agent_video_tool import router as agent_video_tool_router
app.include_router(agent_video_tool_router)
from .voice_reference_text import router as voice_reference_router
app.include_router(voice_reference_router)
from .image_profiles import router as image_profiles_router
app.include_router(image_profiles_router)
from .subtitle_preview import router as subtitle_preview_router
app.include_router(subtitle_preview_router)
from . import subtitle_fonts
app.include_router(subtitle_fonts.router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:5173",
        "http://localhost:5173",
        "http://127.0.0.1:5174",
        "http://localhost:5174",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

WORKSPACE_DIR = PROJECT_ROOT / "workspace"
app.middleware("http")(local_request_boundary)
PARAMETER_PRESETS_DIR = PROJECT_ROOT / "saved_parameters"
AGENT_PROMPT_PRESETS_DIR = PROJECT_ROOT / "saved_agent_prompts"
PLUGINS_DIR = PROJECT_ROOT / "plugins"
if WORKSPACE_DIR.exists():
    app.mount("/workspace", WorkspaceMediaFiles(directory=str(WORKSPACE_DIR)), name="workspace")


@app.on_event("startup")
def startup() -> None:
    init_database()
    if db_status()["ready"]:
        if local_auth_enabled():
            user = local_user()
            ensure_local_user(int(user["id"]), str(user["email"]), str(user["name"]))
        store.load_persisted()
        edit_store.load_persisted()
        store.import_legacy_jobs(sole_user_id())
        reconcile_completed_projects()


def list_files(patterns: list[str]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for pattern in patterns:
        for path in PROJECT_ROOT.glob(pattern):
            if path.is_file():
                if path.name in {"requirements.txt", "package-lock.json", "package.json"}:
                    continue
                items.append(
                    {
                        "name": path.name,
                        "path": str(path.relative_to(PROJECT_ROOT)),
                    }
                )
    return sorted(items, key=lambda item: item["name"])


def _plugin_manifest_items() -> list[dict[str, Any]]:
    """Read plugin metadata without importing or executing third-party code."""
    PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    plugin_root = PLUGINS_DIR.resolve()
    items: list[dict[str, Any]] = []
    for folder in sorted(PLUGINS_DIR.iterdir(), key=lambda path: path.name.lower()):
        if not folder.is_dir() or folder.name.startswith("."):
            continue
        try:
            resolved_folder = folder.resolve()
            resolved_folder.relative_to(plugin_root)
        except (OSError, ValueError):
            continue
        manifest_path = resolved_folder / "plugin.json"
        if not manifest_path.is_file():
            continue
        record: dict[str, Any] = {
            "folder": folder.name,
            "manifest_version": 0,
            "id": folder.name,
            "name": folder.name,
            "version": "0.0.0",
            "author": "未知作者",
            "description": "",
            "type": "placeholder",
            "ocv_version": "",
            "permissions": [],
            "enabled": not (resolved_folder / "disabled").exists(),
            "valid": False,
            "issue": "",
            "framework_only": True,
        }
        try:
            if manifest_path.stat().st_size > 256 * 1024:
                raise ValueError("plugin.json 超过 256 KB")
            payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("plugin.json 顶层必须是对象")
            manifest_version = payload.get("manifest_version")
            if manifest_version != 1:
                raise ValueError("当前仅支持 manifest_version = 1")
            plugin_id = str(payload.get("id") or folder.name).strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", plugin_id):
                raise ValueError("插件 id 只能包含字母、数字、点、下划线和连字符")
            permissions = payload.get("permissions") or []
            if not isinstance(permissions, list):
                raise ValueError("permissions 必须是数组")
            record.update(
                {
                    "manifest_version": manifest_version,
                    "id": plugin_id,
                    "name": str(payload.get("name") or plugin_id).strip()[:120],
                    "version": str(payload.get("version") or "0.0.0").strip()[:40],
                    "author": str(payload.get("author") or "未知作者").strip()[:120],
                    "description": str(payload.get("description") or "").strip()[:500],
                    "type": str(payload.get("type") or "placeholder").strip()[:80],
                    "ocv_version": str(payload.get("ocv_version") or "").strip()[:80],
                    "permissions": [str(item).strip()[:120] for item in permissions[:32]],
                    "valid": True,
                }
            )
            if record['type'] == 'director_profile':
                from .director_extensions import read_profile
                read_profile(resolved_folder)
                record['framework_only'] = False
            elif record['type'] == 'production_bridge':
                from .codex_bridge import plugin_valid
                if not plugin_valid(resolved_folder):
                    raise ValueError('未识别的制作桥插件；不执行任意插件代码')
                record['framework_only'] = False
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError, AttributeError) as exc:
            record['valid'] = False
            record["issue"] = str(exc)
        items.append(record)
    return items


def _launcher_tasks() -> list[dict[str, Any]]:
    from . import video_studio
    tasks = store.active_job_summary() + edit_store.active_job_summary()
    # ACTIVE holds absolute project paths. Report only the count, never paths.
    tasks.extend({"id": f"video-studio-{i}", "status": "running", "step": "video_studio", "progress": 0}
                 for i in range(len(video_studio.ACTIVE)))
    if _realita_studio is not None and _realita_studio.busy():
        tasks.append({"id": "realita-studio", "status": "running", "step": "realita", "progress": 0})
    return tasks


@app.get("/api/health")
def health() -> dict[str, Any]:
    from .indextts25_local import tts25_gpu_status
    from .release_version import release_info
    indextts25 = load_indextts25_config()
    local_tts_component = local_tts_component_status()
    cloud = load_cloud_config()
    active_tasks = _launcher_tasks()
    return {
        "ok": True,
        "release": release_info(),
        **({"realita_lab": True} if _realita_studio is not None else {}),
        # Stable aliases used by older launchers/frontends now describe 2.5.
        "tts_online": indextts25.ready,
        "tts_provider": "official IndexTTS-2.5 (local GPU)",
        "tts_voice_id": indextts25.default_voice,
        "tts_autostart": False,
        "tts_api_base_url": None,
        "tts_device": indextts25.device,
        "tts_missing": indextts25.missing_resources(),
        "tts25_online": indextts25.ready,
        "tts25_gpu_status": tts25_gpu_status(),
        "drama3_online": drama3_ready(),
        "tts25_provider": "official IndexTTS-2.5 (local GPU)",
        "tts25_voice_id": indextts25.default_voice,
        "tts25_device": indextts25.device,
        "tts25_missing": indextts25.missing_resources(),
        "tts25_component": local_tts_component,
        "cloud": {
            "configured": cloud.configured,
            "base_url": cloud.base_url,
        },
        "mysql": db_status(),
        # Keep the old response key for frontend compatibility, but report the
        # currently selected language provider rather than assuming Gemini.
        "gemini": language_provider_status(),
        "backend_port": 8010,
        # The Windows launcher compares this timestamp with backend source files.
        # If code was updated while an old background process remained alive, it
        # can restart that stale process instead of silently reusing it.
        "server_started_at": SERVER_STARTED_AT,
        # Launcher reads this public, non-sensitive summary before any action
        # that could replace the backend process. It intentionally excludes
        # scripts, prompts, account data and file paths.
        "active_task_count": len(active_tasks),
        "active_tasks": active_tasks,
    }


@app.get("/api/runtime-state")
def runtime_state() -> dict[str, Any]:
    """Lightweight lifecycle status polled by Launcher; contains no user content."""
    active_tasks = _launcher_tasks()
    return {
        "ok": True,
        "server_started_at": SERVER_STARTED_AT,
        "active_task_count": len(active_tasks),
        "active_tasks": active_tasks,
    }


@app.get("/api/plugins")
def list_plugins(request: Request) -> dict[str, Any]:
    require_user(request)
    plugins = _plugin_manifest_items()
    return {
        "plugins": plugins,
        "directory": str(PLUGINS_DIR.resolve()),
        "framework_only": not any(p['valid'] and not p['framework_only'] for p in plugins),
        "execution_enabled": False,
        "notice": "支持可选导演配置与 AI 制作桥；仅使用宿主提供的受控接口，不执行任意第三方代码。",
    }


@app.get("/api/director-profiles")
def director_profiles(request: Request) -> dict[str, Any]:
    require_user(request)
    from .director_extensions import profiles
    return {'profiles': [{key: value[key] for key in ('id', 'label', 'description')}
                         for value in profiles(PLUGINS_DIR).values()]}


@app.post("/api/plugins/{folder_name}/toggle")
def toggle_plugin(folder_name: str, request: Request) -> dict[str, Any]:
    require_user(request)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", folder_name):
        raise HTTPException(status_code=400, detail="invalid plugin folder")
    plugin_root = PLUGINS_DIR.resolve()
    folder = (PLUGINS_DIR / folder_name).resolve()
    try:
        folder.relative_to(plugin_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid plugin folder") from exc
    if not folder.is_dir() or not (folder / "plugin.json").is_file():
        raise HTTPException(status_code=404, detail="plugin not found")
    marker = folder / "disabled"
    if marker.exists():
        marker.unlink()
        enabled = True
    else:
        marker.write_text("OCV plugin disabled by user.\n", encoding="utf-8")
        enabled = False
    item = next((item for item in _plugin_manifest_items() if item['folder'] == folder_name), {})
    return {"ok": True, "folder": folder_name, "enabled": enabled, "framework_only": item.get('framework_only', True)}


@app.post("/api/plugins/open-folder")
def open_plugins_folder(request: Request) -> dict[str, Any]:
    require_user(request)
    PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        raise HTTPException(status_code=501, detail="open-folder is currently supported on Windows only")
    try:
        _open_windows_explorer(PLUGINS_DIR)
    except (OSError, FileNotFoundError) as exc:
        raise HTTPException(status_code=500, detail=f"could not open plugins folder: {exc}") from exc
    return {"ok": True, "path": str(PLUGINS_DIR.resolve())}


@app.post("/api/tts/start")
def start_tts(request: Request) -> dict[str, Any]:
    require_user(request)
    indextts25 = load_indextts25_config()
    if indextts25.ready:
        return {
            "online": True,
            "launching": False,
            "started": False,
            "message": f"官方 IndexTTS-2.5 已就绪（{indextts25.device}）",
        }
    runtime_missing = indextts25.missing_runtime_resources()
    model_missing = indextts25.missing_model_resources()
    return {
        "online": False,
        "launching": False,
        "started": False,
        "message": (
            "本地 TTS 基础环境不完整：" + "、".join(runtime_missing)
            if runtime_missing
            else "本地 IndexTTS-2.5 权重尚未安装，可在声音设置中补充下载。缺少："
            + "、".join(model_missing)
        ),
    }


@app.get("/api/tts/local-component")
def local_tts_component(request: Request) -> dict[str, Any]:
    require_user(request)
    return local_tts_component_status()


@app.post("/api/tts/local-component/install")
def install_local_tts_component(request: Request) -> dict[str, Any]:
    require_user(request)
    try:
        return start_local_tts_install()
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/session")
def session(request: Request) -> dict[str, Any]:
    user = current_user_from_request(request)
    return {
        "user": user,
        "auth_mode": "local" if local_auth_enabled() else "account",
        "mysql": db_status(),
    }


def _cloud_error(exc: CloudApiError) -> HTTPException:
    suffix = f" [{exc.code}]" if exc.code else ""
    request_id = f"，请求 ID：{exc.request_id}" if exc.request_id else ""
    return HTTPException(
        status_code=exc.status_code,
        detail=f"{exc}{suffix}{request_id}",
        headers={"Retry-After": exc.retry_after} if exc.retry_after else None,
    )


def _cloud_for_request(request: Request):
    user = require_user(request)
    return user, cloud_client_for(int(user["id"]))


@app.get("/api/cloud/session")
def cloud_session(request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    return client.session_snapshot()


@app.post("/api/cloud/auth/register")
def cloud_register(payload: CloudRegisterRequest, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.register(str(payload.email), payload.password, payload.captcha_token)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/cloud/auth/login")
def cloud_login(payload: CloudLoginRequest, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.login(str(payload.email), payload.password)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/cloud/auth/password-reset/request")
def cloud_recovery_request(payload: CloudRecoveryEmailRequest, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.request_password_reset(str(payload.email))
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/cloud/auth/password-reset/confirm")
def cloud_recovery_confirm(payload: CloudRecoveryConfirmRequest, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.confirm_password_reset(str(payload.email), payload.code, payload.password)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/cloud/auth/logout")
def cloud_logout(request: Request) -> dict[str, bool]:
    _user, client = _cloud_for_request(request)
    try:
        client.logout()
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc
    return {"ok": True}


@app.get("/api/cloud/account")
def cloud_account(request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.account_summary()
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.get("/api/cloud/wallet/ledger")
def cloud_wallet_ledger(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    entry_type: str = Query(default="all", alias="type", max_length=40),
) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.wallet_ledger(page=page, page_size=page_size, entry_type=entry_type)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.get("/api/cloud/voices")
def cloud_voices(
    request: Request,
    voice_type: Literal["all", "preset", "uploaded", "custom"] = Query(default="all", alias="type"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.list_voices(voice_type=voice_type, page=page, page_size=page_size)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/cloud/voices")
def cloud_voice_upload(
    request: Request,
    file: UploadFile = File(...),
    display_name: str = Form(..., min_length=1, max_length=80),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=180),
) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".wav", ".mp3", ".flac"}:
        raise HTTPException(status_code=415, detail="集群参考音色只支持 WAV、MP3 或 FLAC")
    if file.size is not None and file.size > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="集群参考音色不能超过 20 MiB")
    try:
        return client.upload_voice(
            file_object=file.file,
            filename=Path(file.filename or f"voice{suffix}").name,
            content_type=str(file.content_type or "application/octet-stream"),
            display_name=display_name.strip(),
            idempotency_key=idempotency_key,
        )
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.get("/api/cloud/voices/{voice_id}")
def cloud_voice_detail(voice_id: str, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.get_voice(voice_id)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.get("/api/cloud/voices/{voice_id}/audio")
def cloud_voice_audio(voice_id: str, request: Request) -> StreamingResponse:
    _user, client = _cloud_for_request(request)
    try:
        upstream = client.stream_voice_audio(voice_id)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc

    def audio_blocks():
        try:
            for block in upstream.iter_content(chunk_size=256 * 1024):
                if block:
                    yield block
        finally:
            upstream.close()

    headers = {
        "Cache-Control": upstream.headers.get("Cache-Control", "private, max-age=3600"),
        "Content-Disposition": f'inline; filename="{Path(voice_id).name}"',
    }
    content_length = upstream.headers.get("Content-Length")
    if content_length and content_length.isdigit():
        headers["Content-Length"] = content_length
    return StreamingResponse(
        audio_blocks(),
        media_type=upstream.headers.get("Content-Type", "audio/wav"),
        headers=headers,
    )


@app.delete("/api/cloud/voices/{voice_id}")
def cloud_voice_delete(voice_id: str, request: Request) -> dict[str, bool]:
    _user, client = _cloud_for_request(request)
    try:
        client.delete_voice(voice_id)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc
    return {"ok": True}


@app.post("/api/cloud/quote")
def cloud_quote(payload: GenerateRequest, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.quote(build_quote_payload(payload.model_dump()))
    except (CloudApiError, ValueError) as exc:
        if isinstance(exc, CloudApiError):
            raise _cloud_error(exc) from exc
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/cloud/jobs")
def cloud_jobs(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: str | None = Query(default=None, max_length=40),
) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.list_jobs(page=page, page_size=page_size, status=status)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.get("/api/cloud/jobs/{cloud_job_id}")
def cloud_job(cloud_job_id: str, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.get_job(cloud_job_id)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/cloud/jobs/{cloud_job_id}/cancel")
def cloud_job_cancel(cloud_job_id: str, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.cancel_job(cloud_job_id)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/cloud/recharge/orders")
def cloud_recharge_order(
    payload: CloudRechargeRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=180),
) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.create_recharge_order(payload.model_dump(), idempotency_key=idempotency_key)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.get("/api/cloud/recharge/products")
def cloud_recharge_products(request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.list_recharge_products()
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.get("/api/cloud/recharge/orders/{order_id}")
def cloud_recharge_order_status(order_id: str, request: Request) -> dict[str, Any]:
    _user, client = _cloud_for_request(request)
    try:
        return client.get_recharge_order(order_id)
    except CloudApiError as exc:
        raise _cloud_error(exc) from exc


@app.post("/api/auth/register")
def register(payload: RegisterRequest, response: Response) -> dict[str, Any]:
    try:
        user = create_user(payload.email, payload.password, payload.name)
    except pymysql.err.IntegrityError:
        raise HTTPException(status_code=409, detail="邮箱已注册")
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"MySQL 不可用: {exc}")
    response.set_cookie(
        COOKIE_NAME,
        sign_session(int(user["id"])),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 14,
    )
    return {"user": user}


@app.post("/api/auth/login")
def login(payload: LoginRequest, response: Response) -> dict[str, Any]:
    try:
        user = authenticate_user(payload.email, payload.password)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"MySQL 不可用: {exc}")
    if not user:
        raise HTTPException(status_code=401, detail="邮箱或密码不正确")
    response.set_cookie(
        COOKIE_NAME,
        sign_session(int(user["id"])),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 14,
    )
    return {"user": user}


@app.post("/api/auth/logout")
def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(COOKIE_NAME)
    return {"ok": True}


@app.get("/api/settings")
def settings() -> dict[str, Any]:
    indextts25 = load_indextts25_config()
    last_visual_prompt = ""
    for job in store.list_recent():
        candidate = str(job.get("request", {}).get("visual_prompt_system") or "").strip()
        if candidate:
            last_visual_prompt = candidate
            break
    return {
        "scripts": list_files(["*.txt"]),
        "tts": {
            "model": "official IndexTTS-2.5 · local BF16",
            "voices": list(indextts25.available_voices()),
            "presets": [{key: voice.get(key, "") for key in ("id", "name", "gender", "description")}
                        for voice in voice_presets()["voices"]],
            "emotions": list(EMOTIONS),
            "defaults": {
                "voice_id": indextts25.default_voice,
                "speed": 1,
                "volume": 1,
                "pitch": 0,
                "parallelism": 1,
                "emotion": None,
                "emotion_weight": indextts25.emotion_weight,
                "english_normalization": False,
                "pronunciation": "",
            },
        },
        "model_options": [
            {"value": "gpt-4o-mini", "label": "OpenAI gpt-4o-mini"},
            {"value": "gpt-4.1-mini", "label": "OpenAI gpt-4.1-mini"},
            {"value": "openai/gpt-4o-mini", "label": "OpenRouter openai/gpt-4o-mini"},
            {"value": "google/gemini-2.5-flash-lite", "label": "OpenRouter Gemini Flash Lite"},
        ],
        "provider_notes": [
            "当前画面生成是 HTML/CSS 代码生成，不调用昂贵的图片生成接口。",
            "可把 base_url 设置为 OpenAI 兼容中转，例如 https://openrouter.ai/api/v1。",
            "不建议使用来路不明的低价转发站保存长期密钥；本地使用时可填临时 key。",
        ],
        "visual_prompt": {
            "default_system": DEFAULT_VISUAL_PROMPT_SYSTEM,
            "default_style": DEFAULT_VISUAL_STYLE,
            "default_character": DEFAULT_GLOBAL_CHARACTER_PROMPT,
            "last_used_system": last_visual_prompt,
            "modes": {
                CONTENT_MODE_STORY: {
                    "label": "都市惊悚",
                    "description": "人物、线索与悬念连续的阴森漫画故事",
                    "default_style": DEFAULT_VISUAL_STYLE,
                    "default_character": DEFAULT_GLOBAL_CHARACTER_PROMPT,
                    "default_system": DEFAULT_VISUAL_PROMPT_SYSTEM,
                    "default_agent0_system": AGENT0_SYSTEM_PROMPT,
                    "default_agent1_system": TIMELINE_AGENT_SYSTEM_PROMPT,
                },
                CONTENT_MODE_SCIENCE: {
                    "label": "口播科普",
                    "description": "红围巾短发少女的清晰科教漫画",
                    "default_style": SCIENCE_VISUAL_STYLE,
                    "default_character": SCIENCE_GLOBAL_CHARACTER_PROMPT,
                    "default_system": SCIENCE_VISUAL_PROMPT_SYSTEM,
                    "default_agent0_system": AGENT0_SYSTEM_PROMPT,
                    "default_agent1_system": TIMELINE_AGENT_SYSTEM_PROMPT,
                },
                CONTENT_MODE_PURE_SCIENCE: {
                    "label": "纯科普",
                    "description": "无固定人物的跨学科严肃知识可视化",
                    "default_style": PURE_SCIENCE_VISUAL_STYLE,
                    "default_character": "",
                    "default_system": PURE_SCIENCE_VISUAL_PROMPT_SYSTEM,
                    "default_agent0_system": PURE_SCIENCE_AGENT0_SYSTEM_PROMPT,
                    "default_agent1_system": PURE_SCIENCE_TIMELINE_AGENT_SYSTEM_PROMPT,
                },
                CONTENT_MODE_GENERAL: {
                    "label": "通用自定义",
                    "description": "自行决定画风与人物形象的通用视频模式",
                    "default_style": GENERAL_VISUAL_STYLE,
                    "default_character": "",
                    "default_system": GENERAL_VISUAL_PROMPT_SYSTEM,
                    "default_agent0_system": AGENT0_SYSTEM_PROMPT,
                    "default_agent1_system": TIMELINE_AGENT_SYSTEM_PROMPT,
                },
            },
        },
    }


def _unique_api_keys(values: list[str]) -> list[str]:
    result: list[str] = []
    for raw_value in values:
        for value in re.split(r"[,;\s]+", str(raw_value or "")):
            key = value.strip()
            if key and key not in result:
                result.append(key)
    return result


def _runninghub_api_keys(values: dict[str, str]) -> list[str]:
    candidates = [values.get("RUNNINGHUB_API_KEY", ""), values.get("RUNNINGHUB_API_KEYS", "")]
    candidates.extend(
        value
        for name, value in sorted(values.items())
        if re.fullmatch(r"RUNNINGHUB_API_KEY_?\d+", name)
    )
    return _unique_api_keys(candidates)


def _masked_api_key(value: str) -> str:
    """Return a stable, non-reversible display hint without exposing the key."""
    key = str(value or "").strip()
    if not key:
        return ""
    if len(key) <= 6:
        return f"{key[:1]}••••{key[-1:]}"
    if len(key) <= 12:
        return f"{key[:3]}••••{key[-3:]}"
    return f"{key[:6]}••••{key[-4:]}"


def _masked_api_keys(values: list[str]) -> list[str]:
    return [hint for hint in (_masked_api_key(value) for value in values) if hint]


def _api_key_status() -> dict[str, Any]:
    values = _project_config_values()
    image_keys = _runninghub_api_keys(values)
    provider = str(values.get("LANGUAGE_PROVIDER") or "").strip().lower()
    if provider not in LANGUAGE_PROVIDER_OPTIONS:
        legacy = str(values.get("GEMINI_PROVIDER") or "").strip().lower()
        provider = "gemini_official" if not legacy else (
            "gemini" if legacy in {"google", "gemini"} else (
                "runninghub" if legacy in {"openai", "openai_compatible", "runninghub"} else legacy
            )
        )
    if provider not in LANGUAGE_PROVIDER_OPTIONS:
        provider = "gemini_official"
    if provider == "runninghub":
        provider = "gemini"
    selected = LANGUAGE_PROVIDER_OPTIONS[provider]
    legacy_relay_selected = selected.get("source") == "relay"
    displayed_provider = "custom" if legacy_relay_selected else provider
    displayed_selected = (
        LANGUAGE_PROVIDER_OPTIONS["custom"] if legacy_relay_selected else selected
    )
    selected_key = str(values.get(selected["key_env"], "")).strip()
    selected_model = str(values.get(selected["model_env"]) or selected["default_model"])
    selected_base_url = str(values.get(selected["base_env"]) or selected["default_base"]).rstrip("/")
    selected_configured = language_provider_configured(provider, values)
    provider_statuses = []
    for name, config in LANGUAGE_PROVIDER_OPTIONS.items():
        if config.get("hidden") or config.get("source") == "relay":
            continue
        if name == "custom" and legacy_relay_selected:
            provider_key = selected_key
            provider_configured = selected_configured
            provider_model = selected_model
            provider_base_url = selected_base_url
        else:
            provider_key = str(values.get(config["key_env"], "")).strip()
            provider_configured = language_provider_configured(name, values) and not bool(config.get("disabled"))
            provider_model = str(values.get(config["model_env"]) or config["default_model"])
            provider_base_url = str(values.get(config["base_env"]) or config["default_base"]).rstrip("/")
        provider_statuses.append({
            "value": name,
            "label": config["label"],
            "family": config.get("family", name),
            "family_label": config.get("family_label", config["label"]),
            "source": config.get("source", "relay"),
            "configured": provider_configured,
            "count": 1 if provider_key and provider_configured else 0,
            "key_hints": _masked_api_keys([provider_key]),
            "selected_model": "" if name == "custom" and provider_configured else provider_model,
            "models": language_provider_models(name),
            "allow_custom_model": bool(config.get("allow_custom_model")),
            "disabled": bool(config.get("disabled")),
            "disabled_reason": str(config.get("disabled_reason") or ""),
            "base_url": (
                "" if provider_configured else provider_base_url
                if config.get("source") == "custom" else ""
            ),
        })
    qwen_tts_key = str(values.get("DASHSCOPE_API_KEY", "")).strip()
    image_concurrency_mode = str(values.get("RUNNINGHUB_CONCURRENCY_MODE") or "auto").strip().lower()
    if image_concurrency_mode not in {"auto", "manual"}:
        image_concurrency_mode = "auto"
    try:
        image_per_key_concurrency = max(1, min(16, int(values.get("RUNNINGHUB_PER_KEY_CONCURRENCY") or 1)))
    except (TypeError, ValueError):
        image_per_key_concurrency = 1
    try:
        image_total_concurrency = max(1, min(64, int(values.get("RUNNINGHUB_ACTIVE_TASK_CONCURRENCY") or 3)))
    except (TypeError, ValueError):
        image_total_concurrency = 3
    image_capacity = max(1, len(image_keys) * image_per_key_concurrency) if image_keys else 0
    image_effective_concurrency = (
        image_capacity
        if image_concurrency_mode == "auto"
        else min(image_capacity, image_total_concurrency)
    )
    explicit_image_base_url = str(
        values.get("IMAGE_API_BASE_URL") or values.get("RUNNINGHUB_BASE_URL") or ""
    ).strip().rstrip("/")
    # Old packages historically implied this endpoint when only a key existed.
    # Keep those users working, but do not advertise a third-party URL in a
    # fresh configuration that has no image account yet.
    image_base_url = explicit_image_base_url or (
        "https://www.runninghub.ai" if image_keys else ""
    )
    image_model = str(
        values.get("IMAGE_MODEL_ID")
        or values.get("RUNNINGHUB_IMAGE_MODEL")
        or "rhart-image-g-2"
    ).strip()
    image_resolution = str(
        values.get("IMAGE_RESOLUTION")
        or values.get("RUNNINGHUB_RESOLUTION")
        or "1k"
    ).strip()
    return {
        "language": {
            "configured": selected_configured,
            "count": 1 if selected_key else 0,
            "key_hints": _masked_api_keys([selected_key]),
            "provider": displayed_provider,
            "provider_label": displayed_selected["label"],
            "source": displayed_selected.get("source", "custom"),
            "family": displayed_selected.get("family", displayed_provider),
            "model": (
                "" if selected_configured and (legacy_relay_selected or provider == "custom")
                else selected_model
            ),
            "base_url": (
                "" if selected_configured else selected_base_url
            ) if legacy_relay_selected or provider == "custom" else "",
            "custom_thinking_mode": str(values.get("CUSTOM_LLM_THINKING_MODE") or "follow"),
            "custom_reasoning_compat": values.get("CUSTOM_LLM_REASONING_COMPAT", "1") == "1",
            "custom_reply_timeout": int(values.get("CUSTOM_LLM_REPLY_TIMEOUT") or "120"),
            "providers": provider_statuses,
        },
        "image": {
            "configured": bool(image_keys),
            "count": len(image_keys),
            "key_hints": _masked_api_keys(image_keys),
            "base_url": "" if image_keys else image_base_url,
            "model": "" if image_keys else image_model,
            "resolution": image_resolution,
            "concurrency": {
                "mode": image_concurrency_mode,
                "per_key": image_per_key_concurrency,
                "total_limit": image_total_concurrency,
                "effective": image_effective_concurrency,
                "server_managed": False,
            },
        },
        "qwen_tts": {
            "configured": bool(qwen_tts_key),
            "count": 1 if qwen_tts_key else 0,
            "key_hints": _masked_api_keys([qwen_tts_key]),
        },
    }


def _required_job_config_error(data: dict[str, Any]) -> str | None:
    main_workflow = not bool(data.get("module1_only")) and not bool(data.get("subtitle_only"))
    # A v2 guided job is created before its visual settings are shown.  Image
    # and language credentials are therefore validated at ``start_visual``
    # instead of blocking the audio stage up front.
    if bool(data.get("step_mode")):
        return None
    if not main_workflow:
        return None
    from .language_routing import uses_cloud_language
    if data.get("use_cloud_image_pool") and uses_cloud_language(data):
        return None
    status = _api_key_status()
    if not uses_cloud_language(data) and not status["language"]["configured"]:
        return "本项目当前使用个人语言模型 API，但尚未配置密钥。请在“本项目生成渠道”切换为云端语言模型号池，或在“接口与服务”配置个人 API；全局号池开关不会自动修改已有项目。"
    visual_backend = str(data.get("visual_backend") or "poster").lower()
    has_selected_profile = bool(data.get("image_profile_snapshot"))
    if not data.get("use_cloud_image_pool") and visual_backend in {"poster", "online-poster", "runninghub"} and not (status["image"]["configured"] or has_selected_profile):
        return "本项目当前使用个人图像 API，但尚未配置可用接口。请在“本项目生成渠道”切换为云端图像号池，或在“接口与服务”配置个人图像 API。"
    return None


def _cluster_health_error(payload: dict[str, Any]) -> str | None:
    if tts_queue_accepting(payload):
        return None
    # The deployed health response has a top-level ``ok`` plus a nested Ray
    # and dispatcher status.  Older deployments only returned ``ok``; keep
    # those compatible, but never treat a partially unhealthy nested response
    # as ready.
    ray = payload.get("ray") if isinstance(payload.get("ray"), dict) else {}
    dispatcher = ray.get("dispatcher") if isinstance(ray.get("dispatcher"), dict) else {}
    unhealthy_details: list[str] = []
    if payload.get("ok") is not True:
        unhealthy_details.append(str(payload.get("ray_error") or "Ray 服务未就绪").strip())
    if ray and ray.get("ok") is False:
        unhealthy_details.append(
            str(ray.get("error") or ray.get("message") or "Ray 服务未就绪").strip()
        )
    if dispatcher:
        for key, label in (
            ("ready", "Dispatcher 未就绪"),
            ("consumer_alive", "队列消费者未运行"),
            ("redis_ready", "Redis 未就绪"),
        ):
            if dispatcher.get(key) is False:
                unhealthy_details.append(label)
    if not unhealthy_details:
        return None
    detail = next((item for item in unhealthy_details if item), "Ray 服务未就绪")
    return f"集群 GPU 服务当前不可用：{detail}。请稍后重试，任务尚未提交且不会预扣积分"


def _probe_language_api(values: dict[str, str]) -> tuple[str, str]:
    provider = str(values.get("LANGUAGE_PROVIDER") or "").strip().lower()
    if provider not in LANGUAGE_PROVIDER_OPTIONS:
        legacy = str(values.get("GEMINI_PROVIDER") or "").strip().lower()
        provider = "gemini_official" if not legacy else (
            "gemini" if legacy in {"google", "gemini"} else (
                "runninghub" if legacy in {"openai", "openai_compatible", "runninghub"} else legacy
            )
        )
    if provider not in LANGUAGE_PROVIDER_OPTIONS:
        provider = "gemini_official"
    if provider == "runninghub":
        provider = "gemini"
    config = LANGUAGE_PROVIDER_OPTIONS[provider]
    api_key = str(values.get(config["key_env"]) or "").strip()
    if not api_key and not config.get("optional_key"):
        return "error", f"未配置 {config['label']} API Key"
    if config.get("optional_key") and not language_provider_configured(provider, values):
        return "error", f"请在 .env 中填写 {config['base_env']} 和 {config['model_env']}"
    try:
        if config["protocol"] == "openai":
            base_url = language_base_url(provider)
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            response = requests.get(
                f"{base_url}/models",
                headers=headers,
                timeout=(3, 6),
            )
        elif config["protocol"] == "anthropic":
            base_url = language_base_url(provider)
            response = requests.get(
                f"{base_url}/models",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                timeout=(3, 6),
            )
        else:
            base_url = language_base_url(provider)
            response = requests.get(
                f"{base_url}/models",
                headers={"x-goog-api-key": api_key},
                timeout=(3, 6),
            )
    except requests.RequestException as exc:
        return "warning", f"Key 已配置，但联网验证失败：{type(exc).__name__}；仍可尝试启动"
    if response.status_code == 200:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        models = payload.get("data") if isinstance(payload, dict) else None
        available_models = {
            str(item.get("id") or "").strip()
            for item in models or []
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        }
        selected_model = str(values.get(config["model_env"]) or config["default_model"]).strip()
        if available_models and selected_model not in available_models:
            return "error", f"语言节点不支持当前模型 {selected_model}，请更新模型配置"
        return "passed", f"语言模型接口可访问，{selected_model} 验证通过"
    if response.status_code in {401, 403}:
        return "error", f"语言模型拒绝了当前 Key（HTTP {response.status_code}）"
    if response.status_code == 429:
        return "warning", "语言模型当前限流或额度紧张（HTTP 429）"
    return "warning", f"语言模型探测返回 HTTP {response.status_code}；未阻止启动"


def _probe_one_image_key(api_key: str) -> tuple[str, str]:
    base_url = (
        os.getenv("IMAGE_API_BASE_URL", "").strip()
        or os.getenv("RUNNINGHUB_BASE_URL", "").strip()
        or "https://www.runninghub.ai"
    ).rstrip("/")
    model = (
        os.getenv("IMAGE_MODEL_ID", "").strip()
        or os.getenv("RUNNINGHUB_IMAGE_MODEL", "").strip()
        or "rhart-image-g-2"
    ).strip("/")
    try:
        response = requests.post(
            f"{base_url}/openapi/v2/{model}/text-to-image",
            headers={"Authorization": f"Bearer {api_key}"},
            # Missing prompt intentionally validates the key, account region,
            # and model entitlement without creating a billable task.
            json={"model": model, "aspectRatio": "1:1", "resolution": "1k"},
            timeout=(3, 6),
        )
    except requests.RequestException as exc:
        return "network", type(exc).__name__
    if response.status_code in {401, 403}:
        return "invalid", f"HTTP {response.status_code}"
    try:
        body = response.json()
    except ValueError:
        body = {}
    code = str(body.get("errorCode") or body.get("code") or "")
    message = str(body.get("errorMessage") or body.get("message") or "")
    if response.status_code == 200 and code == "1007":
        return "valid", "global"
    if response.status_code == 429 or code in {"416", "421", "812"}:
        return "limited", message or code or f"HTTP {response.status_code}"
    return "invalid", f"HTTP {response.status_code} / code {code or 'unknown'}"


def _probe_image_api_pool(api_keys: list[str]) -> tuple[str, str]:
    if not api_keys:
        return "error", "未配置图像模型 API Key"
    results: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=min(5, len(api_keys))) as executor:
        futures = [executor.submit(_probe_one_image_key, key) for key in api_keys]
        for future in as_completed(futures):
            results.append(future.result())
    valid = [detail for status, detail in results if status == "valid"]
    invalid = [detail for status, detail in results if status == "invalid"]
    limited = [detail for status, detail in results if status == "limited"]
    network = [detail for status, detail in results if status == "network"]
    if valid:
        suffix = f"；另有 {len(invalid)} 个无效账号" if invalid else ""
        return ("warning" if invalid or limited else "passed", f"{len(valid)}/{len(api_keys)} 个图像账号验证可用{suffix}")
    if network and not invalid and not limited:
        return "warning", f"已配置 {len(api_keys)} 个图像账号，但网络探测失败；仍可尝试启动"
    if limited and not invalid:
        return "warning", f"{len(limited)} 个图像账号当前限流，建议稍后启动"
    return "error", f"没有验证到可用的图像账号（{len(invalid)} 个被拒绝）"


@app.post("/api/jobs/preflight")
def preflight_job(payload: GenerateRequest, request: Request) -> dict[str, Any]:
    user = require_user(request)
    data = payload.model_dump()
    if data.get('dynamic_video'):
        data['step_mode'] = True
    if not data.get("use_cloud_image_pool") and str(data.get("image_profile_id") or "").strip():
        from .image_profiles import profile_snapshot
        try:
            data["image_profile_snapshot"] = profile_snapshot(
                str(data["image_profile_id"]), str(data.get("image_resolution") or "")
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    items: list[dict[str, str]] = []

    def add(check_id: str, label: str, status: str, message: str) -> None:
        items.append({"id": check_id, "label": label, "status": status, "message": message})

    script = str(data.get("script") or "").strip()
    main_workflow = not bool(data.get("module1_only")) and not bool(data.get("subtitle_only"))
    if str(data.get("project_name") or "").strip():
        add("project", "任务参数", "passed", f"项目名称与参数格式正常，文案 {len(script):,} 字")
    else:
        add("project", "任务参数", "error", "请填写项目名称")
    if len(script) > MAX_SCRIPT_CHARACTERS:
        add("script_limit", "文案长度", "error", f"文案超过单次上限 {MAX_SCRIPT_CHARACTERS:,} 字")
    elif not data.get("skip_tts") and len(script) < (1 if data.get("module1_only") else 5):
        minimum = 1 if data.get("module1_only") else 5
        add("script_limit", "文案长度", "error", f"需要配音时，请至少输入 {minimum} 个字")
    else:
        add("script_limit", "文案长度", "passed", "文案长度处于安全范围")

    source_audio_id = str(data.get("source_audio_id") or "").strip()
    if data.get("skip_tts"):
        try:
            source = user_upload_path(int(user["id"]), source_audio_id)
            add("source_audio", "已有配音", "passed", f"已找到上传媒体：{source.name}")
        except (FileNotFoundError, ValueError) as exc:
            add("source_audio", "已有配音", "error", str(exc))
    elif str(data.get("tts_engine") or "indextts25") == "cluster":
        client = cloud_client_for(int(user["id"]))
        cloud_state = client.session_snapshot()
        if not cloud_state.get("configured"):
            add("tts", "集群 GPU", "error", "尚未配置 CLOUD_API_BASE_URL")
        elif not cloud_state.get("authenticated"):
            add("tts", "集群 GPU", "error", "请先登录集群云端账户")
        else:
            try:
                health_error = _cluster_health_error(client.cluster_health())
                if health_error:
                    add("tts", "集群 GPU", "error", health_error)
                else:
                    account = client.account_summary()
                    quote = client.quote(build_quote_payload(data))
                    credits = account.get("credits") if isinstance(account.get("credits"), dict) else {}
                    quota = account.get("quota") if isinstance(account.get("quota"), dict) else {}
                    available = float(credits.get("available") or 0)
                    estimated = float(quote.get("estimated_credits") or 0)
                    running = int(quota.get("running_jobs") or 0)
                    maximum = int(quota.get("max_concurrent_jobs") or 0)
                    if estimated > available:
                        add("tts", "集群 GPU", "error", f"预计消耗 {estimated:g} 积分，可用积分仅 {available:g}")
                    elif maximum > 0 and running >= maximum:
                        # Account concurrency is an execution-slot limit, not
                        # a submission limit.  The cloud API owns queueing and
                        # will start this job when a slot is available.
                        add(
                            "tts",
                            "集群 GPU",
                            "passed",
                            f"云端已登录；当前执行槽 {running}/{maximum}，任务将进入云端队列等待",
                        )
                    else:
                        add(
                            "tts",
                            "集群 GPU",
                            "passed",
                            f"云端已登录；预计 {estimated:g} 积分，可用 {available:g}，并发 {running}/{maximum or '-'}",
                        )
            except (CloudApiError, ValueError) as exc:
                add("tts", "集群 GPU", "error", str(exc))
    elif str(data.get("tts_engine") or "indextts25") == "drama3":
        try:
            if not drama3_ready():
                raise ValueError('请先完成 Drama 3 本地独立部署')
            if not str(data.get('drama3_reference_text') or '').strip():
                raise ValueError('请填写参考音频对应的准确文字稿')
            voice = resolve_voice_reference(load_indextts25_config(), data.get('tts_voice_id'), user_id=int(user['id']))
            duration = validate_drama3_reference_audio(voice)
            add('tts', 'Drama 3 本地试验', 'passed', f'所选参考音频 {voice.name}：{duration:.3f} 秒，时长检查通过；Built with Fish Audio')
        except (ValueError, FileNotFoundError) as exc:
            add('tts', 'Drama 3 本地试验', 'error', str(exc))
    elif str(data.get("tts_engine") or "indextts25") == "qwen":
        if _api_key_status()["qwen_tts"]["configured"]:
            add("tts", "Qwen-TTS", "passed", "DashScope API Key 已配置；实际额度将在合成时由服务端确认")
        else:
            add("tts", "Qwen-TTS", "error", "尚未配置 DashScope API Key")
    else:
        config = load_indextts25_config()
        engine_label = "IndexTTS-2.5"
        if not config.ready:
            missing = "、".join(config.missing_resources()) or "运行资源不完整"
            add("tts", engine_label, "error", f"本地 TTS 未就绪：{missing}")
        else:
            try:
                voice = resolve_voice_reference(config, data.get("tts_voice_id"), user_id=int(user["id"]))
                add("tts", engine_label, "passed", f"本地模型和参考音色已就绪：{voice.name}")
            except (FileNotFoundError, ValueError) as exc:
                add("tts", engine_label, "error", str(exc))
        try:
            gpu = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.free,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=4,
            )
            if gpu.returncode == 0 and gpu.stdout.strip():
                first = [part.strip() for part in gpu.stdout.splitlines()[0].split(",")]
                free_mb = int(float(first[1]))
                status = "warning" if int(data.get("tts_parallelism") or 1) > 1 and free_mb < 9000 else "passed"
                add("gpu", "GPU 显存", status, f"{first[0]}，当前可用 {free_mb / 1024:.1f} GB；并行数 {data.get('tts_parallelism', 1)}")
            else:
                add("gpu", "GPU 显存", "warning", f"无法读取 NVIDIA 显存；{engine_label} 仍可尝试启动")
        except (OSError, subprocess.SubprocessError, ValueError):
            add("gpu", "GPU 显存", "warning", "未找到 nvidia-smi，无法提前评估显存")

    if main_workflow:
        values = _project_config_values()
        language_required = True
        image_required = str(data.get("visual_backend") or "poster").lower() in {"poster", "online-poster", "runninghub"}
        use_cloud_pool = bool(data.get("use_cloud_image_pool"))
        from .language_routing import uses_cloud_language
        cloud_language = uses_cloud_language(data)
        with ThreadPoolExecutor(max_workers=2) as executor:
            language_future = (
                None if cloud_language
                else executor.submit(_probe_language_api, values) if language_required else None
            )
            image_keys = _runninghub_api_keys(values)
            image_future = (
                None
                if image_required and use_cloud_pool
                else executor.submit(_probe_image_api_pool, image_keys) if image_required else None
            )
            if language_future:
                status, message = language_future.result()
                add("language_api", "语言模型 API", status, message)
            if image_future:
                status, message = image_future.result()
                add("image_api", "图像模型 API", status, message)
            if cloud_language or (image_required and use_cloud_pool):
                client = cloud_client_for(int(user["id"]))
                state = client.session_snapshot()
                if not state.get("configured"):
                    if cloud_language: add("language_api", "云端文本号池", "error", "尚未配置 CLOUD_API_BASE_URL")
                    if use_cloud_pool: add("image_api", "云端号池", "error", "尚未配置 CLOUD_API_BASE_URL")
                elif not state.get("authenticated"):
                    if cloud_language: add("language_api", "云端文本号池", "error", "请先登录右上角云端账户")
                    if use_cloud_pool: add("image_api", "云端号池", "error", "请先登录右上角云端账户")
                else:
                    try:
                        account = client.account_summary()
                        if cloud_language: client.model_pool_status()
                        if use_cloud_pool: client.image_pool_status(data.get("method", "running"))
                        credits = account.get("credits") if isinstance(account.get("credits"), dict) else {}
                        available = float(credits.get("available") or 0)
                        pool_status = "passed" if available > 0 else "error"
                        pool_message = f"云端账户已登录，可用积分 {available:g}" if available > 0 else "云端账户积分不足"
                        if cloud_language: add("language_api", "云端文本号池", pool_status, pool_message)
                        if use_cloud_pool: add(
                            "image_api",
                            "云端号池",
                            pool_status,
                            pool_message,
                        )
                    except (CloudApiError, ValueError) as exc:
                        message = (
                            "当前 cloud-api 尚未完整部署文本与图像号池接口，请先更新服务器后端"
                            if isinstance(exc, CloudApiError) and exc.status_code == 404
                            else str(exc)
                        )
                        if cloud_language: add("language_api", "云端文本号池", "error", message)
                        if use_cloud_pool: add("image_api", "云端号池", "error", message)

        if data.get('dynamic_video') and data.get('presenter_mode'):
            valid_presenter = (data.get('presenter_reference_id') == '__shot__' or
                               data.get('presenter_reference_id') in (data.get('reference_image_ids') or []))
            add('presenter', '讲解员参考图', 'passed' if valid_presenter else 'error',
                '已指定讲解员，按镜头规划开口表演' if valid_presenter else '请选择已上传的讲解员参考图')
        if data.get('dynamic_video') and data.get('video_generation_backend') == 'comfyui':
            from .comfyui_bridge import video_profile
            try:
                profile = video_profile(int(user['id']), str(data.get('comfyui_profile_id') or ''))
                if profile.get("runtime") == "tela":
                    from .local_tela import require_ready
                    require_ready()
                h3_note = ' · H3 提示词转换 Agent 已启用' if data.get('comfyui_h3_prompt_agent') else ''
                effective_reference_audio = bool(data.get('presenter_mode') or (data.get('comfyui_reference_audio') and
                                                 (profile.get('runtime') == 'tela' or not data.get('comfyui_h3_prompt_agent'))))
                audio_note = ' · 注入本镜 TTS 参考音频' if effective_reference_audio else ''
                if effective_reference_audio:
                    binding = (profile.get('mappings') or {}).get('audio') or {}
                    if not binding.get('node_id') or not binding.get('input_name'):
                        raise ValueError('所选 ComfyUI 工作流没有配置参考音频节点')
                add('video_backend', '动态镜头生成', 'passed', f"本地 · {profile.get('name') or profile['id']}{h3_note}{audio_note}")
            except ValueError as exc:
                add('video_backend', '动态镜头生成', 'error', str(exc))
        elif data.get('dynamic_video') and data.get('video_generation_backend') == 'cloud_h3':
            try:
                from .cloud_video import workflow
                capabilities = cloud_client_for(int(user['id'])).video_capabilities()
                selected = workflow(capabilities)
                if (data.get('presenter_mode') or data.get('comfyui_reference_audio')) and selected.get('audio_supported') is not True:
                    raise ValueError('当前集群 H3 暂未开启参考音频，请联系管理员')
                add('video_backend', '动态镜头生成', 'passed', '集群 H3：费率从云端读取，生成前确认；按请求时长收费')
            except (CloudApiError, ValueError) as exc:
                add('video_backend', '动态镜头生成', 'error', str(exc))
        elif data.get('dynamic_video'):
            add('video_backend', '动态镜头生成', 'passed', '使用已配置的视频 API；核心分镜确认前不会提交视频任务')

        for index, image_id in enumerate(data.get("reference_image_ids") or [], 1):
            try:
                reference = user_reference_image_path(int(user["id"]), str(image_id))
                add(f"reference_{index}", f"参考图 {index}", "passed", reference.name)
            except (FileNotFoundError, ValueError) as exc:
                add(f"reference_{index}", f"参考图 {index}", "error", str(exc))
        if data.get("bgm_enabled"):
            if not data.get("bgm_tracks"):
                add("bgm", "背景音乐", "error", "已开启 BGM，但还没有上传音乐")
            else:
                bgm_errors: list[str] = []
                for track in data.get("bgm_tracks") or []:
                    try:
                        bgm = user_upload_path(int(user["id"]), str(track.get("asset_id") or ""))
                        if bgm.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
                            raise ValueError(f"{bgm.name} 不是支持的音频格式")
                    except (FileNotFoundError, ValueError) as exc:
                        bgm_errors.append(str(exc))
                add("bgm", "背景音乐", "error" if bgm_errors else "passed", bgm_errors[0] if bgm_errors else f"{len(data['bgm_tracks'])} 首 BGM 可用，将按列表循环")

        ffmpeg_ready, ffmpeg_message = _ffmpeg_preflight()
        add(
            "ffmpeg",
            "视频渲染环境",
            "passed" if ffmpeg_ready else "error",
            ffmpeg_message,
        )
        node = PROJECT_ROOT / "runtime" / "node" / "node.exe"
        hyperframes = PROJECT_ROOT / "node_modules" / "hyperframes" / "dist" / "cli.js"
        browser_root = PROJECT_ROOT / "runtime" / "hyperframes" / ".cache" / "hyperframes" / "chrome"
        browser = next(browser_root.rglob("chrome-headless-shell.exe"), None) if browser_root.is_dir() else None
        if node.is_file() and hyperframes.is_file() and browser is not None:
            add("render_fallback", "兼容渲染后备", "passed", "Node、Hyperframes 与便携浏览器完整")
        else:
            add("render_fallback", "兼容渲染后备", "warning", "FFmpeg 直出可用，但 Hyperframes 后备环境不完整")

        free_bytes = shutil.disk_usage(PROJECT_ROOT).free
        estimated_minutes = max(1.0, len(script) / 240.0) if script else 10.0
        variant_factor = 1.35 if data.get("video_render_variant") == "both" else 1.0
        required_gb = max(3.0, min(20.0, estimated_minutes * 0.24 * variant_factor + 2.0))
        free_gb = free_bytes / (1024 ** 3)
        disk_status = "passed" if free_gb >= required_gb else "error"
        add("disk", "磁盘空间", disk_status, f"当前可用 {free_gb:.1f} GB；本任务建议至少保留 {required_gb:.1f} GB")

    error_count = sum(item["status"] == "error" for item in items)
    warning_count = sum(item["status"] == "warning" for item in items)
    return {
        "ok": error_count == 0,
        "items": items,
        "error_count": error_count,
        "warning_count": warning_count,
        "message": "体检通过，可以启动" if error_count == 0 else f"发现 {error_count} 项必须处理的问题",
    }


@app.get("/api/api-keys")
def get_api_key_settings(request: Request) -> dict[str, Any]:
    require_user(request)
    return {"keys": _api_key_status()}


from .language_presets import LanguagePreset, presets, save_preset, activate_preset, delete_preset, LOCK as LANGUAGE_PRESET_LOCK


@app.get('/api/language-presets')
def get_language_presets(request: Request):
    require_user(request)
    status = language_provider_status()
    return {'presets': presets(), 'current': status}


@app.put('/api/language-presets')
def put_language_preset(payload: LanguagePreset, request: Request):
    require_user(request)
    try:
        with LANGUAGE_PRESET_LOCK:
            return {'preset': save_preset(payload)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post('/api/language-presets/{identity}/activate')
def select_language_preset(identity: str, request: Request):
    require_user(request)
    from . import video_studio
    with video_studio.LOCK, LANGUAGE_PRESET_LOCK:
        if video_studio.ACTIVE or any(job['status'] == 'running' for job in store.active_job_summary()):
            raise HTTPException(409, '有任务正在运行，请结束后切换全局语言模型')
        try:
            activate_preset(identity)
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc
    return get_language_presets(request)


@app.delete('/api/language-presets/{identity}')
def remove_language_preset(identity: str, request: Request):
    require_user(request)
    with LANGUAGE_PRESET_LOCK:
        delete_preset(identity)
    return get_language_presets(request)


@app.put("/api/api-keys")
def save_api_key_settings(payload: ApiKeySettingsRequest, request: Request) -> dict[str, Any]:
    require_user(request)
    language_provider = payload.language_provider
    language_model = str(payload.language_model or "").strip()
    language_api_base_url = str(payload.language_api_base_url or "").strip().rstrip("/")
    custom_llm_thinking_mode = payload.custom_llm_thinking_mode
    image_api_base_url = str(payload.image_api_base_url or "").strip().rstrip("/")
    image_model = str(payload.image_model or "").strip()
    image_resolution = str(payload.image_resolution or "").strip()
    language = str(payload.language_api_key or "").strip()
    image = str(payload.image_api_key or "").strip()
    image_additions = _unique_api_keys(payload.image_api_keys)
    qwen_tts = str(payload.qwen_tts_api_key or "").strip()
    all_supplied = [language, image, qwen_tts, *image_additions]
    concurrency_supplied = any(value is not None for value in (
        payload.image_concurrency_mode,
        payload.image_per_key_concurrency,
        payload.image_total_concurrency,
    ))
    if (
        not any(all_supplied)
        and not language_provider
        and not language_model
        and custom_llm_thinking_mode is None
        and payload.custom_llm_reasoning_compat is None
        and payload.custom_llm_reply_timeout is None
        and not image_api_base_url
        and not image_model
        and not image_resolution
        and not concurrency_supplied
    ):
        raise HTTPException(status_code=400, detail="请至少填写一个 API Key")
    if any("\n" in value or "\r" in value for value in all_supplied):
        raise HTTPException(status_code=400, detail="API Key 不能包含换行")
    if any(
        char in value
        for value in (language_model, language_api_base_url, image_model, image_api_base_url, image_resolution)
        for char in ("\n", "\r")
    ):
        raise HTTPException(status_code=400, detail="模型名称和 API Base URL 不能包含换行")
    if language_api_base_url:
        if language_provider != "custom":
            raise HTTPException(status_code=400, detail="只有自定义兼容接口可以修改 API Base URL")
        parsed_base_url = urlparse(language_api_base_url)
        if (
            parsed_base_url.scheme not in {"http", "https"}
            or not parsed_base_url.hostname
            or parsed_base_url.username
            or parsed_base_url.password
            or parsed_base_url.query
            or parsed_base_url.fragment
        ):
            raise HTTPException(
                status_code=400,
                detail="API Base URL 必须是有效的 http(s) 地址，且不能包含账号、查询参数或锚点",
            )
    if custom_llm_thinking_mode is not None and language_provider != "custom":
        raise HTTPException(status_code=400, detail="只有自定义兼容接口可以设置思考模式")
    if image_api_base_url:
        parsed_image_base_url = urlparse(image_api_base_url)
        if (
            parsed_image_base_url.scheme not in {"http", "https"}
            or not parsed_image_base_url.hostname
            or parsed_image_base_url.username
            or parsed_image_base_url.password
            or parsed_image_base_url.query
            or parsed_image_base_url.fragment
        ):
            raise HTTPException(
                status_code=400,
                detail="图像 API Base URL 必须是有效的 http(s) 地址，且不能包含账号、查询参数或锚点",
            )
    if image_model and (
        not re.fullmatch(r"[A-Za-z0-9._:/-]+", image_model)
        or ".." in image_model
    ):
        raise HTTPException(status_code=400, detail="图像模型 ID 包含不支持的字符")
    if image_resolution and not re.fullmatch(r"[A-Za-z0-9._:-]+", image_resolution):
        raise HTTPException(status_code=400, detail="图像分辨率包含不支持的字符")

    existing = _parse_env_lines(PROJECT_ROOT / ".env")
    existing_image = _runninghub_api_keys(existing)
    supplied_image = _unique_api_keys([image, *image_additions])
    existing_image_base_url = str(
        existing.get("IMAGE_API_BASE_URL") or existing.get("RUNNINGHUB_BASE_URL") or ""
    ).strip()
    if language_api_base_url and language_provider:
        config = LANGUAGE_PROVIDER_OPTIONS[language_provider]
        old_base = str(existing.get(config["base_env"]) or config.get("default_base") or "").rstrip("/")
        if old_base != language_api_base_url.rstrip("/") and not language and existing.get(config["key_env"]):
            raise HTTPException(400, "更换语言接口地址时请重新填写 API Key，旧密钥不会发送到新地址")
    image_destination_changed = bool(image_api_base_url and image_api_base_url.rstrip("/") != existing_image_base_url.rstrip("/"))
    if image_destination_changed and existing_image:
        if not supplied_image:
            raise HTTPException(400, "更换图像接口地址时请重新填写 API Key，旧密钥不会发送到新地址")
        existing_image = []
    if supplied_image and not (image_api_base_url or existing_image_base_url or existing_image):
        raise HTTPException(status_code=400, detail="请先填写图像 API Base URL")
    image_pool = _unique_api_keys([*existing_image, *supplied_image])
    image_primary = (
        image
        or (existing.get("RUNNINGHUB_API_KEY", "").strip() if not image_destination_changed else "")
        or (image_pool[0] if image_pool else "")
    )

    # Relay model families share GEMINI_API_KEY. Official providers keep their
    # own credentials so an official key is never accidentally sent to a relay.
    updates: dict[str, str] = {}
    if image_destination_changed:
        for name in existing:
            if re.fullmatch(r"RUNNINGHUB_API_KEY_?\d+", name):
                updates[name] = ""
    if language_provider:
        provider_config = LANGUAGE_PROVIDER_OPTIONS[language_provider]
        if provider_config.get("disabled"):
            raise HTTPException(
                status_code=400,
                detail=str(provider_config.get("disabled_reason") or "当前模型家族暂不可用"),
            )
        if language_model and not language_model_allowed(language_provider, language_model):
            raise HTTPException(status_code=400, detail="所选 Agent 模型不属于当前模型家族")
        updates["LANGUAGE_PROVIDER"] = "gemini" if language_provider == "runninghub" else language_provider
        if language_model:
            updates[provider_config["model_env"]] = language_model
        if language_api_base_url:
            updates[provider_config["base_env"]] = language_api_base_url
        if language:
            updates[provider_config["key_env"]] = language
        if language_provider == "custom":
            if payload.custom_llm_reasoning_compat is not None:
                updates["CUSTOM_LLM_REASONING_COMPAT"] = "1" if payload.custom_llm_reasoning_compat else "0"
            if payload.custom_llm_reply_timeout is not None:
                updates["CUSTOM_LLM_REPLY_TIMEOUT"] = str(payload.custom_llm_reply_timeout)
            if custom_llm_thinking_mode is not None:
                updates["CUSTOM_LLM_THINKING_MODE"] = custom_llm_thinking_mode
            # An old relay installation is displayed as the unified custom
            # interface. On its first save, carry every hidden value across so
            # placeholder-only fields never force the user to re-enter it.
            legacy_name = str(existing.get("LANGUAGE_PROVIDER") or "").strip().lower()
            if not legacy_name:
                legacy_marker = str(existing.get("GEMINI_PROVIDER") or "").strip().lower()
                legacy_name = (
                    "gemini" if legacy_marker in {"google", "gemini", "openai", "openai_compatible", "runninghub"}
                    else legacy_marker
                )
            if legacy_name == "runninghub":
                legacy_name = "gemini"
            legacy_config = LANGUAGE_PROVIDER_OPTIONS.get(legacy_name, {})
            if legacy_config.get("source") == "relay":
                legacy_key = str(existing.get(legacy_config.get("key_env", "")) or "").strip()
                legacy_base = str(
                    existing.get(legacy_config.get("base_env", ""))
                    or legacy_config.get("default_base", "")
                    or ""
                ).strip().rstrip("/")
                legacy_model = str(
                    existing.get(legacy_config.get("model_env", ""))
                    or legacy_config.get("default_model", "")
                    or ""
                ).strip()
                if legacy_key and not str(existing.get("CUSTOM_LLM_API_KEY") or "").strip():
                    if not language:
                        if language_api_base_url and language_api_base_url.rstrip("/") != legacy_base:
                            raise HTTPException(400, "迁移并更换语言接口地址时请重新填写 API Key")
                        updates["CUSTOM_LLM_API_KEY"] = legacy_key
                if legacy_base and not language_api_base_url and not str(existing.get("CUSTOM_LLM_API_BASE") or "").strip():
                    updates["CUSTOM_LLM_API_BASE"] = legacy_base
                if legacy_model and not language_model and not str(existing.get("CUSTOM_LLM_MODEL") or "").strip():
                    updates["CUSTOM_LLM_MODEL"] = legacy_model
    elif language:
        # Preserve the old behavior for callers which do not send a provider.
        updates["GEMINI_API_KEY"] = language
    if supplied_image:
        updates["RUNNINGHUB_API_KEY"] = image_primary
        updates["RUNNINGHUB_API_KEYS"] = ",".join(key for key in image_pool if key != image_primary)
        for name in existing:
            if re.fullmatch(r"RUNNINGHUB_API_KEY_?\d+", name):
                updates[name] = ""
    if image_api_base_url:
        # Keep the generic names for the UI while mirroring the legacy runtime
        # variable so existing image generation code and old installations use
        # the exact same endpoint after an update.
        updates["IMAGE_API_BASE_URL"] = image_api_base_url
        updates["RUNNINGHUB_BASE_URL"] = image_api_base_url
    if image_model:
        updates["IMAGE_MODEL_ID"] = image_model
        updates["RUNNINGHUB_IMAGE_MODEL"] = image_model
        updates["RUNNINGHUB_ENDPOINT"] = f"/{image_model.strip('/')}/text-to-image"
    if image_resolution:
        updates["IMAGE_RESOLUTION"] = image_resolution
        updates["RUNNINGHUB_RESOLUTION"] = image_resolution
    if payload.image_concurrency_mode is not None:
        updates["RUNNINGHUB_CONCURRENCY_MODE"] = payload.image_concurrency_mode
    if payload.image_per_key_concurrency is not None:
        updates["RUNNINGHUB_PER_KEY_CONCURRENCY"] = str(payload.image_per_key_concurrency)
    if payload.image_total_concurrency is not None:
        updates["RUNNINGHUB_ACTIVE_TASK_CONCURRENCY"] = str(payload.image_total_concurrency)
    if qwen_tts:
        updates["DASHSCOPE_API_KEY"] = qwen_tts
    try:
        save_project_env_values(updates)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"保存 API Key 失败: {exc}") from exc
    return {
        "keys": _api_key_status(),
        "message": "模型 API Key 与出图并发设置已保存到本机 .env。",
    }


@app.delete("/api/api-keys/{kind}/{index}")
def delete_api_key(kind: str, index: int, request: Request, provider: str | None = None) -> dict[str, Any]:
    require_user(request)
    if kind not in {"language", "image", "qwen_tts"} or index < 0:
        raise HTTPException(status_code=400, detail="无效的 API Key 类型或序号")
    values = _parse_env_lines(PROJECT_ROOT / ".env")
    if kind == "qwen_tts":
        if index != 0 or not str(values.get("DASHSCOPE_API_KEY") or "").strip():
            raise HTTPException(status_code=404, detail="找不到要删除的 Qwen-TTS API Key")
        save_project_env_values({"DASHSCOPE_API_KEY": ""})
        return {"keys": _api_key_status(), "message": "Qwen-TTS 本机密钥已清除；服务商密钥未撤销。"}
    if kind == "language":
        provider_name = str(provider or values.get("LANGUAGE_PROVIDER") or "gemini_official").strip().lower()
        provider_config = LANGUAGE_PROVIDER_OPTIONS.get(provider_name)
        if not provider_config or index != 0:
            raise HTTPException(status_code=404, detail="找不到要删除的语言模型 API Key")
        key_env = provider_config["key_env"]
        if not str(values.get(key_env) or "").strip():
            raise HTTPException(status_code=404, detail="找不到要删除的语言模型 API Key")
        try:
            save_project_env_values({key_env: ""})
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=f"删除 API Key 失败: {exc}") from exc
        return {"keys": _api_key_status(), "message": "语言模型 API Key 已删除。"}
    image_pool = _runninghub_api_keys(values)
    pool = image_pool
    if index >= len(pool):
        raise HTTPException(status_code=404, detail="找不到要删除的 API Key")
    removed = pool.pop(index)
    updates = {
        "RUNNINGHUB_API_KEY": image_pool[0] if image_pool else "",
        "RUNNINGHUB_API_KEYS": ",".join(image_pool[1:]) if image_pool else "",
    }
    for name in values:
        if re.fullmatch(r"RUNNINGHUB_API_KEY_?\d+", name):
            updates[name] = ""
    try:
        save_project_env_values(updates)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"删除 API Key 失败: {exc}") from exc
    return {"keys": _api_key_status(), "message": "API Key 已删除。"}


@app.get("/api/scripts/{name}")
def read_script(name: str) -> dict[str, str]:
    path = (PROJECT_ROOT / name).resolve()
    if PROJECT_ROOT not in path.parents or not path.is_file() or path.suffix.lower() != ".txt":
        raise HTTPException(status_code=404, detail="script not found")
    return {"name": path.name, "content": path.read_text(encoding="utf-8")}


def _parameter_preset_dir(user_id: int) -> Path:
    directory = PARAMETER_PRESETS_DIR / str(int(user_id))
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _parameter_preset_path(user_id: int, name: str) -> Path:
    safe_name = normalize_project_name(name)
    return _parameter_preset_dir(user_id) / f"{safe_name}.json"


def _agent_prompt_preset_dir(user_id: int) -> Path:
    directory = AGENT_PROMPT_PRESETS_DIR / str(int(user_id))
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _agent_prompt_preset_path(user_id: int, name: str) -> Path:
    return _agent_prompt_preset_dir(user_id) / f"{normalize_project_name(name)}.json"


def _default_agent_prompt_preset_dir() -> Path:
    directory = AGENT_PROMPT_PRESETS_DIR / "defaults"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


DEFAULT_AGENT_PROMPT_PRESETS: dict[str, dict[str, str]] = {
    CONTENT_MODE_STORY: {
        "name": "都市惊悚",
        "visual_prompt_system": DEFAULT_VISUAL_PROMPT_SYSTEM,
        "agent0_prompt_system": AGENT0_SYSTEM_PROMPT,
        "agent1_prompt_system": TIMELINE_AGENT_SYSTEM_PROMPT,
        "agent2_director_theme": "惊悚漫画",
    },
    CONTENT_MODE_SCIENCE: {
        "name": "口播科普",
        "visual_prompt_system": SCIENCE_VISUAL_PROMPT_SYSTEM,
        "agent0_prompt_system": AGENT0_SYSTEM_PROMPT,
        "agent1_prompt_system": TIMELINE_AGENT_SYSTEM_PROMPT,
        "agent2_director_theme": "科普科技口播视频",
    },
    CONTENT_MODE_PURE_SCIENCE: {
        "name": "纯科普",
        "visual_prompt_system": PURE_SCIENCE_VISUAL_PROMPT_SYSTEM,
        "agent0_prompt_system": PURE_SCIENCE_AGENT0_SYSTEM_PROMPT,
        "agent1_prompt_system": PURE_SCIENCE_TIMELINE_AGENT_SYSTEM_PROMPT,
        "agent2_director_theme": "跨学科严肃科普与知识可视化视频",
    },
    CONTENT_MODE_GENERAL: {
        "name": "通用自定义",
        "visual_prompt_system": GENERAL_VISUAL_PROMPT_SYSTEM,
        "agent0_prompt_system": AGENT0_SYSTEM_PROMPT,
        "agent1_prompt_system": TIMELINE_AGENT_SYSTEM_PROMPT,
        "agent2_director_theme": "通用视频",
    },
}
DEFAULT_AGENT_PROMPT_PRESET_VERSION = 9


def _default_agent_prompt_preset_path(content_mode: str) -> Path:
    return _default_agent_prompt_preset_dir() / f"{content_mode}.json"


def _ensure_default_agent_prompt_presets() -> None:
    for content_mode, defaults in DEFAULT_AGENT_PROMPT_PRESETS.items():
        path = _default_agent_prompt_preset_path(content_mode)
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                if int(existing.get("version", 0)) >= DEFAULT_AGENT_PROMPT_PRESET_VERSION:
                    continue
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        document = {
            "version": DEFAULT_AGENT_PROMPT_PRESET_VERSION,
            "kind": "default",
            "content_mode": content_mode,
            "name": defaults["name"],
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "visual_prompt_system": defaults["visual_prompt_system"],
            "agent0_prompt_system": defaults["agent0_prompt_system"],
            "agent1_prompt_system": defaults["agent1_prompt_system"],
            "agent2_director_theme": defaults["agent2_director_theme"],
        }
        path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")


@app.get("/api/parameter-presets")
def list_parameter_presets(request: Request) -> dict[str, Any]:
    user = require_user(request)
    presets: list[dict[str, Any]] = []
    for path in sorted(_parameter_preset_dir(int(user["id"])).glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        presets.append({
            "name": str(payload.get("name") or path.stem),
            "saved_at": str(payload.get("saved_at") or ""),
        })
    return {"presets": presets}


@app.get("/api/parameter-presets/{name}")
def load_parameter_preset(name: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    path = _parameter_preset_path(int(user["id"]), name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="未找到已保存的参数")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="参数文件无法读取") from exc
    parameters = payload.get("parameters")
    if not isinstance(parameters, dict):
        raise HTTPException(status_code=500, detail="参数文件格式无效")
    # Keep handwritten script text independent from form-schema migrations.
    # Older presets only have parameters.script, while newer ones also store a
    # dedicated manual_script snapshot for reliable restore.
    manual_script = payload.get("manual_script")
    if isinstance(manual_script, str):
        parameters = {**parameters, "script": manual_script}
    return {"name": str(payload.get("name") or path.stem), "parameters": parameters}


@app.delete("/api/parameter-presets/{name}")
def delete_parameter_preset(name: str, request: Request) -> dict[str, Any]:
    """Delete one of the current user's saved UI parameter presets."""
    user = require_user(request)
    normalized_name = normalize_project_name(name)
    path = _parameter_preset_path(int(user["id"]), normalized_name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="未找到已保存的参数")
    try:
        path.unlink()
    except OSError as exc:
        raise HTTPException(status_code=500, detail="参数文件删除失败") from exc
    return {"ok": True, "name": normalized_name, "message": f"已删除参数：{normalized_name}"}


@app.put("/api/parameter-presets")
def save_parameter_preset(payload: ParameterPresetRequest, request: Request) -> dict[str, Any]:
    user = require_user(request)
    allowed_fields = set(GenerateRequest.model_fields) - {"api_key"}
    raw = {key: value for key, value in payload.parameters.items() if key in allowed_fields}
    # Older clients serialize an unset route as null. Keep the schema's
    # project-inheritance semantics instead of forcing personal/cloud.
    if raw.get("language_route") is None:
        raw.pop("language_route", None)
    try:
        parameters = GenerateRequest(**raw).model_dump(exclude={"api_key"})
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"参数格式不正确：{exc}") from exc
    name = normalize_project_name(payload.name)
    parameters["project_name"] = name
    document = {
        "version": 2,
        "name": name,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "manual_script": str(payload.parameters.get("manual_script") or raw.get("script") or ""),
        "parameters": parameters,
    }
    path = _parameter_preset_path(int(user["id"]), name)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "name": name, "message": f"参数已保存：{name}"}


@app.get("/api/agent-prompt-presets")
def list_agent_prompt_presets(request: Request) -> dict[str, Any]:
    user = require_user(request)
    presets: list[dict[str, Any]] = []
    _ensure_default_agent_prompt_presets()
    for content_mode, defaults in DEFAULT_AGENT_PROMPT_PRESETS.items():
        path = _default_agent_prompt_preset_path(content_mode)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(payload.get("visual_prompt_system") or "").strip():
            presets.append({
                "key": f"default:{content_mode}",
                "name": str(payload.get("name") or defaults["name"]),
                "kind": "default",
                "saved_at": str(payload.get("saved_at") or ""),
            })
    for path in sorted(_agent_prompt_preset_dir(int(user["id"])).glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(payload.get("visual_prompt_system") or "").strip():
            presets.append({"key": f"user:{path.stem}", "name": str(payload.get("name") or path.stem), "kind": "user", "saved_at": str(payload.get("saved_at") or "")})
    return {"presets": presets}


@app.get("/api/agent-prompt-presets/{name}")
def load_agent_prompt_preset(name: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    _ensure_default_agent_prompt_presets()
    if name.startswith("default:"):
        content_mode = name.split(":", 1)[1]
        if content_mode not in DEFAULT_AGENT_PROMPT_PRESETS:
            raise HTTPException(status_code=404, detail="未找到默认 Agent 提示词")
        path = _default_agent_prompt_preset_path(content_mode)
    else:
        path = _agent_prompt_preset_path(int(user["id"]), name.removeprefix("user:"))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="未找到已保存的 Agent 提示词")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Agent 提示词文件无法读取") from exc
    prompt = str(payload.get("visual_prompt_system") or "").strip()
    if not prompt:
        raise HTTPException(status_code=500, detail="Agent 提示词文件格式无效")
    return {
        "name": str(payload.get("name") or path.stem),
        "visual_prompt_system": prompt,
        "agent0_prompt_system": str(payload.get("agent0_prompt_system") or "").strip(),
        "agent1_prompt_system": str(payload.get("agent1_prompt_system") or "").strip(),
        "agent2_director_theme": str(payload.get("agent2_director_theme") or "").strip(),
        "content_mode": str(payload.get("content_mode") or "").strip(),
    }


@app.put("/api/agent-prompt-presets")
def save_agent_prompt_preset(payload: AgentPromptPresetRequest, request: Request) -> dict[str, Any]:
    user = require_user(request)
    name = normalize_project_name(payload.name)
    document = {
        "version": 1,
        "name": name,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "visual_prompt_system": payload.visual_prompt_system.strip(),
        "agent0_prompt_system": str(payload.agent0_prompt_system or "").strip(),
        "agent1_prompt_system": str(payload.agent1_prompt_system or "").strip(),
        "agent2_director_theme": str(payload.agent2_director_theme or "").strip(),
        "content_mode": str(payload.content_mode or "").strip(),
    }
    _agent_prompt_preset_path(int(user["id"]), name).write_text(
        json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"ok": True, "key": f"user:{name}", "name": name, "message": f"Agent 提示词已保存：{name}"}


@app.post("/api/jobs")
def create_job(payload: GenerateRequest, request: Request) -> dict[str, Any]:
    user = require_user(request)
    character_setting_was_submitted = "global_character_prompt" in payload.model_fields_set
    data = payload.model_dump()
    if data.get('dynamic_video'):
        data['step_mode'] = True
    if data.get("tts_engine") == "indextts2":
        data["tts_engine"] = "indextts25"
    script_length = len(str(data.get("script") or ""))
    if script_length > MAX_SCRIPT_CHARACTERS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"单次文案最多 {MAX_SCRIPT_CHARACTERS:,} 个字符（当前 {script_length:,}）。"
                "请按完整章节拆分后分批生成，再自行拼接成片。"
            ),
        )
    data["project_name"] = normalize_project_name(data.get("project_name"))
    if not data.get("use_cloud_image_pool") and str(data.get("image_profile_id") or "").strip():
        from .image_profiles import profile_snapshot
        try:
            data["image_profile_snapshot"] = profile_snapshot(
                str(data["image_profile_id"]), str(data.get("image_resolution") or "")
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if data.get("tts_engine") == "cluster" and not str(data.get("cluster_voice_id") or "").strip():
        raise HTTPException(status_code=400, detail="使用集群配音前请选择一个云端音色")
    config_error = _required_job_config_error(data)
    if config_error:
        raise HTTPException(status_code=400, detail=config_error)
    if data.get("use_cloud_image_pool") and not data.get("step_mode") and not data.get("module1_only") and not data.get("subtitle_only"):
        client = cloud_client_for(int(user["id"]))
        cloud_state = client.session_snapshot()
        if not cloud_state.get("configured"):
            raise HTTPException(status_code=503, detail="号池云端地址尚未配置，请设置 CLOUD_API_BASE_URL")
        if not cloud_state.get("authenticated"):
            raise HTTPException(status_code=401, detail="使用号池前请先登录右上角云端账户")
        try:
            account = client.account_summary()
            client.model_pool_status()
            client.image_pool_status(data.get("method", "running"))
            credits = account.get("credits") if isinstance(account.get("credits"), dict) else {}
            if float(credits.get("available") or 0) <= 0:
                raise HTTPException(status_code=402, detail="云端账户积分不足，无法使用文本与图像号池")
        except CloudApiError as exc:
            if exc.status_code == 404:
                raise HTTPException(status_code=503, detail="当前 cloud-api 尚未完整部署文本与图像号池接口，请先更新服务器后端") from exc
            raise _cloud_error(exc) from exc
    if data.get("bgm_enabled"):
        if not data.get("bgm_tracks"):
            data["bgm_enabled"] = False
        else:
            for track in data["bgm_tracks"]:
                try:
                    source = user_upload_path(int(user["id"]), str(track.get("asset_id") or ""))
                except (FileNotFoundError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if source.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
                    raise HTTPException(status_code=400, detail=f"BGM 只支持常规音频文件：{source.name}")
    if data.get("visual_prompt_mode") != "full":
        data["agent0_prompt_system"] = None
        data["agent1_prompt_system"] = None
    if data.get("visual_prompt_mode") == "simple":
        if not str(data.get("global_character_prompt") or "").strip():
            from .reference_materials import reference_character_bible
            material_character_bible = reference_character_bible(data)
            if material_character_bible:
                data["global_character_prompt"] = material_character_bible
            elif not character_setting_was_submitted:
                data["global_character_prompt"] = {
                    CONTENT_MODE_STORY: DEFAULT_GLOBAL_CHARACTER_PROMPT,
                    CONTENT_MODE_SCIENCE: SCIENCE_GLOBAL_CHARACTER_PROMPT,
                }.get(str(data.get("content_mode") or ""))
            else:
                data["global_character_prompt"] = None
        data["visual_prompt_system"] = build_visual_prompt_system(
            str(data.get("visual_style_prompt") or ""),
            str(data.get("content_mode") or CONTENT_MODE_STORY),
            str(data.get("global_character_prompt") or ""),
        )
    script = str(data.get("script") or "").strip()
    # Skipping subtitle correction is only meaningful with an uploaded narration (skip_tts).
    # When OCV generates the narration from the script, always correct against it; a stale
    # flag copied from another project must not silently keep raw ASR text (all TTS engines).
    if not data.get("skip_tts") and data.get("skip_text_correction"):
        data["skip_text_correction"] = False
    if data.get("module1_only"):
        data["skip_tts"] = False
        data["skip_text_correction"] = False
        data["source_audio_id"] = None
    if data.get("subtitle_only"):
        data["module1_only"] = False
        data["skip_tts"] = True
        if not data.get("source_audio_id"):
            raise HTTPException(status_code=400, detail="字幕识别需要先上传音频")
    if data.get("skip_tts"):
        if not data.get("source_audio_id"):
            raise HTTPException(status_code=400, detail="请先上传已有配音")
        if not script:
            data["skip_text_correction"] = True
    elif len(script) < (1 if data.get("module1_only") else 5):
        minimum = 1 if data.get("module1_only") else 5
        raise HTTPException(status_code=400, detail=f"请输入至少 {minimum} 个字的口播文案")
    if not data.get("skip_tts"):
        _validate_tts_engine(data, int(user["id"]))
    job = store.create(data, user_id=int(user["id"]))
    if data.get("step_mode"):
        initialize_step_workflow(job)
    store.run_async(job)
    return job.snapshot()


def _validate_tts_engine(data: dict[str, Any], user_id: int) -> None:
    """Run the same voice, login, queue and quote checks on creation and engine changes."""
    if data.get("tts_engine") == "qwen" and not os.getenv("DASHSCOPE_API_KEY", "").strip():
        raise HTTPException(status_code=400, detail="Qwen-TTS 尚未配置 API Key，请先在语音参数中保存 DASHSCOPE_API_KEY")
    elif data.get("tts_engine") == "qwen" and str(data.get("qwen_tts_instructions") or "").strip() and not voice_supports_instructions(str(data.get("qwen_tts_voice") or "")):
        raise HTTPException(status_code=400, detail=UNSUPPORTED_DIRECTION)
    elif data.get("tts_engine") == "drama3":
        if not str(data.get('drama3_reference_text') or '').strip():
            raise HTTPException(status_code=400, detail='Drama 3 需要参考音频对应的文字稿')
        if not drama3_ready():
            raise HTTPException(status_code=503, detail='Drama 3 本地组件未安装完整')
        try:
            voice = resolve_voice_reference(load_indextts25_config(), data.get('tts_voice_id'), user_id=user_id)
            validate_drama3_reference_audio(voice)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif data.get("tts_engine") == "indextts25":
        config = load_indextts25_config()
        if not config.ready:
            runtime_missing = config.missing_runtime_resources()
            if runtime_missing:
                detail = "本地 TTS 基础环境不完整，请重新下载 OCV 整合包：" + "、".join(runtime_missing)
            else:
                detail = "本地 IndexTTS-2.5 权重尚未安装，请在声音设置中下载安装，或改用集群/API 配音。"
            raise HTTPException(status_code=503, detail=detail)
        try:
            resolve_voice_reference(config, data.get("tts_voice_id"), user_id=user_id)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif data.get("tts_engine") == "cluster":
        if not str(data.get("cluster_voice_id") or "").strip():
            raise HTTPException(status_code=400, detail="使用集群配音前请选择一个云端音色")
        if data.get("skip_text_correction"):
            raise HTTPException(status_code=400, detail="只有使用已有配音时才能跳过字幕校对")
        client = cloud_client_for(user_id)
        cloud_state = client.session_snapshot()
        if not cloud_state.get("configured"):
            raise HTTPException(status_code=503, detail="集群云端地址尚未配置，请设置 CLOUD_API_BASE_URL")
        if not cloud_state.get("authenticated"):
            raise HTTPException(status_code=401, detail="请先登录集群云端账户")
        try:
            health_error = _cluster_health_error(client.cluster_health())
            if health_error:
                raise HTTPException(status_code=503, detail=health_error)
            client.quote(build_quote_payload(data))
        except CloudApiError as exc:
            raise _cloud_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif data.get("skip_text_correction"):
        raise HTTPException(status_code=400, detail="只有使用已有配音时才能跳过字幕校对")


@app.get("/api/jobs")
def list_jobs(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=5, ge=1, le=100),
    search: str = Query(default='', max_length=500),
    kind: str = Query(default='all', pattern='^(all|video|dynamic|audio|subtitle)$'),
) -> dict[str, Any]:
    user = require_user(request)
    return store.list_page(
        user_id=int(user["id"]),
        page=page,
        page_size=page_size,
        search=search,
        kind=kind,
    )


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    return job.snapshot()


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str, request: Request, expected_run_id: str | None = None) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    try:
        if expected_run_id is not None and job.snapshot()['run_id'] != expected_run_id:
            raise ValueError('任务已重新启动，请刷新后停止对应任务')
        task = tts_editor.status(job_id)
        if task.get('status') == 'running' and task.get('task_id'):
            result = tts_editor.cancel(job_id, task['task_id'])
            if not result['accepted']:
                raise ValueError(result.get('reason', '配音编辑正在保存，请稍后停止'))
        return store.cancel(job, expected_run_id=expected_run_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    try:
        store.delete(job)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "message": "任务及其专属 workspace、归档产物已删除"}


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str, request: Request, confirm_legacy_image_cost: bool = False) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    if job.status not in {"failed", "cancelled", "waiting_confirmation"}:
        raise HTTPException(status_code=400, detail="只有失败、已停止或等待确认的任务可以继续")
    if is_step_workflow_v2(job.request):
        stage = str(job.request.get("_step_mode_stage") or "")
        if stage == "prompt_review":
            raise HTTPException(status_code=409, detail="请在分步模式核对提示词，确认后再生成图片")
        if stage in {"visual_running", "render_setup", "render_running"}:
            try:
                validate_step_audio_snapshot(job, require_revision=stage == "visual_running")
            except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
                raise HTTPException(
                    status_code=409,
                    detail=f"检测到确定性的配音/字幕资产冲突，已禁止重复渲染：{exc}",
                ) from exc
    if (not confirm_legacy_image_cost and job.status in {"failed", "cancelled"}
            and job.request.get("use_cloud_image_pool") and job.step in {"visual", "cancelled", "cloud_login_required"}):
        from .cloud_image_receipts import legacy_resume_warning
        warning = legacy_resume_warning(job.logs)
        if warning:
            raise HTTPException(status_code=428, detail=warning)
    try:
        return store.resume(job)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(409, "读取项目检查点失败，请检查磁盘或目录权限") from exc


def _poster_rescue_job(job_id, request):
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user['id']):
        raise HTTPException(404, "job not found")
    return job


def _rescue_posters(job, **decision):
    try:
        return store.rescue_posters(job, **decision)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(409, "单图补救记录读写失败，请检查磁盘或目录权限") from exc


@app.get("/api/jobs/{job_id}/poster-rescue")
def list_failed_posters(job_id: str, request: Request):
    return _rescue_posters(_poster_rescue_job(job_id, request))


@app.post("/api/jobs/{job_id}/poster-rescue")
def save_failed_poster(
    job_id: str, request: Request, part: str = Form(...), id: str = Form(...),
    revision: str = Form(...), prompt: str | None = Form(None),
    keep: str | None = Form(None, max_length=256), image: UploadFile | None = File(None),
):
    job = _poster_rescue_job(job_id, request)
    try:
        selection = json.loads(keep) if keep is not None else None
        if image is not None and keep is not None:
            raise ValueError("替换图片时请勿同时提交参考图选择")
        jpeg = poster_rescue.normalize_image(image.file.read(poster_rescue.MAX_BYTES + 1)) if image else None
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "参考图选择格式错误") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _rescue_posters(job, part=part, slot=id, revision=revision,
                           jpeg=jpeg, prompt=prompt, keep=selection)


@app.get("/api/jobs/{job_id}/step-workflow/prompts")
def get_step_prompts(job_id: str, request: Request):
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(404, "job not found")
    if (not is_step_workflow_v2(job.request) or job.status != "waiting_confirmation"
            or job.request.get("_step_mode_stage") != "prompt_review"):
        raise HTTPException(409, "当前任务未在等待确认提示词")
    try:
        return {"revision": job.request["_step_prompt_revision"], "items": poster_review.items(poster_review.load(job))}
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise HTTPException(409, "未能读取本任务的分镜提示词，请检查项目文件") from exc


@app.post("/api/jobs/{job_id}/step-workflow/advance")
def advance_step_workflow(
    job_id: str,
    payload: StepWorkflowAdvanceRequest,
    request: Request,
) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    if not is_step_workflow_v2(job.request):
        raise HTTPException(status_code=409, detail="该任务不是新版分步任务")
    # Serialize validation, snapshot writes and queue handoff for this job only.
    lock = vars(job).setdefault("_advance_lock", threading.Lock())
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "已在处理本次确认，请勿重复提交")
    try:
        return _advance_guided_job(job, payload, user)
    finally:
        lock.release()


def _advance_guided_job(job, payload, user):
    if job.status != "waiting_confirmation":
        raise HTTPException(status_code=409, detail="当前分步阶段仍在运行或尚未准备好")
    stage = job.request.get("_step_mode_stage")
    if stage == 'prompt_review' or payload.action == 'confirm_prompts':
        if stage != 'prompt_review' or payload.action != 'confirm_prompts':
            raise HTTPException(409, "请先核对提示词，不能跳过确认直接出图")
        params = payload.parameters
        if (set(params) - {'revision', 'updates'} or params.get('updates', {}) is None
                or not params.get('revision') or params['revision'] != job.request.get('_step_prompt_revision')):
            raise HTTPException(409, '提示词版本已变化，请刷新后再确认')
        try:
            audio = validate_step_audio_snapshot(job)['fingerprint']
            parts = poster_review.load(job, audio)
            poster_review.items(parts, params.get('updates', {}))
            job.request['_step_prompt_revision'] = poster_review.save(job, parts, audio)
            return store.advance_step_workflow(job, payload.action)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            raise HTTPException(409, f"无法确认提示词：{exc}") from exc
    start_visual = payload.action in {'start_visual', 'preview_prompts'}
    if start_visual and (stage != 'visual_setup' or job.request.get('dynamic_video')):
        raise HTTPException(409, '请在图文分步的画面设置阶段操作')
    if payload.action == "confirm_audio" and tts_editor.status(job.id).get("status") == "running":
        raise HTTPException(status_code=409, detail="选中句仍在重配音，请等待完成后再确认")
    if payload.action == "confirm_visual" and visual_editor.status(job.id).get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="仍有图片正在重绘或替换，请等待完成后再确认")

    allowed_by_action = {
        "confirm_audio": set(),
        "start_visual": {
            "video_orientation",
            "dynamic_text_mode", "video_generation_backend", "comfyui_profile_id",
            "comfyui_h3_prompt_agent", "comfyui_reference_audio",
            "content_mode", "director_strategy", "scene_references_enabled", "auto_split_long_text", "split_text_threshold",
            "visual_backend", "use_cloud_image_pool", "language_route", "method", "size", "image_profile_id", "image_resolution", "visual_prompt_mode",
            "visual_pacing_preset", "visual_min_duration", "visual_target_duration",
            "visual_max_duration", "visual_max_slides", "visual_style_prompt", "dynamic_max_shot_duration", "dynamic_cluster_duration_recommended",
            "global_character_prompt", "reference_image_ids", "reference_image_notes", "reference_image_labels", "reference_image_kinds", "story_environment_prompt", "presenter_mode", "presenter_reference_id",
            "visual_prompt_system", "agent0_prompt_system", "agent1_prompt_system",
            "agent2_director_theme",
        },
        "confirm_visual": set(),
        "start_render": {
            "intro_video_id", "outro_video_id",
            "video_orientation", "subtitle_layouts", "image_transition",
            "video_render_variant", "bgm_enabled", "bgm_tracks",
            "bgm_fade_enabled", "bgm_fade_duration",
        },
    }
    allowed = allowed_by_action["start_visual" if start_visual else payload.action]
    updates = {key: value for key, value in payload.parameters.items() if key in allowed}
    if updates:
        merged = {**job.request, **updates}
        try:
            validated = GenerateRequest(**{
                key: value for key, value in merged.items()
                if key in GenerateRequest.model_fields
            }).model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"阶段参数格式不正确：{exc}") from exc
        if start_visual and validated.get("visual_prompt_mode") == "simple":
            validated["visual_prompt_system"] = build_visual_prompt_system(
                str(validated.get("visual_style_prompt") or ""),
                str(validated.get("content_mode") or CONTENT_MODE_STORY),
                str(validated.get("global_character_prompt") or ""),
            )
        job.request.update({key: validated[key] for key in allowed if key in validated})
        if job.request.get("tts_voice_id") is None:
            job.request["tts_voice_id"] = validated["tts_voice_id"]
        store.update(job, request=job.request)
        persist_step_workflow_state(
            job,
            str(job.request.get("_step_mode_stage") or "audio_review"),
            message=job.message,
        )
        store.update(job, request=job.request)
    if payload.action == "confirm_audio":
        try:
            revision = tts_editor.commit_step_review(job=job, user_id=int(user["id"]))
            store.log(job, f"配音精修已封存为唯一时间轴：{revision['sentence_count']} 句")
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=409, detail=f"配音精修确认失败：{exc}") from exc
    if start_visual:
        if payload.action == 'preview_prompts' and str(job.request.get('visual_backend') or 'poster').lower() not in {'poster', 'online-poster', 'runninghub'}:
            raise HTTPException(400, '仅在线海报模式支持先看提示词')
        if not job.request.get("use_cloud_image_pool") and str(job.request.get("image_profile_id") or "").strip():
            from .image_profiles import profile_snapshot
            try:
                job.request["image_profile_snapshot"] = profile_snapshot(
                    str(job.request["image_profile_id"]), str(job.request.get("image_resolution") or "")
                )
                store.update(job, request=job.request)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            revision = validate_step_audio_snapshot(job)
            store.log(job, f"出图前配音快照校验通过：{revision['sentence_count']} 句")
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=409,
                detail=f"配音精修资产未同步，已在出图前阻止：{exc}",
            ) from exc
        visual_request = {**job.request, "step_mode": False}
        config_error = _required_job_config_error(visual_request)
        if config_error:
            raise HTTPException(status_code=400, detail=config_error)
        from .language_routing import uses_cloud_language
        if bool(job.request.get("use_cloud_image_pool")) or uses_cloud_language(job.request):
            client = cloud_client_for(int(user["id"]))
            cloud_state = client.session_snapshot()
            if not cloud_state.get("configured"):
                raise HTTPException(status_code=503, detail="号池云端地址尚未配置，请设置 CLOUD_API_BASE_URL")
            if not cloud_state.get("authenticated"):
                raise HTTPException(status_code=401, detail="使用号池前请先登录右上角云端账户")
            try:
                account = client.account_summary()
                if uses_cloud_language(job.request):
                    client.model_pool_status()
                if job.request.get("use_cloud_image_pool"):
                    client.image_pool_status(job.request.get("method", "running"))
                credits = account.get("credits") if isinstance(account.get("credits"), dict) else {}
                if float(credits.get("available") or 0) <= 0:
                    raise HTTPException(status_code=402, detail="云端账户积分不足，无法使用文本与图像号池")
            except CloudApiError as exc:
                raise _cloud_error(exc) from exc
    if payload.action == "start_render" and bool(job.request.get("bgm_enabled")):
        tracks = job.request.get("bgm_tracks") or []
        if not tracks:
            raise HTTPException(status_code=400, detail="已开启 BGM，但尚未添加音乐")
        for track in tracks:
            try:
                source = user_upload_path(int(user["id"]), str(track.get("asset_id") or ""))
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if source.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
                raise HTTPException(status_code=400, detail=f"BGM 只支持常规音频文件：{source.name}")
    if payload.action in {"confirm_visual", "start_render"}:
        try:
            validate_step_audio_snapshot(job, require_revision=False)
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=409,
                detail=f"字幕与时间轴不一致，已禁止进入渲染：{exc}",
            ) from exc
    if payload.action == "confirm_visual":
        output_dir = step_workflow_output_dir(job)
        if output_dir is None:
            raise HTTPException(status_code=409, detail="分步任务尚未建立画面快照")
        try:
            validate_visual_coverage(
                output_dir / "other" / "画面时间线.json",
                output_dir / "other" / "画面映射.json",
                output_dir / "image",
                subtitle_path=None,
            )
        except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            raise HTTPException(
                status_code=409,
                detail=f"画面尚未完整，不能进入渲染阶段：{exc}",
            ) from exc
    try:
        return store.advance_step_workflow(job, payload.action)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _step_srt_timestamp(seconds: float) -> str:
    millis = max(0, int(round(float(seconds) * 1000)))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _step_subtitle_payload(job: Any) -> tuple[Path, Path, list[dict[str, Any]]]:
    output_dir = step_workflow_output_dir(job)
    if output_dir is None:
        raise FileNotFoundError("分步任务尚未建立可编辑快照")
    timeline_path = output_dir / "other" / "画面时间线.json"
    subtitle_path = output_dir / "other" / "最终字幕.srt"
    if not timeline_path.is_file() or not subtitle_path.is_file():
        raise FileNotFoundError("配音与字幕尚未生成完成")
    raw = json.loads(timeline_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("字幕时间线格式不正确")
    items = [item for item in raw if isinstance(item, dict)]
    return timeline_path, subtitle_path, items


@app.get("/api/jobs/{job_id}/step-workflow/subtitles")
def get_step_workflow_subtitles(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    if not is_step_workflow_v2(job.request):
        raise HTTPException(status_code=409, detail="该任务不是新版分步任务")
    try:
        _timeline_path, _subtitle_path, items = _step_subtitle_payload(job)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "items": [
            {
                "slide_id": str(item.get("slide_id") or item.get("id") or f"scene_{index:03d}"),
                "start": float(item.get("start") or 0),
                "end": float(item.get("end") or 0),
                "text": str(item.get("text_content") or item.get("text") or ""),
            }
            for index, item in enumerate(items, start=1)
        ]
    }


@app.post("/api/jobs/{job_id}/step-workflow/subtitles")
def save_step_workflow_subtitles(
    job_id: str,
    payload: StepWorkflowSubtitleRequest,
    request: Request,
) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    if not is_step_workflow_v2(job.request):
        raise HTTPException(status_code=409, detail="该任务不是新版分步任务")
    stage = str(job.request.get("_step_mode_stage") or "")
    if stage not in {"audio_review", "visual_setup"} or job.status != "waiting_confirmation":
        raise HTTPException(status_code=409, detail="只能在配音与字幕确认阶段修改文字")
    try:
        timeline_path, subtitle_path, items = _step_subtitle_payload(job)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    from .subtitle_proofread import preview as proofread_preview, timing_token
    try:
        proofread = proofread_preview(items, payload.updates)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    before_timing = timing_token(items)
    valid_ids = {
        str(item.get("slide_id") or item.get("id") or f"scene_{index:03d}")
        for index, item in enumerate(items, start=1)
    }
    unknown = sorted(set(payload.updates) - valid_ids)
    if unknown:
        raise HTTPException(status_code=422, detail=f"字幕编号不存在：{', '.join(unknown[:5])}")
    for index, item in enumerate(items, start=1):
        slide_id = str(item.get("slide_id") or item.get("id") or f"scene_{index:03d}")
        if slide_id in payload.updates:
            text = str(payload.updates[slide_id]).strip()
            if not text:
                raise HTTPException(status_code=422, detail=f"{slide_id} 的字幕不能为空")
            item["text_content"] = text
            if "text" in item:
                item["text"] = text
    timeline_path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    srt_blocks = []
    for index, item in enumerate(items, start=1):
        start = _step_srt_timestamp(float(item.get("start") or 0))
        end = _step_srt_timestamp(float(item.get("end") or 0))
        text = str(item.get("text_content") or item.get("text") or "").strip()
        srt_blocks.append(f"{index}\n{start} --> {end}\n{text}")
    subtitle_path.write_text("\n\n".join(srt_blocks) + "\n", encoding="utf-8")
    persist_step_workflow_state(job, stage, message="字幕文字已保存，等待确认")
    store.update(job, request=job.request, message="字幕文字已保存，等待确认")
    store.log(job, f"分步模式：已保存 {len(payload.updates)} 句字幕修改")
    result = get_step_workflow_subtitles(job_id, request)
    result['verification'] = {'timing_unchanged': timing_token(items) == before_timing,
                              'audio_unchanged': True, 'tts_called': False, 'changes': proofread['changes']}
    return result


class SubtitleProofreadRequest(BaseModel):
    updates: dict[str, str] = Field(default_factory=dict)
    reference_text: str = Field(default='', max_length=50000)
    terms: list[str] = Field(default_factory=list, max_length=200)


@app.post('/api/jobs/{job_id}/step-workflow/subtitles/preview')
def preview_step_subtitles(job_id: str, payload: SubtitleProofreadRequest, request: Request):
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user['id']):
        raise HTTPException(404, 'job not found')
    try:
        _, _, items = _step_subtitle_payload(job)
        from .subtitle_proofread import preview
        return preview(items, payload.updates, payload.reference_text or str(job.request.get('script') or ''), payload.terms)
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


_TTS_SETTINGS = {
    "tts_voice_id", "tts_speed", "tts_volume", "tts_pitch", "tts_parallelism",
    "drama3_reference_text", "tts_english_normalization",
    "tts_emotion", "tts_emotion_weight", "tts_pronunciation",
    "qwen_tts_voice", "qwen_tts_instructions", "qwen_tts_optimize_instructions",
    "cluster_voice_type", "cluster_voice_id",
}


@app.post("/api/jobs/{job_id}/resume-with-tts")
def resume_with_tts(job_id: str, payload: SwitchTtsRequest, request: Request) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    job = store.get(job_id)
    if not job or job.user_id != user_id:
        raise HTTPException(404, "job not found")
    expected = payload.expected_tts_engine
    version = job.updated_at
    try:
        store.check_tts_switch(job, expected)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    params = payload.parameters
    if params.keys() - _TTS_SETTINGS - {"tts_engine"}:
        raise HTTPException(400, "切换引擎只能修改配音参数")
    target = params.get("tts_engine")
    if target not in ("indextts25", "cluster", "qwen", "drama3"):
        raise HTTPException(400, "请选择配音引擎")
    if target == ("indextts25" if expected == "indextts2" else expected):
        raise HTTPException(400, "未切换引擎，请使用原任务断点续跑")
    if target in ("cluster", "qwen") and not payload.confirm_remote_tts:
        raise HTTPException(400, "请先确认将原文提交到云端配音，可能产生费用")
    if target == "cluster" and not str(params.get("cluster_voice_id") or "").strip():
        raise HTTPException(400, "请明确选择本次使用的集群音色")
    try:
        # Never reparse or overwrite unrelated settings from historical jobs.
        validated = GenerateRequest(**params).model_dump()
    except ValueError as exc:
        raise HTTPException(422, "配音参数无效，请检查音色及语音设置") from exc
    updates = {key: validated[key] for key in params}
    if target == "cluster":
        updates["cluster_voice_type"] = validated["cluster_voice_type"]
    _validate_tts_engine({**job.request, **updates}, user_id)
    try:
        return store.switch_failed_tts(job, updates, expected_engine=expected, expected_updated_at=version)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/jobs/{job_id}/retry-tts")
def retry_job_tts(
    job_id: str,
    request: Request,
    payload: RetryTtsRequest | None = None,
) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    if job.status != "waiting_confirmation" or job.request.get("skip_tts"):
        raise HTTPException(400, "仅配音确认阶段可重新配音，失败任务请使用切换引擎续跑")
    allowed = _TTS_SETTINGS
    requested = dict(payload.parameters if payload else {})
    updates = {key: value for key, value in requested.items() if key in allowed}
    if updates:
        merged = {**job.request, **updates}
        try:
            validated = GenerateRequest(**{
                key: value for key, value in merged.items()
                if key in GenerateRequest.model_fields
            }).model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"配音参数格式不正确：{exc}") from exc
        job.request.update({key: validated[key] for key in allowed if key in validated})
        store.update(job, request=job.request)
    try:
        return store.retry_tts(job)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}/logs")
def get_job_logs(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    return {"logs": job.logs}


@app.get("/api/jobs/{job_id}/diagnostic-package")
def download_job_diagnostic_package(job_id: str, request: Request) -> FileResponse:
    """Export a privacy-filtered support package for one owned job."""
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    try:
        package_path = create_diagnostic_package(job)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法创建问题诊断包: {exc}") from exc
    return FileResponse(
        str(package_path),
        media_type="application/zip",
        filename=package_path.name,
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/jobs/{job_id}/full-diagnostic-package")
def download_full_diagnostic(job_id: str, request: Request, consent: bool = False, clip_second: int | None = None) -> FileResponse:
    import tempfile
    from starlette.background import BackgroundTask
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    if request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(status_code=403, detail="请从工作台导出诊断包")
    if not consent:
        raise HTTPException(status_code=400, detail="需明确同意包含项目私密资料")
    if clip_second is not None and not 0 <= clip_second <= 86400:
        raise HTTPException(status_code=400, detail="片段时间无效")
    temp = tempfile.TemporaryDirectory(prefix="ocv-full-diagnostic-")
    try:
        path = create_diagnostic_package(job, private_dir=Path(temp.name), clip_second=clip_second)
        return FileResponse(path, filename=path.name, media_type="application/zip",
            headers={"Cache-Control": "no-store"}, background=BackgroundTask(temp.cleanup))
    except Exception:
        temp.cleanup()
        raise


@app.get("/api/jobs/{job_id}/diagnostic-estimate")
def diagnostic_estimate(job_id: str, request: Request):
    from .diagnostic_project import write_project
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user['id']):
        raise HTTPException(status_code=404, detail="job not found")
    return {'project_bytes':write_project(None, PROJECT_ROOT, job)}


@app.get("/api/jobs/{job_id}/assets")
def get_job_assets(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    return {
        "assets": list_media_assets(
            user_id=int(user["id"]),
            generation_job_id=job_id,
        )
    }


@app.get("/api/jobs/{job_id}/artifacts/{filename}")
def get_artifact(job_id: str, filename: str, request: Request) -> FileResponse:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="artifact not found")
    path = (JOBS_DIR / job_id / "artifacts" / filename).resolve()
    expected_root = (JOBS_DIR / job_id / "artifacts").resolve()
    if expected_root not in path.parents or not path.exists():
        raise HTTPException(status_code=404, detail="artifact not found")
    media_type = "video/mp4" if path.suffix.lower() == ".mp4" else None
    return FileResponse(str(path), media_type=media_type)


@app.post("/api/jobs/{job_id}/output-folder")
def open_job_output_folder(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    output_root = OUTPUT_DIR.resolve()
    project_dir: Path | None = None
    if bool(job.request.get('dynamic_video')) and str(job.request.get('_dynamic_video_project_id') or ''):
        candidate = step_workflow_output_dir(job)
        if candidate is not None and candidate.is_dir():
            project_dir = candidate
    for asset in list_media_assets(user_id=int(user["id"]), generation_job_id=job_id):
        if project_dir is not None:
            break
        if str(asset.get("role") or "") != "project_output":
            continue
        try:
            stored_path = Path(str(asset.get("storage_path") or ""))
            candidate = (stored_path if stored_path.is_absolute() else PROJECT_ROOT / stored_path).resolve()
            relative = candidate.relative_to(output_root)
        except (OSError, ValueError):
            continue
        if relative.parts:
            possible_dir = output_root / relative.parts[0]
            if possible_dir.is_dir():
                project_dir = possible_dir
                break
    # Subtitle-only jobs created before output archiving was added have a valid
    # artifact but no project_output database row. Migrate them lazily when the
    # user asks to open their output folder, so historical jobs remain usable.
    if project_dir is None and bool(job.request.get("subtitle_only")):
        legacy_srt = JOBS_DIR / job_id / "artifacts" / "final_short.srt"
        if legacy_srt.is_file():
            project_dir = OUTPUT_DIR / job_id
            project_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy_srt, project_dir / "最终字幕.srt")
    if project_dir is None:
        raise HTTPException(status_code=404, detail="project output folder is not available yet")
    if os.name != "nt":
        raise HTTPException(status_code=501, detail="open-folder is currently supported on Windows only")
    try:
        _open_windows_explorer(project_dir)
    except (OSError, FileNotFoundError) as exc:
        raise HTTPException(status_code=500, detail=f"could not open output folder: {exc}") from exc
    return {"ok": True, "path": str(project_dir)}


@app.post("/api/jobs/{job_id}/step-mode/visual-preview-folder")
def open_step_mode_visual_preview_folder(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    folder = JOBS_DIR / job_id / "step_mode_preview_images"
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="visual preview images are not available yet")
    if os.name != "nt":
        raise HTTPException(status_code=501, detail="open-folder is currently supported on Windows only")
    try:
        _open_windows_explorer(folder)
    except (OSError, FileNotFoundError) as exc:
        raise HTTPException(status_code=500, detail=f"could not open visual preview folder: {exc}") from exc
    return {"ok": True, "path": str(folder)}


@app.get("/api/subtitle-fonts")
def list_subtitle_fonts(request: Request) -> dict[str, Any]:
    owner = int(require_user(request)["id"])
    return {"fonts": system_subtitle_fonts(), "owner_id": owner, "imported": subtitle_fonts.list_fonts(owner)}


@app.get("/api/jobs/{job_id}/subtitle-rendered-video")
def get_subtitle_rendered_video(job_id: str, request: Request) -> FileResponse:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="subtitle video not found")
    path = OUTPUT_DIR / job_id / "带字幕视频.mp4"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="subtitle video not found")
    return FileResponse(str(path), media_type="video/mp4", filename="带字幕视频.mp4")


@app.post("/api/jobs/{job_id}/subtitle-render")
def render_subtitle_video(job_id: str, payload: SubtitleRenderRequest, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    if not bool(job.request.get("subtitle_only")):
        raise HTTPException(status_code=400, detail="仅模块 2 字幕任务支持独立添加字幕")
    if job.status not in {"completed", "failed"}:
        raise HTTPException(status_code=409, detail="请等待当前字幕任务结束")
    source_id = str(job.request.get("source_audio_id") or "").strip()
    if not source_id:
        raise HTTPException(status_code=400, detail="未找到原始音频或视频素材")
    source = user_upload_path(int(user["id"]), source_id)
    srt_path = OUTPUT_DIR / job_id / "最终字幕.srt"
    if not srt_path.is_file():
        srt_path = JOBS_DIR / job_id / "artifacts" / "final_short.srt"
    if not source.is_file() or not srt_path.is_file():
        raise HTTPException(status_code=404, detail="原始媒体或 SRT 字幕文件不存在")
    output = OUTPUT_DIR / job_id / "带字幕视频.mp4"
    subtitle_bgm_tracks: list[dict[str, Any]] = []
    if payload.bgm_enabled:
        if not payload.bgm_tracks:
            raise HTTPException(status_code=400, detail="已开启 BGM，请至少上传一首音乐")
        for item in payload.bgm_tracks:
            try:
                bgm_source = user_upload_path(int(user["id"]), item.asset_id)
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if bgm_source.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
                raise HTTPException(status_code=400, detail=f"BGM 只支持常规音频文件：{bgm_source.name}")
            subtitle_bgm_tracks.append({"path": str(bgm_source), "volume_db": item.volume_db})
    store.update(job, status="running", step="subtitle_render", progress=5, message="正在准备添加字幕")

    def worker() -> None:
        try:
            store.log(job, "收到添加字幕请求：不重新识别、不重新校对，直接开始渲染")
            render_standalone_subtitle_video(
                job, store, source, srt_path, output,
                style_key=payload.style,
                font_name=payload.font_name,
            )
            bgm_archive_dir = output.parent / "BGM"
            bgm_manifest_path = output.parent / "BGM设置.json"
            if subtitle_bgm_tracks:
                store.update(job, status="running", step="subtitle_render", progress=92, message="正在添加背景音乐")
                store.log(job, f"BGM：按顺序添加 {len(subtitle_bgm_tracks)} 首音乐，播放完后列表循环")
                mix_bgm_into_videos(
                    [output],
                    subtitle_bgm_tracks,
                    fade_enabled=payload.bgm_fade_enabled,
                    fade_duration=payload.bgm_fade_duration,
                )
                if bgm_archive_dir.exists():
                    shutil.rmtree(bgm_archive_dir)
                bgm_archive_dir.mkdir(parents=True, exist_ok=True)
                archived_tracks: list[dict[str, Any]] = []
                for index, item in enumerate(subtitle_bgm_tracks, 1):
                    bgm_source = Path(str(item["path"]))
                    target = bgm_archive_dir / f"{index:03d}{bgm_source.suffix.lower()}"
                    shutil.copy2(bgm_source, target)
                    archived_tracks.append({"filename": target.name, "volume_db": item["volume_db"]})
                bgm_manifest_path.write_text(json.dumps({
                    "enabled": True,
                    "tracks": archived_tracks,
                    "fade_enabled": payload.bgm_fade_enabled,
                    "fade_duration": payload.bgm_fade_duration,
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                store.log(job, "BGM 添加完成，音乐及设置已归档到字幕任务输出目录。")
            else:
                if bgm_archive_dir.exists():
                    shutil.rmtree(bgm_archive_dir)
                bgm_manifest_path.unlink(missing_ok=True)
            artifacts = dict(job.artifacts)
            artifacts["subtitle_video"] = f"/api/jobs/{job.id}/subtitle-rendered-video"
            store.update(job, status="completed", step="completed", progress=100, message="字幕视频已生成", artifacts=artifacts)
            store.log(job, f"字幕添加完成：{output}")
        except GenerationCancelled:
            store.log(job, "字幕添加已停止")
        except Exception as exc:
            store.log(job, f"字幕添加失败：{type(exc).__name__}: {exc}")
            store.update(job, status="failed", step="failed", error=str(exc), message="字幕添加失败")

    threading.Thread(target=worker, daemon=True).start()
    return job.snapshot()


def _owned_completed_job(job_id: str, request: Request) -> tuple[Any, int]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="job not found")
    step_editable = (
        is_step_workflow_v2(job.request)
        and job.status == "waiting_confirmation"
        and str(job.request.get("_step_mode_stage") or "")
        in {"audio_review", "visual_setup", "visual_review", "render_setup"}
    )
    if job.status != "completed" and not step_editable:
        raise HTTPException(status_code=409, detail="visual editing is available after a job completes")
    return job, int(user["id"])


@app.get("/api/jobs/{job_id}/visual-editor")
def get_visual_editor(job_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        return visual_editor.inspect(job_id, user_id)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=404, detail=f"visual editor data is unavailable: {exc}") from exc


@app.get("/api/jobs/{job_id}/visual-editor/status")
def get_visual_editor_status(job_id: str, request: Request) -> dict[str, Any]:
    _owned_completed_job(job_id, request)
    return visual_editor.status(job_id)


@app.get("/api/visual-editor/projects")
def list_visual_editor_projects(request: Request) -> dict[str, Any]:
    user = require_user(request)
    projects = []
    for item in visual_editor.projects(int(user["id"])):
        job = store.get(str(item["id"]))
        if job and job.status == "completed":
            projects.append(item)
    return {"projects": projects}


@app.get("/api/jobs/{job_id}/visual-images/{filename}")
def get_visual_editor_image(job_id: str, filename: str, request: Request) -> FileResponse:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        path = visual_editor.image_path(job_id, user_id, filename)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="image not found") from exc
    return FileResponse(
        str(path),
        media_type={".png": "image/png", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg"),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@app.get("/api/jobs/{job_id}/visual-transition-preview")
def get_visual_transition_preview(job_id: str, request: Request, kind: str, first: str, second: str,
                                  orientation: str = "landscape", segment_seconds: float | None = None) -> FileResponse:
    """Short sample of the chosen entrance transition between two of this job's pictures (local, free)."""
    _job, user_id = _owned_completed_job(job_id, request)
    from .illustrated_transitions import normalize
    try:
        kind = normalize(kind)
        paths = [visual_editor.image_path(job_id, user_id, name) for name in (first, second)]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=404, detail="image not found") from exc
    portrait = orientation == "portrait"
    import hashlib
    from module5_video_render import configured_fade_seconds, entrance_frames, render_transition_preview
    fps = max(12, min(60, int(float(os.getenv("VIDEO_RENDER_FPS", "30")))))
    fade = configured_fade_seconds()
    if segment_seconds is not None:
        if not 0 <= segment_seconds <= 86400:
            raise HTTPException(status_code=400, detail="画面时长无效")
        fade = entrance_frames(segment_seconds, fps, fade) / fps
    stamp = "|".join([kind, str(portrait), f"{fade:.6f}", str(fps), "v3"]
                     + [f"{p.name}:{p.stat().st_mtime_ns}:{p.stat().st_size}" for p in paths])
    # One folder per user and job: a preview is never served across projects.
    folder = PROJECT_ROOT / "runtime" / "temp" / "transition_previews" / str(int(user_id)) / job_id
    target = folder / (hashlib.sha256(stamp.encode("utf-8")).hexdigest()[:24] + ".mp4")
    if not target.is_file():
        try:
            render_transition_preview(paths[0], paths[1], kind, target, portrait=portrait, fade_seconds=fade, fps=fps)
        except Exception as exc:  # noqa: BLE001 - shown to the user, export is unaffected
            raise HTTPException(status_code=500, detail=f"转场预览生成失败：{exc}") from exc
        old = sorted(folder.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        for stale in old[:-20]:
            stale.unlink(missing_ok=True)
    return FileResponse(str(target), media_type="video/mp4")


@app.get("/api/jobs/{job_id}/scene-reference/{macro_id}")
def get_scene_reference(job_id: str, macro_id: str, request: Request) -> FileResponse:
    _job, user_id = _owned_completed_job(job_id, request)
    project = visual_editor.output_dir(job_id, user_id)
    mapping = visual_editor._load_mapping(project)
    item = next((row for row in mapping if row.get("macro_scene_id") == macro_id), {})
    value = (item.get("scene_reference") or {}).get("path")
    path = Path(str(value or "")).resolve()
    root = (project / "other" / "scene_references").resolve()
    if not value or root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="scene reference not found")
    return FileResponse(
        str(path),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@app.get("/api/jobs/{job_id}/scene-assets")
def get_scene_assets(job_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    mapping = visual_editor._load_mapping(visual_editor.output_dir(job_id, user_id))
    assets = {}
    for item in mapping:
        scene = item.get("scene_reference") or {}
        sid = scene.get("scene_id")
        if not sid:
            continue
        asset = assets.setdefault(sid, {"id": "scene_asset_" + sid, "name": scene.get("name") or sid,
            "references": [{'label': f'图{index+1}', 'image_url': f'/api/jobs/{job_id}/reference-material/scene_asset_{sid}/{index}'} for index, _ in enumerate(scene.get('reference_image_paths') or [])],
            "prompt": scene.get("prompt") or "", "image_url": f"/api/jobs/{job_id}/scene-reference/{item['macro_scene_id']}", "used_by": []})
        asset["used_by"].append(item["macro_scene_id"])
    with visual_editor._lock:
        tasks = dict(visual_editor._image_tasks.get(job_id) or {})
    for asset in assets.values():
        asset["task"] = tasks.get(asset["id"], {})
    return {"items": list(assets.values())}


@app.get('/api/jobs/{job_id}/reference-material/{macro_id}/{index}')
def get_reference_material(job_id: str, macro_id: str, index: int, request: Request) -> FileResponse:
    _job, user_id = _owned_completed_job(job_id, request)
    project = visual_editor.output_dir(job_id, user_id)
    mapping = visual_editor._load_mapping(project)
    item = next((row for row in mapping if row.get('macro_scene_id') == macro_id), {})
    if macro_id.startswith('scene_asset_'):
        scene = next((row.get('scene_reference') for row in mapping if (row.get('scene_reference') or {}).get('scene_id') == macro_id.removeprefix('scene_asset_')), {})
        item = {'reference_image_paths': scene.get('reference_image_paths', []),
                'reference_materials': scene.get('reference_image_paths', [])}
    paths = item.get('reference_image_paths') or []
    if index < 0 or index >= len(item.get('reference_materials') or []) or index >= len(paths):
        raise HTTPException(status_code=404, detail='reference material not found')
    path = Path(paths[index]).resolve()
    if project.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail='reference material not found')
    return FileResponse(str(path), headers={'Cache-Control': 'no-store'})


@app.get("/api/jobs/{job_id}/visual-bgm/{filename}")
def get_visual_editor_bgm(job_id: str, filename: str, request: Request) -> FileResponse:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        path = visual_editor.bgm_path(job_id, user_id, filename)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="BGM not found") from exc
    return FileResponse(
        str(path),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.post("/api/jobs/{job_id}/visual-editor/{macro_id}/redraw")
def redraw_visual_editor_image(
    job_id: str,
    macro_id: str,
    payload: VisualRedrawRequest,
    request: Request,
) -> dict[str, Any]:
    job, _user_id = _owned_completed_job(job_id, request)
    reference_upload_paths: list[str] = []
    for upload_id in payload.reference_upload_ids:
        try:
            source = upload_path(int(job.user_id), str(upload_id))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="重绘参考图不存在，请重新上传") from exc
        if source.suffix.lower() not in IMAGE_EXTENSIONS:
            raise HTTPException(status_code=400, detail="重绘参考图仅支持 JPG、JPEG、PNG 或 WebP")
        reference_upload_paths.append(str(source))
    visual_editor.redraw(
        job=job,
        prompt=payload.prompt.strip(),
        macro_id=macro_id,
        reference_macro_ids=payload.reference_macro_ids,
        reference_upload_paths=reference_upload_paths,
        use_scene_reference=payload.use_scene_reference,
        image_resolution=payload.image_resolution,
    )
    return {"ok": True, "message": "image redraw started"}


@app.post("/api/jobs/{job_id}/visual-editor/{macro_id}/upload")
async def upload_visual_editor_image(
    job_id: str,
    macro_id: str,
    request: Request,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    job, _user_id = _owned_completed_job(job_id, request)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in IMAGE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="only JPG/JPEG replacement images are supported")
    data = await file.read()
    if not data or len(data) > 30 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="replacement image must be between 1 byte and 30 MB")
    upload_dir = JOBS_DIR / job.id / "visual_editor_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    source = upload_dir / f"{macro_id}_{int(time.time() * 1000)}{suffix}"
    source.write_bytes(data)
    visual_editor.upload(job=job, macro_id=macro_id, source=source)
    return {"ok": True, "message": "local image replacement started"}


@app.post("/api/jobs/{job_id}/visual-editor/{macro_id}/undo")
def undo_visual_editor_image(job_id: str, macro_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        visual_editor.undo(job_id=job_id, user_id=user_id, macro_id=macro_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/jobs/{job_id}/visual-editor/{macro_id}/reset-prompt")
def reset_visual_editor_prompt(job_id: str, macro_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        prompt = visual_editor.reset_prompt(job_id=job_id, user_id=user_id, macro_id=macro_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "prompt": prompt}


@app.post("/api/jobs/{job_id}/visual-editor/{macro_id}/commit-baseline")
def commit_visual_editor_baseline(
    job_id: str,
    macro_id: str,
    payload: VisualBaselineRequest,
    request: Request,
) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    try:
        visual_editor.commit_baseline(
            job=job,
            user_id=user_id,
            macro_id=macro_id,
            prompt=payload.prompt,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "message": f"{macro_id} 已确认为新的原图"}


@app.post("/api/jobs/{job_id}/visual-editor/commit-all-baselines")
def commit_all_visual_editor_baselines(job_id: str, request: Request) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    try:
        count = visual_editor.commit_all_baselines(job=job, user_id=user_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "count": count, "message": f"已将当前 {count} 张图片确认为新的原图"}


@app.post("/api/jobs/{job_id}/visual-editor/{macro_id}/timing")
def adjust_visual_editor_timing(
    job_id: str,
    macro_id: str,
    payload: VisualTimingAdjustRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        return visual_editor.adjust_timing(
            job_id=job_id,
            user_id=user_id,
            macro_id=macro_id,
            action=payload.action,
        )
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/timing/reset")
def reset_visual_editor_timing(job_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        return visual_editor.reset_timing(job_id=job_id, user_id=user_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/timing/commit")
def commit_visual_editor_timing(job_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        return visual_editor.commit_timing_baseline(job_id=job_id, user_id=user_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/timing/history")
def restore_visual_editor_timing_history(
    job_id: str,
    payload: VisualTimingHistoryRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        return visual_editor.restore_timing_history(
            job_id=job_id,
            user_id=user_id,
            history_id=payload.history_id,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/{macro_id}/timing/remove")
def remove_visual_editor_timing_picture(job_id: str, macro_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        return visual_editor.remove_timing_picture(job_id=job_id, user_id=user_id, macro_id=macro_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/timing/insert")
def insert_visual_editor_timing_picture(
    job_id: str,
    payload: VisualPictureInsertRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再添加画面")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请等待单句重配完成后再添加画面")
    try:
        return visual_editor.insert_timing_picture(
            job_id=job_id,
            user_id=user_id,
            source_macro_id=payload.source_macro_id,
            first_slide_id=payload.first_slide_id,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/subtitles")
def save_visual_editor_subtitles(
    job_id: str,
    payload: VisualSubtitleUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再修改字幕")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请等待单句重配完成后再修改字幕")
    try:
        return visual_editor.save_subtitle_texts(
            job_id=job_id,
            user_id=user_id,
            updates=payload.updates,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/subtitles/split")
def split_visual_editor_subtitle(
    job_id: str,
    payload: VisualSubtitleSplitRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再拆分字幕")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请等待单句重配完成后再拆分字幕")
    try:
        return visual_editor.split_subtitle(
            job_id=job_id,
            user_id=user_id,
            slide_id=payload.slide_id,
            left_text=payload.left_text,
            right_text=payload.right_text,
            boundary=payload.boundary,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/subtitles/history")
def restore_visual_editor_subtitle_history(
    job_id: str,
    payload: VisualSubtitleHistoryRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再恢复字幕历史")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请稍后再恢复字幕历史")
    try:
        return visual_editor.restore_subtitle_history(
            job_id=job_id,
            user_id=user_id,
            history_id=payload.history_id,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}/visual-editor/audio")
def get_visual_editor_audio(job_id: str, request: Request) -> FileResponse:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        path = visual_editor.subtitle_audio_path(job_id, user_id)
    except OSError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        str(path),
        media_type="audio/wav",
        filename=path.name,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.post("/api/jobs/{job_id}/visual-editor/subtitles/boundary-preview")
def preview_visual_editor_subtitle_boundary(
    job_id: str,
    payload: VisualSubtitleBoundaryPreviewRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再校准字幕")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请稍后再校准字幕")
    try:
        return visual_editor.preview_subtitle_boundary(
            job_id=job_id,
            user_id=user_id,
            left_slide_id=payload.left_slide_id,
        )
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/subtitles/boundary")
def apply_visual_editor_subtitle_boundary(
    job_id: str,
    payload: VisualSubtitleBoundaryApplyRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再修改字幕边界")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请稍后再修改字幕边界")
    try:
        return visual_editor.apply_subtitle_boundary(
            job_id=job_id,
            user_id=user_id,
            left_slide_id=payload.left_slide_id,
            boundary=payload.boundary,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}/tts-editor")
def get_tts_editor(job_id: str, request: Request) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    return tts_editor.inspect(job_id, user_id)


@app.get("/api/jobs/{job_id}/tts-editor/status")
def get_tts_editor_status(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user['id']):
        raise HTTPException(404, 'job not found')
    user_id = int(user['id'])
    revision = tts_editor.revision(job_id, user_id)
    try:
        pending = tts_editor.pending_alignment(job_id, user_id)
    except (OSError, ValueError):
        pending = None
    task = tts_editor.status(job_id)
    return {"task": task, "revision": revision, "adopted_version": revision,
            "pending_version": task.get('pending_version'), "pending_alignment": pending}


class TtsEditCancelRequest(BaseModel):
    task_id: str


@app.post('/api/jobs/{job_id}/tts-editor/cancel')
def cancel_tts_editor(job_id: str, payload: TtsEditCancelRequest, request: Request):
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user['id']):
        raise HTTPException(404, 'job not found')
    try:
        return tts_editor.cancel(job_id, payload.task_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class TtsEstimatedAdoption(BaseModel):
    token: str
    confirmed: bool = False


@app.get('/api/jobs/{job_id}/tts-editor/pending-audio/{index}')
def preview_pending_tts(job_id: str, index: int, token: str, request: Request):
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        return FileResponse(tts_editor.pending_audio(job_id, user_id, token, index), media_type='audio/wav', headers={'Cache-Control': 'no-store'})
    except (OSError, ValueError) as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post('/api/jobs/{job_id}/tts-editor/adopt-estimated')
def adopt_estimated_tts(job_id: str, payload: TtsEstimatedAdoption, request: Request):
    job, user_id = _owned_completed_job(job_id, request)
    if not payload.confirmed:
        raise HTTPException(400, '需明确确认采用估算字幕时间')
    visual_status = visual_editor.status(job_id)
    if visual_status.get('task', {}).get('status') == 'running' or visual_status.get('has_active_image_tasks'):
        raise HTTPException(409, '请等待当前画面任务完成')
    try:
        tts_editor.adopt_estimated(job, user_id, payload.token)
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'ok': True}


@app.get("/api/jobs/{job_id}/tts-editor/audio/{index}")
def get_tts_editor_audio(job_id: str, index: int, request: Request) -> FileResponse:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        path = tts_editor.audio_path(job_id, user_id, index)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        path,
        media_type="audio/wav",
        filename=path.name,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.post("/api/jobs/{job_id}/tts-editor/regenerate")
def regenerate_tts_segments(
    job_id: str,
    payload: TtsSegmentRegenerateRequest,
    request: Request,
) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再重配音")
    try:
        settings_override = payload.model_dump(
            exclude={"indices", "tts_text_overrides", "subtitle_text_overrides"}, exclude_none=True
        )
        tts_editor.regenerate(
            job=job,
            user_id=user_id,
            indices=payload.indices,
            settings_override=settings_override,
            text_overrides=payload.tts_text_overrides,
            subtitle_text_overrides=payload.subtitle_text_overrides,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "message": "selected TTS regeneration started"}


@app.post("/api/jobs/{job_id}/tts-editor/pause")
def save_tts_boundary_pause(
    job_id: str,
    payload: TtsBoundaryPauseRequest,
    request: Request,
) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染完成后再修改停顿")
    try:
        return tts_editor.set_pause(
            job=job, user_id=user_id, left_index=payload.left_index, seconds=payload.seconds
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post('/api/jobs/{job_id}/tts-editor/rebuild-audio')
def rebuild_tts_audio(job_id: str, payload: TtsRebuildAudioRequest, request: Request) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get('task', {}).get('status') == 'running' or visual_status.get('has_active_image_tasks'):
        raise HTTPException(status_code=409, detail='请等待当前重绘或重新渲染完成后再合成配音')
    try:
        return tts_editor.rebuild_audio(
            job=job, user_id=user_id, pauses=payload.pauses,
            subtitle_text_overrides=payload.subtitle_text_overrides,
            expected_revision=payload.expected_revision,
            subtitle_only_overrides=payload.subtitle_only_overrides,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post('/api/jobs/{job_id}/tts-editor/subtitle-only')
def save_tts_subtitle_only(job_id: str, payload: TtsSubtitleOnlyRequest, request: Request) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get('task', {}).get('status') == 'running' or visual_status.get('has_active_image_tasks'):
        raise HTTPException(status_code=409, detail='请等待当前重绘或重新渲染完成后再修改字幕')
    try:
        return tts_editor.save_subtitle_only(job=job, user_id=user_id, updates=payload.updates,
                                             expected_revision=payload.expected_revision)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _tts_structure_context(job_id, request):
    job, user_id = _owned_completed_job(job_id, request)
    current = visual_editor.status(job_id)
    if current.get('task', {}).get('status') == 'running' or current.get('has_active_image_tasks'):
        raise HTTPException(409, '请等待当前重绘或渲染结束后再增删配音')
    if job.request.get('dynamic_video'):
        from . import video_studio
        with video_studio.LOCK:
            record = video_studio.find_audio_storyboard(user_id, job_id)
            if record:
                video_studio.editable(record, record['revision'])
    return job, user_id


@app.post('/api/jobs/{job_id}/tts-editor/structure/preview')
def preview_tts_structure(job_id: str, payload: TtsStructureRequest, request: Request):
    job, user_id = _tts_structure_context(job_id, request)
    from .tts_structure_edit import preview
    try:
        return preview(tts_editor, job, user_id, payload.model_dump())
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post('/api/jobs/{job_id}/tts-editor/structure')
def edit_tts_structure(job_id: str, payload: TtsStructureRequest, request: Request):
    job, user_id = _tts_structure_context(job_id, request)
    from .tts_structure_edit import start
    try:
        start(tts_editor, job, user_id, payload.model_dump())
        return {'ok': True, 'message': '配音增删已开始，请等待时间轴同步完成'}
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/subtitles/hide")
def hide_visual_editor_subtitle(
    job_id: str,
    payload: VisualSubtitleHideRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再隐藏字幕")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请稍后再隐藏字幕")
    try:
        return visual_editor.hide_subtitle(
            job_id=job_id,
            user_id=user_id,
            slide_id=payload.slide_id,
            mode=payload.mode,
        )
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/visual-editor/subtitles/restore-hidden")
def restore_hidden_visual_editor_subtitle(
    job_id: str,
    payload: VisualSubtitleRestoreRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染任务完成后再恢复字幕")
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="配音时长正在变化，请稍后再恢复字幕")
    try:
        return visual_editor.restore_hidden_subtitle(
            job_id=job_id,
            user_id=user_id,
            slide_id=payload.slide_id,
            force=payload.force,
        )
    except RuntimeError as exc:
        status_code = 409 if str(exc).startswith("RESTORE_CONFLICT:") else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/tts-editor/undo")
def undo_tts_edit(job_id: str, request: Request) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    try:
        return tts_editor.undo(job=job, user_id=user_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/tts-editor/token-count")
def count_tts_editor_tokens(
    job_id: str,
    payload: TtsTokenCountRequest,
    request: Request,
) -> dict[str, Any]:
    _job, user_id = _owned_completed_job(job_id, request)
    try:
        project_dir = tts_editor._project_dir(job_id, user_id)
        tts_editor._ensure_module1_layout(job_id, project_dir)
        manifest = tts_editor._load_manifest(project_dir)
        engine = str(manifest.get("engine") or "indextts25")
        if engine == "indextts2":
            engine = "indextts25"
        if engine not in {"indextts25", "cluster"}:
            return {"engine": engine, "limit": None, "counts": [None for _ in payload.texts]}
        from .tts_segmentation import INDEXTTS25_SEGMENT_MAX_TOKENS, build_indextts25_token_counter
        counter = build_indextts25_token_counter()
        return {
            "engine": engine,
            "limit": INDEXTTS25_SEGMENT_MAX_TOKENS,
            "counts": [counter(text) for text in payload.texts],
        }
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/tts-editor/suggest-boundaries")
def suggest_tts_boundaries(job_id: str, payload: TtsTokenCountRequest, request: Request):
    job, user_id = _owned_completed_job(job_id, request)
    text = "".join(payload.texts)
    if not text.strip() or len(text) > 2400:
        raise HTTPException(status_code=400, detail="断句建议仅处理当前交界，最多 2400 字")
    if tts_editor.status(job_id).get('status') == 'running':
        raise HTTPException(status_code=409, detail="请等待当前配音编辑完成")
    from .tts_segmentation import segment_indextts25_text
    from .language_routing import project_language_scope
    try:
        with project_language_scope(user_id, job.request):
            chunks, source, _ = segment_indextts25_text(text)
        if ''.join(chunks) != text or len(chunks) > 24:
            raise ValueError("断句建议无法完整保留当前文字，请手动调整")
        return {"parts": chunks, "source": source, "message": "仅生成断句建议，尚未保存或重配"}
    except (OSError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/tts-editor/resegment")
def resegment_tts_audio(
    job_id: str,
    payload: TtsResegmentRequest,
    request: Request,
) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    visual_status = visual_editor.status(job_id)
    if visual_status.get("task", {}).get("status") == "running" or visual_status.get("has_active_image_tasks"):
        raise HTTPException(status_code=409, detail="请等待当前重绘或重新渲染完成后再调整断句")
    try:
        tts_editor.resegment(
            job=job,
            user_id=user_id,
            start_index=payload.start_index,
            replace_count=payload.replace_count,
            parts=[part.model_dump() for part in payload.parts],
            sync_text=payload.sync_text,
            settings_override=payload.model_dump(
                exclude={"start_index", "replace_count", "parts", "sync_text"}, exclude_none=True
            ),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "message": "TTS boundary adjustment started"}


@app.post("/api/jobs/{job_id}/visual-editor/render")
def render_visual_editor_video(job_id: str, payload: VisualRenderRequest, request: Request) -> dict[str, Any]:
    job, user_id = _owned_completed_job(job_id, request)
    if tts_editor.status(job_id).get("status") == "running":
        raise HTTPException(status_code=409, detail="请等待单句重配音完成后再重新渲染")
    bgm_override: dict[str, Any] | None = None
    if payload.bgm_enabled is not None:
        resolved_tracks: list[dict[str, Any]] = []
        project_dir = visual_editor.output_dir(job_id, user_id)
        archived_root = (project_dir / "input" / "BGM").resolve()
        try:
            for item in payload.bgm_tracks:
                if item.asset_id:
                    source = user_upload_path(user_id, item.asset_id)
                elif item.archived_filename:
                    if Path(item.archived_filename).name != item.archived_filename:
                        raise ValueError("归档 BGM 文件名无效")
                    source = (archived_root / item.archived_filename).resolve()
                    if archived_root not in source.parents or not source.is_file():
                        raise FileNotFoundError("找不到项目归档的 BGM 文件")
                else:
                    raise ValueError("BGM 条目缺少音频文件")
                if source.suffix.lower() not in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}:
                    raise ValueError(f"BGM 只支持常规音频文件：{source.name}")
                resolved_tracks.append({
                    "path": str(source),
                    "volume_db": item.volume_db,
                    "duration_seconds": item.duration_seconds,
                })
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if payload.bgm_enabled and not resolved_tracks:
            raise HTTPException(status_code=400, detail="已开启 BGM，但没有可用的音乐文件")
        bgm_override = {
            "tracks": resolved_tracks,
            "fade_enabled": payload.bgm_fade_enabled,
            "fade_duration": payload.bgm_fade_duration,
        }
    presentation = {key: value for key, value in {'intro_video_id':payload.intro_video_id, 'outro_video_id':payload.outro_video_id, 'video_orientation': payload.video_orientation, 'subtitle_layouts': payload.subtitle_layouts, 'image_transition':payload.image_transition}.items() if value is not None}
    visual_editor.render_video(job=job, mode=payload.mode, bgm_override=bgm_override, presentation=presentation)
    return {"ok": True, "message": "module 5 render started"}


@app.post("/api/jobs/{job_id}/visual-editor/cancel")
def cancel_visual_editor_render(job_id: str, request: Request) -> dict[str, Any]:
    job, _user_id = _owned_completed_job(job_id, request)
    return visual_editor.cancel_render(job)


@app.post("/api/jobs/{job_id}/artifacts/{filename}/open-folder")
def open_artifact_folder(job_id: str, filename: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="artifact not found")
    path = (JOBS_DIR / job_id / "artifacts" / filename).resolve()
    expected_root = (JOBS_DIR / job_id / "artifacts").resolve()
    if expected_root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="artifact not found")
    if os.name != "nt":
        raise HTTPException(status_code=501, detail="打开文件夹功能目前只支持 Windows 便携版")
    try:
        _open_windows_explorer(path, select_file=True)
    except (OSError, FileNotFoundError) as exc:
        raise HTTPException(status_code=500, detail=f"无法打开资源管理器: {exc}") from exc
    return {"ok": True, "path": str(path.parent)}


@app.post("/api/editor/uploads")
async def upload_editor_asset(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    user = require_user(request)
    try:
        asset = await save_upload(int(user["id"]), file)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"asset": asset}


@app.get("/api/editor/uploads")
def get_editor_uploads(request: Request) -> dict[str, Any]:
    user = require_user(request)
    return {"assets": list_uploads(int(user["id"]))}


@app.post("/api/editor/reference-analysis/{filename}")
def analyze_reference_upload(filename: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    try:
        source = user_reference_image_path(int(user['id']), filename)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail='找不到当前用户的参考图') from exc
    from .reference_materials import analyze_reference
    try:
        return analyze_reference(source)
    except Exception as exc:
        raise HTTPException(status_code=422, detail='参考图自动分析未完成，当前语言模型可能不支持看图或暂时不可用；可手动填写用途后继续。') from exc


@app.get("/api/editor/uploads/{filename}")
def get_editor_upload(filename: str, request: Request) -> FileResponse:
    user = require_user(request)
    try:
        path = upload_path(int(user["id"]), filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="asset not found")
    return FileResponse(str(path), filename=path.name)


@app.post("/api/editor/jobs")
def create_editor_job(payload: EditRequest, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = edit_store.create(int(user["id"]), payload.model_dump())
    edit_store.run_async(job)
    return job.snapshot()


@app.get("/api/editor/jobs")
def list_editor_jobs(request: Request) -> dict[str, Any]:
    user = require_user(request)
    return {"jobs": edit_store.list_recent(int(user["id"]))}


@app.get("/api/editor/jobs/{job_id}")
def get_editor_job(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = edit_store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="editor job not found")
    return job.snapshot()


@app.get("/api/editor/jobs/{job_id}/assets")
def get_editor_job_assets(job_id: str, request: Request) -> dict[str, Any]:
    user = require_user(request)
    job = edit_store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="editor job not found")
    return {
        "assets": list_media_assets(
            user_id=int(user["id"]),
            editor_job_id=job_id,
        )
    }


@app.get("/api/editor/jobs/{job_id}/artifacts/{filename}")
def get_editor_artifact(job_id: str, filename: str, request: Request) -> FileResponse:
    user = require_user(request)
    job = edit_store.get(job_id)
    if not job or job.user_id != int(user["id"]):
        raise HTTPException(status_code=404, detail="artifact not found")
    try:
        path = render_artifact_path(int(user["id"]), job_id, filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="artifact not found")
    return FileResponse(str(path), filename=filename)
