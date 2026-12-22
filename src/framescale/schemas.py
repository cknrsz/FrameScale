"""前端与本地 HTTP API 契约的 Pydantic v2 数据模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from framescale import config
from framescale import version


def _migrate_legacy_strategy(value: Any) -> Any:
    if isinstance(value, str) and value.strip() in {"adjacent", "dual_rep"}:
        return "reuse"
    return value


def _validate_model_id(value: Any) -> Any:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"model 必须为字符串，收到：{value!r}")
    s = value.strip()
    if not config.is_valid_model_id(s):
        raise ValueError(f"不支持或非法的模型标识：{value!r}")
    return s


class GlobalConfigModel(BaseModel):
    data_dir: str
    temp_dir: str | None = None
    default_temp_dir: str | None = None
    output_dir: str
    ffmpeg_bin: str
    ffprobe_bin: str
    nvidia_smi_bin: str
    video2x_bin: str | None = None
    video2x_models_dir: str | None = None
    delete_source: bool = False
    reserve_gib: float = 1.0
    max_frame_cache_gib: float = 4.0
    frame_image_lru_size: int = 512
    frame_image_lru_max_mib: int = 200
    preview_decoder_idle_s: float = 120.0
    preview_decoder_max_open: int = 4
    min_free_vram_mib: int = 1536
    strict_vram_check: bool = False
    transport_mode: Literal["auto", "chunked", "pipe"] = "auto"
    chunk_frames: int = Field(default=64, ge=1)
    checkpoint_enabled: bool = True
    stream_queue_frames: int = Field(default=8, ge=1)
    stream_queue_max_mib: int = 256
    direct_detect_queue_max_mib: int = 4096
    workflow_mode: Literal["two_stage", "direct_3stage"] = "two_stage"
    strategy: Literal["off", "reuse"] = "reuse"

    @field_validator("strategy", mode="before")
    @classmethod
    def _norm_strategy(cls, v: Any) -> Any:
        return _migrate_legacy_strategy(v)
    strictness: int = Field(default=30, ge=0, le=100)
    slow_ratio: float = Field(default=0.5, ge=0.1, le=1.0)
    scale_mode: Literal["auto", "2", "3", "4"] = "2"
    model: str = config.REALCUGAN_MODEL

    @field_validator("model", mode="before")
    @classmethod
    def _norm_model_global(cls, v: Any) -> Any:
        return _validate_model_id(v)
    noise: int = Field(default=-1, ge=-1, le=3)
    realcugan_threads: int = Field(default=1, ge=1)
    syncgap: int = Field(default=3, ge=0, le=3)
    device: int | Literal["auto"] | None = None
    output_format: Literal["mp4", "mkv", "mov", "m4v"] = "mp4"
    encoder_codec: Literal["libx264", "h264_nvenc"] = "libx264"
    crf: int = Field(default=18, ge=0, le=51)
    x264_preset: str = "slow"
    nvenc_cq: int = Field(default=20, ge=1, le=51)
    nvenc_preset: str = "p7"
    gop_seconds: int = Field(default=2, ge=1)
    encoder_threads: int | None = Field(default=None, ge=1)
    prevent_sleep: bool = False
    after_complete_action: Literal["none", "exit", "sleep", "shutdown"] = "none"
    language: str = "zh-CN"
    skipped_update_version: str | None = None


class GlobalConfigPatch(BaseModel):
    temp_dir: str | None = None
    output_dir: str | None = None
    video2x_bin: str | None = None
    video2x_models_dir: str | None = None
    max_frame_cache_gib: float | None = Field(default=None, ge=0.0)
    frame_image_lru_max_mib: int | None = Field(default=None, ge=0)
    preview_decoder_idle_s: float | None = Field(default=None, ge=0.0)
    preview_decoder_max_open: int | None = Field(default=None, ge=1)
    min_free_vram_mib: int | None = Field(default=None, ge=0)
    strict_vram_check: bool | None = None
    transport_mode: Literal["auto", "chunked", "pipe"] | None = None
    chunk_frames: int | None = Field(default=None, ge=1)
    checkpoint_enabled: bool | None = None
    stream_queue_frames: int | None = Field(default=None, ge=1)
    stream_queue_max_mib: int | None = None
    direct_detect_queue_max_mib: int | None = None
    workflow_mode: Literal["two_stage", "direct_3stage"] | None = None
    strategy: Literal["off", "reuse"] | None = None

    @field_validator("strategy", mode="before")
    @classmethod
    def _norm_strategy(cls, v: Any) -> Any:
        return _migrate_legacy_strategy(v)
    strictness: int | None = Field(default=None, ge=0, le=100)
    slow_ratio: float | None = Field(default=None, ge=0.1, le=1.0)
    scale_mode: Literal["auto", "2", "3", "4"] | None = None
    model: str | None = None

    @field_validator("model", mode="before")
    @classmethod
    def _norm_model_patch(cls, v: Any) -> Any:
        return _validate_model_id(v)
    noise: int | None = Field(default=None, ge=-1, le=3)
    realcugan_threads: int | None = Field(default=None, ge=1)
    syncgap: int | None = Field(default=None, ge=0, le=3)
    device: int | Literal["auto"] | None = None

    @field_validator("device", mode="before")
    @classmethod
    def _norm_device(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("device 不能为布尔值")
        if isinstance(v, str):
            s = v.strip().lower()
            if s in {"", "auto"}:
                return "auto"
            raise ValueError(f"device 必须为非负整数、'auto' 或 null，收到：{v!r}")
        if isinstance(v, int):
            if v < 0:
                raise ValueError(f"device 必须为 >= 0 的整数，收到：{v!r}")
            return v
        raise ValueError(f"device 必须为非负整数、'auto' 或 null，收到：{v!r}")

    output_format: Literal["mp4", "mkv", "mov", "m4v", "png", "jpg", "jpeg", "webp"] | None = None
    encoder_codec: Literal["libx264", "h264_nvenc"] | None = None
    crf: int | None = Field(default=None, ge=0, le=51)
    x264_preset: str | None = None
    nvenc_cq: int | None = Field(default=None, ge=1, le=51)
    nvenc_preset: str | None = None
    gop_seconds: int | None = Field(default=None, ge=1)
    encoder_threads: int | None = Field(default=None, ge=1)
    prevent_sleep: bool | None = None
    after_complete_action: Literal["none", "exit", "sleep", "shutdown"] | None = None
    language: str | None = None
    skipped_update_version: str | None = None

    @field_validator("skipped_update_version", mode="before")
    @classmethod
    def _norm_skipped_update_version(cls, v: Any) -> Any:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError(f"skipped_update_version 必须为字符串或 null，收到：{v!r}")
        return version.normalize_version(v)


class AddVideosRequest(BaseModel):
    paths: list[str] = Field(..., min_length=1, description="本地视频文件或目录路径列表")
    recursive: bool = False
    overrides: VideoConfigPatch | None = None
    per_path_overrides: dict[str, VideoConfigPatch] | None = Field(
        default=None,
        description="按输入路径单独指定的预设覆写（优先级高于 overrides）",
    )


class ProbeVideosRequest(BaseModel):
    paths: list[str] = Field(..., min_length=1, description="待轻量探测的本地视频文件路径列表")


class ProbeVideoItem(BaseModel):
    path: str
    name: str
    ok: bool = True
    is_dir: bool = False
    media_type: Literal["video", "image"] = "video"
    duration: float | None = None
    fps: str | None = None
    width: int | None = None
    height: int | None = None
    default_scale: int | None = None
    error: str | None = None


class ProbeVideosResponse(BaseModel):
    items: list[ProbeVideoItem]


class VideoConfigPatch(BaseModel):
    workflow_mode: Literal["two_stage", "direct_3stage"] | None = None
    strategy: Literal["off", "reuse"] | None = None

    @field_validator("strategy", mode="before")
    @classmethod
    def _norm_strategy(cls, v: Any) -> Any:
        return _migrate_legacy_strategy(v)
    strictness: int | None = Field(default=None, ge=0, le=100)
    slow_ratio: float | None = Field(default=None, ge=0.1, le=1.0)
    block_mae_threshold: float | None = Field(default=None, ge=0.0)
    scale_mode: Literal["auto", "2", "3", "4"] | None = None
    model: str | None = None

    @field_validator("model", mode="before")
    @classmethod
    def _norm_model_video_patch(cls, v: Any) -> Any:
        return _validate_model_id(v)
    noise: int | None = Field(default=None, ge=-1, le=3)
    output_format: Literal["mp4", "mkv", "mov", "m4v", "png", "jpg", "jpeg", "webp"] | None = None
    encoder_codec: Literal["libx264", "h264_nvenc"] | None = None
    crf: int | None = Field(default=None, ge=0, le=51)
    nvenc_cq: int | None = Field(default=None, ge=1, le=51)
    preset: str | None = None


class RecalculateRequest(BaseModel):
    strategy: Literal["off", "reuse"] | None = None

    @field_validator("strategy", mode="before")
    @classmethod
    def _norm_strategy(cls, v: Any) -> Any:
        return _migrate_legacy_strategy(v)
    strictness: int | None = Field(default=None, ge=0, le=100)
    slow_ratio: float | None = Field(default=None, ge=0.1, le=1.0)
    block_mae_threshold: float | None = Field(default=None, ge=0.0)
    revision: int | None = Field(default=None, ge=1)


class RecalculatePreviewResponse(BaseModel):
    video_id: str
    strategy: str
    strictness: int | None = None
    slow_ratio: float | None = None
    thresholds: dict[str, float]
    total_frames: int
    infer_frames: int
    reuse_frames: int
    exact_frames: int
    approximate_frames: int
    reuse_rate: float


class VideoItemResponse(BaseModel):
    video_id: str
    name: str
    path: str
    media_type: Literal["video", "image"] = "video"
    size_bytes: int
    width: int
    height: int
    fps: str
    frames: int
    duration_s: float
    default_scale: int
    effective_scale: int
    status: str
    confirmed: bool
    revision: int
    workflow_mode: str = "two_stage"
    strategy: str
    strictness: int | None = None
    slow_ratio: float | None = None
    reuse_rate: float | None = None
    infer_frames: int | None = None
    reuse_frames: int | None = None
    thumbnail_url: str
    thumb_ready: bool = True
    probed: bool = True
    output_path: str | None = None
    error: str | None = None
    error_reason: str | None = None
    error_reason_key: str | None = None
    error_reason_params: dict[str, Any] | None = None
    error_stage: str | None = None
    error_stage_key: str | None = None
    error_detail: str | None = None
    committed_frames: int | None = None
    committed_gops: int | None = None
    resume_from_frame: int | None = None
    resumable: bool = False
    paused_stage: Literal["analyze", "execute"] | None = None
    analysis_committed_frames: int | None = None
    analysis_resumable: bool = False
    analysis_checkpoint_bytes: int | None = None
    active_transport: str | None = None
    checkpoint_bytes: int | None = None
    yielding: bool = False
    progress: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)


class AddVideosResponse(BaseModel):
    added: list[VideoItemResponse]
    skipped: list[dict[str, str]]


class VsPrevSeries(BaseModel):
    block_mae: list[float]
    score: list[float]
    exact: list[bool]


class AnalysisStats(BaseModel):
    total_frames: int
    infer_frames: int
    reuse_frames: int
    exact_frames: int
    approximate_frames: int
    reuse_rate: float
    manual_override_frames: int = 0


class AnalysisResponse(BaseModel):
    video_id: str
    revision: int
    analysis_id: str
    strategy: str
    strictness: int | None = None
    slow_ratio: float | None = None
    thresholds: dict[str, float]
    stats: AnalysisStats
    cached_frames_available: bool
    manual_override_frames: int = 0
    manual_overrides: list[int] | None = None
    reps: list[int]
    decisions: list[int]
    vs_prev: VsPrevSeries


class FrameOverrideOperation(BaseModel):
    start: int = Field(..., ge=0)
    end: int = Field(..., ge=0)
    action: Literal["infer", "reuse", "clear"]


class AnalysisOverridesRequest(BaseModel):
    operations: list[FrameOverrideOperation] = Field(default_factory=list)
    reset: bool = False
    replace_all: bool = False


class FramePrefetchRequest(BaseModel):
    indices: list[int] = Field(..., min_length=1, max_length=64)
    format: Literal["jpeg", "jpg", "png", "webp"] = "jpeg"
    max_width: int | None = Field(default=None, ge=64, le=4096)
    quality: int = Field(default=82, ge=30, le=98)


class FramePrefetchResponse(BaseModel):
    queued: int
    already_cached: int


class FrameMetricsResponse(BaseModel):
    index: int
    rep_index: int
    decision: Literal["infer", "reuse"]
    manual_override: Literal["infer", "reuse"] | None = None
    prev_exact: bool = False
    vs_prev_block_mae: float | None = None
    vs_prev_score: float | None = None
    vs_next_block_mae: float | None = None
    vs_next_score: float | None = None
    min_adjacent_block_mae: float | None = None
    min_adjacent_score: float | None = None


class ConfirmResponse(BaseModel):
    video_id: str
    confirmed: bool
    analysis_id: str
    plan_path: str
    mapping_sha256: str


class StartResponse(BaseModel):
    started_ids: list[str]
    started_exec_ids: list[str] = Field(default_factory=list)
    started_analyze_ids: list[str] = Field(default_factory=list)
    message: str


class QueueReorderRequest(BaseModel):
    video_ids: list[str] = Field(..., description="新的队列视频 ID 顺序")


class QueueReorderResponse(BaseModel):
    video_ids: list[str]
    preempted_ids: list[str] = Field(default_factory=list)
    preempted_exec_ids: list[str] = Field(default_factory=list)
    preempted_analyze_ids: list[str] = Field(default_factory=list)


class StatusResponse(BaseModel):
    video_id: str
    status: str
    confirmed: bool
    removed: bool = False
    workflow_mode: str = "two_stage"
    committed_frames: int | None = None
    committed_gops: int | None = None
    resume_from_frame: int | None = None
    resumable: bool = False
    paused_stage: Literal["analyze", "execute"] | None = None
    analysis_committed_frames: int | None = None
    analysis_resumable: bool = False
    analysis_checkpoint_bytes: int | None = None
    active_transport: str | None = None
    checkpoint_bytes: int | None = None
    yielding: bool = False
    progress: dict[str, Any] = Field(default_factory=dict)
    output_path: str | None = None
    error: str | None = None
    error_reason: str | None = None
    error_reason_key: str | None = None
    error_reason_params: dict[str, Any] | None = None
    error_stage: str | None = None
    error_stage_key: str | None = None
    error_detail: str | None = None


class SystemCheckResponse(BaseModel):
    ok: bool
    app_version: str = Field(default_factory=version.get_current_version)
    python: str
    platform: str
    ffmpeg: dict[str, Any]
    ffprobe: dict[str, Any]
    encoders: dict[str, Any]
    gpus: list[dict[str, Any]]
    vulkan_devices: list[dict[str, Any]] = Field(default_factory=list)
    selected_device: dict[str, Any] | None = None
    nvenc_available: bool = False
    device_warning: str | None = None
    video2x: dict[str, Any]
    models: dict[str, Any] = Field(default_factory=dict)
    model_groups: list[dict[str, Any]] = Field(default_factory=list)
    config_exists: bool = False


class ActivityLogEntry(BaseModel):
    id: int
    ts: str
    level: Literal["info", "warn", "error"]
    kind: str | None = None
    stage: str | None = None
    stage_key: str | None = None
    video_id: str | None = None
    video_name: str | None = None
    message: str
    message_key: str | None = None
    message_params: dict[str, Any] | None = None
    reason: str | None = None
    reason_key: str | None = None
    reason_params: dict[str, Any] | None = None
    detail: str | None = None


class ActivityLogsResponse(BaseModel):
    items: list[ActivityLogEntry]
    log_dir: str
    total: int


class ClearLogsResponse(BaseModel):
    cleared: bool
    count: int
    log_dir: str


class AfterCompleteActionRequest(BaseModel):
    action: Literal["exit", "sleep", "shutdown"]
    token: int | None = None


class UpdateCheckRequest(BaseModel):
    mode: Literal["auto", "manual"] = "manual"
    manifest_url: str | None = None


class UpdateStartRequest(BaseModel):
    manifest_url: str | None = None
