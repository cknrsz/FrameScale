"""FrameScale 本地配置与默认参数。"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from framescale import version


def resolve_bundle_root() -> Path:
    """解析只读内置资源目录（PyInstaller 冻结态优先使用 _MEIPASS）。"""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resolve_app_root() -> Path:
    """解析可写应用根目录（配置、data/、output/ 所在位置）。"""
    env_root = os.environ.get("FRAMESCALE_APP_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidate: Path | None = None
        if exe_dir.name.lower() == "dist":
            candidate = exe_dir.parent
        elif exe_dir.parent.name.lower() == "dist":
            candidate = exe_dir.parent.parent
        if (
            candidate is not None
            and (candidate / "src" / "framescale" / "desktop.py").is_file()
            and (candidate / "src" / "framescale" / "config.py").is_file()
        ):
            return candidate
        return exe_dir
    return Path(__file__).resolve().parents[2]


BUNDLE_ROOT = resolve_bundle_root()
REPO_ROOT = resolve_app_root()
FRONTEND_DIR = BUNDLE_ROOT / "frontend"

FFMPEG_COMMAND = "ffmpeg"
FFPROBE_COMMAND = "ffprobe"
NVIDIA_SMI_COMMAND = "nvidia-smi"

REALCUGAN_MODEL = "models-se"  # 可选：models-nose、models-pro、models-se
REALCUGAN_MODELS = ("models-se", "models-pro", "models-nose")
BUILTIN_REALESRGAN_MODELS = ("realesr-animevideov3", "realesrgan-plus-anime", "realesrgan-plus")
BUILTIN_LIBPLACEBO_SHADERS = (
    "anime4k-v4-a",
    "anime4k-v4-a+a",
    "anime4k-v4-b",
    "anime4k-v4-b+b",
    "anime4k-v4-c",
    "anime4k-v4-c+a",
    "anime4k-v4.1-gan",
)
KNOWN_BUILTIN_MODELS = frozenset((*REALCUGAN_MODELS, *BUILTIN_REALESRGAN_MODELS, *BUILTIN_LIBPLACEBO_SHADERS))
SUPPORTED_ENGINES = ("realcugan", "realesrgan", "libplacebo")
ENGINE_ORDER: dict[str, int] = {"realcugan": 0, "realesrgan": 1, "libplacebo": 2}
_SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+:-]{0,127}$")


def is_valid_model_id(value: Any) -> bool:
    """校验模型/着色器 ID 是否安全（禁止空白、控制字符或路径穿越）。"""
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s or ".." in s or "/" in s or "\\" in s:
        return False
    return bool(_SAFE_MODEL_ID_RE.match(s))


def infer_engine_from_model_id(model_id: str, *, fallback: str = "realcugan") -> str:
    """根据模型/着色器 ID 推断默认所属引擎（目录扫描结果始终优先）。"""
    s = str(model_id or "").strip()
    low = s.lower()
    if s in REALCUGAN_MODELS:
        return "realcugan"
    if low.startswith("libplacebo:") or low.startswith("anime4k") or low.endswith(".glsl"):
        return "libplacebo"
    if low.startswith("realesrgan:") or low.startswith("realesrgan-") or low.startswith("realesr-"):
        return "realesrgan"
    return fallback
VIDEO_CODEC = "libx264"
DEFAULT_OUTPUT_FORMAT = "mp4"
SUPPORTED_OUTPUT_FORMATS = ("mp4", "mkv", "mov", "m4v")
DEFAULT_IMAGE_OUTPUT_FORMAT = "png"
SUPPORTED_IMAGE_OUTPUT_FORMATS = ("png", "jpg", "jpeg", "webp")
AFTER_COMPLETE_ACTIONS = ("none", "exit", "sleep", "shutdown")
DEFAULT_LANGUAGE = "zh-CN"
SUPPORTED_LANGUAGES = ("zh-CN", "zh-TW", "en", "ja", "ko", "ru", "es", "de", "fr")


def normalize_language(value: Any, *, fallback: str = DEFAULT_LANGUAGE) -> str:
    """规范化界面语言代码；缺失或不受支持时回退至默认语言。"""
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned in SUPPORTED_LANGUAGES:
            return cleaned
    return fallback
PIXEL_FORMAT = "yuv420p"
CRF = 18
X264_PRESET = "slow"
NVENC_CQ = 20
NVENC_PRESET = "p7"

SUPPORTED_VIDEO_EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".mov",
    ".m4v",
    ".avi",
    ".webm",
    ".ts",
}

SUPPORTED_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}

SUPPORTED_MEDIA_EXTENSIONS = SUPPORTED_VIDEO_EXTENSIONS | SUPPORTED_IMAGE_EXTENSIONS

# Video2X 6.4.0 在部分 MP4 输入上配合 B 帧会产生 PTS < DTS，导致封装失败。
# 默认关闭 B 帧以保证 MP4/MKV 都能稳定输出。
MAX_B_FRAMES = 0
REFERENCE_FRAMES = 4

DEFAULT_CONFIG_FILENAME = "framescale.config.json"


def _candidate_video2x_paths(repo_root: Path) -> list[Path]:
    candidates: list[Path] = []
    if os.name == "nt":
        candidates.append(repo_root / "tools" / "video2x" / "video2x.exe")
    else:
        candidates.append(repo_root / "tools" / "video2x" / "video2x")
    if on_path := shutil.which("video2x"):
        candidates.append(Path(on_path))
    if os.name == "nt":
        candidates.extend([
            Path(r"E:\Video2X Qt6\video2x.exe"),
            Path(r"C:\Program Files\Video2X\video2x.exe"),
            Path(r"C:\Program Files\Video2X Qt6\video2x.exe"),
        ])
    else:
        candidates.extend([
            Path("/content/video2x-runtime/video2x-6.4.0/usr/bin/video2x"),
            Path("/usr/local/bin/video2x"),
        ])
    return candidates


def discover_video2x(explicit: str | Path | None = None, repo_root: Path | None = None) -> Path | None:
    """探测本地 Video2X 可执行文件路径（优先级：显式参数 > VIDEO2X_BIN > 内置 tools/video2x > PATH/系统路径）。"""
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None
    env_bin = os.environ.get("VIDEO2X_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        return candidate if candidate.is_file() else None
    root = REPO_ROOT if repo_root is None else Path(repo_root)
    for candidate in _candidate_video2x_paths(root):
        if candidate.is_file():
            return candidate
    return None


def infer_models_dir(video2x_bin: Path | None, explicit: str | Path | None = None) -> Path | None:
    """根据显式配置或 Video2X 安装目录推断模型权重根目录。"""
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_dir() else None
    env_dir = os.environ.get("VIDEO2X_MODELS_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir).expanduser()
        return candidate if candidate.is_dir() else None
    if video2x_bin is None:
        return None
    for candidate in (
        video2x_bin.parent / "models",
        video2x_bin.parent.parent / "share" / "video2x" / "models",
    ):
        if candidate.is_dir():
            return candidate
    return None


def resolve_tool(command_name: str, env_key: str) -> str:
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        return env_val
    return command_name


def _discover_bundled_media_tool(
    command_name: str,
    env_key: str,
    explicit: str | None = None,
    repo_root: Path | None = None,
) -> str:
    """解析 ffmpeg/ffprobe 路径（优先级：环境变量 > 显式自定义路径 > 内置 tools/ffmpeg > 系统 PATH）。"""
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        return env_val
    cleaned = str(explicit or "").strip()
    default_names = {command_name.lower(), f"{command_name.lower()}.exe"}
    if cleaned and cleaned.lower() not in default_names:
        return cleaned
    root = REPO_ROOT if repo_root is None else Path(repo_root)
    exe_name = f"{command_name}.exe" if os.name == "nt" else command_name
    for candidate in (
        root / "tools" / "ffmpeg" / exe_name,
        root / "tools" / "ffmpeg" / "bin" / exe_name,
    ):
        if candidate.is_file():
            return str(candidate)
    return cleaned or command_name


def discover_ffmpeg(explicit: str | None = None, repo_root: Path | None = None) -> str:
    """探测本地 FFmpeg 可执行文件路径。"""
    return _discover_bundled_media_tool(FFMPEG_COMMAND, "FFMPEG_BIN", explicit=explicit, repo_root=repo_root)


def discover_ffprobe(explicit: str | None = None, repo_root: Path | None = None) -> str:
    """探测本地 FFprobe 可执行文件路径。"""
    return _discover_bundled_media_tool(FFPROBE_COMMAND, "FFPROBE_BIN", explicit=explicit, repo_root=repo_root)


@dataclass
class AppConfig:
    """本地后端全局配置（支持环境变量与 JSON 文件覆盖）。"""

    # 路径配置
    data_dir: str = str(REPO_ROOT / "data")
    temp_dir: str | None = None  # 重型临时目录（CFR/缓存/断点）；None 时默认 data_dir/temp
    output_dir: str = str(REPO_ROOT / "output")
    ffmpeg_bin: str = FFMPEG_COMMAND
    ffprobe_bin: str = FFPROBE_COMMAND
    nvidia_smi_bin: str = NVIDIA_SMI_COMMAND
    video2x_bin: str | None = None
    video2x_models_dir: str | None = None

    # 安全与本地资源控制
    delete_source: bool = False  # 本地模式严禁默认删除用户原视频
    reserve_gib: float = 2.0
    max_frame_cache_gib: float = 4.0
    frame_image_lru_size: int = 512  # 保留以兼容旧配置（实际主控策略为 frame_image_lru_max_mib）
    frame_image_lru_max_mib: int = 200  # 帧图 LRU 内存字节预算上限（MiB）
    preview_decoder_idle_s: float = 120.0  # 常驻预览解码器空闲回收超时（秒）
    preview_decoder_max_open: int = 4  # 最多同时打开的常驻预览解码器句柄数

    # GPU / 传输配置
    min_free_vram_mib: int = 1536
    strict_vram_check: bool = False
    transport_mode: str = "auto"  # "auto" | "pipe" | "chunked"
    chunk_frames: int = 64
    checkpoint_enabled: bool = True
    stream_queue_frames: int = 8
    stream_queue_max_mib: int = 256  # >0 时按预算与系统可用内存自适应换算队列帧数；<=0 回退 stream_queue_frames
    direct_detect_queue_max_mib: int = 4096  # direct_3stage 前端解码/判重缓冲队列预算（MiB）；<=0 回退到与超分队列相同容量

    # 工作流模式："two_stage"（先预分析确认，再两阶段并行）| "direct_3stage"（免确认三异步直跑）
    workflow_mode: str = "two_stage"

    # 判重默认参数
    strategy: str = "reuse"  # "off" | "reuse"（旧值 "dual_rep" / "adjacent" 自动迁移为 "reuse"）
    strictness: int = 30  # 0 (最严) .. 100 (最宽), 默认 30
    slow_ratio: float = 0.5  # 上下帧缓动系数 k: 0.1 (最严) .. 1.0 (最宽), 默认 0.5

    # 倍率与 Real-CUGAN 参数
    scale_mode: str = "2"  # "2" | "3" | "4"（兼容旧值 "auto"）
    model: str = REALCUGAN_MODEL
    noise: int = -1
    realcugan_threads: int = 1
    syncgap: int = 3
    device: int | None = None

    # 编码默认参数
    output_format: str = DEFAULT_OUTPUT_FORMAT  # "mp4" | "mkv" | "mov" | "m4v"
    encoder_codec: str = VIDEO_CODEC  # "libx264" | "h264_nvenc"
    crf: int = CRF
    x264_preset: str = X264_PRESET
    nvenc_cq: int = NVENC_CQ
    nvenc_preset: str = NVENC_PRESET
    max_b_frames: int = MAX_B_FRAMES
    reference_frames: int = REFERENCE_FRAMES
    gop_seconds: int = 2
    encoder_threads: int | None = None

    # 本地 API 服务配置
    host: str = "127.0.0.1"
    port: int = 8765

    # 全局界面与系统电源行为配置（不进入 analysis_spec 或断点 run_key）
    prevent_sleep: bool = False
    after_complete_action: str = "none"  # "none" | "exit" | "sleep" | "shutdown"
    language: str = "zh-CN"
    skipped_update_version: str | None = None

    def __post_init__(self) -> None:
        self.apply_env_overrides()
        if self.strategy in {"adjacent", "dual_rep"}:
            self.strategy = "reuse"
        if isinstance(self.output_format, str):
            self.output_format = self.output_format.strip().lower().lstrip(".")
        if isinstance(self.device, str):
            raw_dev = self.device.strip().lower()
            if raw_dev in {"", "auto"}:
                self.device = None
        if isinstance(self.temp_dir, str):
            cleaned_tmp = self.temp_dir.strip()
            self.temp_dir = cleaned_tmp or None
        self.validate()

    def apply_env_overrides(self) -> None:
        self.ffmpeg_bin = discover_ffmpeg(self.ffmpeg_bin)
        self.ffprobe_bin = discover_ffprobe(self.ffprobe_bin)
        self.nvidia_smi_bin = resolve_tool(self.nvidia_smi_bin, "NVIDIA_SMI_BIN")
        if env_data := os.environ.get("FRAMESCALE_DATA_DIR", "").strip():
            self.data_dir = env_data
        if env_temp := os.environ.get("FRAMESCALE_TEMP_DIR", "").strip():
            self.temp_dir = env_temp
        if env_out := os.environ.get("FRAMESCALE_OUTPUT_DIR", "").strip():
            self.output_dir = env_out
        if env_v2x := os.environ.get("VIDEO2X_BIN", "").strip():
            self.video2x_bin = env_v2x
        if env_models := os.environ.get("VIDEO2X_MODELS_DIR", "").strip():
            self.video2x_models_dir = env_models
        if env_queue_mib := os.environ.get("FRAMESCALE_STREAM_QUEUE_MAX_MIB", "").strip():
            try:
                self.stream_queue_max_mib = int(env_queue_mib)
            except ValueError as exc:
                raise ValueError(
                    f"FRAMESCALE_STREAM_QUEUE_MAX_MIB 必须为整数，收到：{env_queue_mib!r}"
                ) from exc
        if env_detect_mib := os.environ.get("FRAMESCALE_DIRECT_DETECT_QUEUE_MAX_MIB", "").strip():
            try:
                self.direct_detect_queue_max_mib = int(env_detect_mib)
            except ValueError as exc:
                raise ValueError(
                    f"FRAMESCALE_DIRECT_DETECT_QUEUE_MAX_MIB 必须为整数，收到：{env_detect_mib!r}"
                ) from exc

    def validate(self) -> None:
        if self.workflow_mode not in {"two_stage", "direct_3stage"}:
            raise ValueError(f"workflow_mode 必须为 two_stage 或 direct_3stage，收到：{self.workflow_mode!r}")
        if self.strategy not in {"off", "reuse"}:
            raise ValueError(f"不支持的判重策略：{self.strategy}")
        if not isinstance(self.strictness, int) or isinstance(self.strictness, bool) or not 0 <= self.strictness <= 100:
            raise ValueError(f"strictness 必须为 0..100 的整数，收到：{self.strictness!r}")
        if (
            isinstance(self.slow_ratio, bool)
            or not isinstance(self.slow_ratio, (int, float))
            or not math.isfinite(float(self.slow_ratio))
            or not (0.1 <= float(self.slow_ratio) <= 1.0)
        ):
            raise ValueError(f"slow_ratio 必须为 0.1..1.0 的数值，收到：{self.slow_ratio!r}")
        self.slow_ratio = round(float(self.slow_ratio), 6)
        if self.scale_mode not in {"auto", "2", "3", "4"}:
            raise ValueError(f"scale_mode 必须为 auto/2/3/4，收到：{self.scale_mode!r}")
        if self.transport_mode not in {"auto", "chunked", "pipe"}:
            raise ValueError(f"transport_mode 必须为 auto、chunked 或 pipe，收到：{self.transport_mode!r}")
        if self.chunk_frames < 1:
            raise ValueError("chunk_frames 必须 >= 1")
        if self.stream_queue_frames < 1:
            raise ValueError("stream_queue_frames 必须 >= 1")
        if isinstance(self.stream_queue_max_mib, bool) or not isinstance(self.stream_queue_max_mib, int):
            raise ValueError(f"stream_queue_max_mib 必须为整数，收到：{self.stream_queue_max_mib!r}")
        if isinstance(self.direct_detect_queue_max_mib, bool) or not isinstance(
            self.direct_detect_queue_max_mib, int
        ):
            raise ValueError(
                f"direct_detect_queue_max_mib 必须为整数，收到：{self.direct_detect_queue_max_mib!r}"
            )
        if self.gop_seconds < 1:
            raise ValueError("gop_seconds 必须 >= 1")
        if self.max_frame_cache_gib < 0:
            raise ValueError("max_frame_cache_gib 不能为负数")
        if self.frame_image_lru_max_mib < 0:
            raise ValueError("frame_image_lru_max_mib 不能为负数")
        if self.preview_decoder_idle_s < 0:
            raise ValueError("preview_decoder_idle_s 不能为负数")
        if self.preview_decoder_max_open < 1:
            raise ValueError("preview_decoder_max_open 必须 >= 1")
        if self.reserve_gib < 0:
            raise ValueError("reserve_gib 不能为负数")
        if self.min_free_vram_mib < 0:
            raise ValueError("min_free_vram_mib 不能为负数")
        if self.output_format not in SUPPORTED_OUTPUT_FORMATS:
            raise ValueError(f"不支持的输出视频格式：{self.output_format}")
        if self.encoder_codec not in {"libx264", "h264_nvenc"}:
            raise ValueError(f"不支持的编码器：{self.encoder_codec}")
        if not is_valid_model_id(self.model):
            raise ValueError(f"不支持或非法的模型标识：{self.model!r}")
        self.model = self.model.strip()
        if not -1 <= self.noise <= 3:
            raise ValueError("noise 必须位于 -1..3")
        if self.realcugan_threads < 1:
            raise ValueError("realcugan_threads 必须 >= 1")
        if not 0 <= self.syncgap <= 3:
            raise ValueError("syncgap 必须位于 0..3")
        if self.device is not None:
            if isinstance(self.device, bool) or not isinstance(self.device, int) or self.device < 0:
                raise ValueError(f"device 必须为非负整数、'auto' 或 null，收到：{self.device!r}")
        if not isinstance(self.prevent_sleep, bool):
            raise ValueError(f"prevent_sleep 必须为布尔值，收到：{self.prevent_sleep!r}")
        if self.after_complete_action not in AFTER_COMPLETE_ACTIONS:
            raise ValueError(
                f"after_complete_action 必须为 none/exit/sleep/shutdown，收到：{self.after_complete_action!r}"
            )
        if not isinstance(self.language, str) or self.language not in SUPPORTED_LANGUAGES:
            raise ValueError(f"不支持的语言：{self.language!r}")
        if self.skipped_update_version is not None:
            self.skipped_update_version = version.normalize_version(self.skipped_update_version)

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser().resolve()

    @property
    def default_temp_dir(self) -> Path:
        return self.data_path / "temp"

    @property
    def temp_path(self) -> Path:
        if self.temp_dir:
            return Path(self.temp_dir).expanduser().resolve()
        return self.default_temp_dir

    @property
    def temp_tasks_path(self) -> Path:
        return self.temp_path / "tasks"

    @property
    def temp_runtime_path(self) -> Path:
        return self.temp_path / "runtime"

    @property
    def output_path(self) -> Path:
        return Path(self.output_dir).expanduser().resolve()

    @property
    def tasks_path(self) -> Path:
        return self.data_path / "tasks"

    @property
    def runtime_path(self) -> Path:
        return self.data_path / "runtime"

    @property
    def logs_path(self) -> Path:
        return self.data_path / "logs"

    def resolved_video2x_bin(self) -> Path | None:
        return discover_video2x(self.video2x_bin)

    def resolved_models_dir(self) -> Path | None:
        v2x = self.resolved_video2x_bin()
        return infer_models_dir(v2x, self.video2x_models_dir)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AppConfig:
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in valid_fields}
        return cls(**filtered)


def load_app_config(config_path: Path | None = None) -> AppConfig:
    """加载配置文件；若不存在则返回带环境变量覆盖的默认配置。"""
    path = config_path or (REPO_ROOT / DEFAULT_CONFIG_FILENAME)
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"配置文件格式无效：{path}")
        if "language" in data:
            data = {**data, "language": normalize_language(data.get("language"))}
        if "skipped_update_version" in data:
            raw_skip = data.get("skipped_update_version")
            try:
                norm_skip = version.normalize_version(raw_skip) if isinstance(raw_skip, str) else None
            except ValueError:
                norm_skip = None
            data = {**data, "skipped_update_version": norm_skip}
        return AppConfig.from_dict(data)
    return AppConfig()


def save_app_config(cfg: AppConfig, config_path: Path | None = None) -> Path:
    """原子保存配置到 JSON 文件（显式 UTF-8）。"""
    path = config_path or (REPO_ROOT / DEFAULT_CONFIG_FILENAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path
