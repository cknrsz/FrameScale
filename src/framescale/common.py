"""跨平台基础异常、子进程封装、哈希校验与原子文件工具。"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
import uuid
from collections import deque
from contextlib import contextmanager
from pathlib import Path

from framescale import config

LOG = logging.getLogger("framescale")

# Windows 下启动控制台子进程时不弹出黑色终端窗口
SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class MediaError(RuntimeError):
    """单个输入、分析缓存、检查点或媒体输出无法安全处理。"""


class VfrMediaError(MediaError):
    """检测到可变帧率（VFR）或非恒定时间戳视频，可通过内置转换器转为 CFR。"""


class DiskSpaceError(MediaError):
    """磁盘可用空间跌破安全水位线或写入触发 ENOSPC，应保留断点并熔断队列。"""

    def __init__(
        self,
        message: str,
        *,
        free_bytes: int | None = None,
        required_bytes: int | None = None,
        target_path: str | None = None,
        progress_saved: bool = False,
    ) -> None:
        super().__init__(message)
        self.free_bytes = free_bytes
        self.required_bytes = required_bytes
        self.target_path = target_path
        self.progress_saved = progress_saved


DEFAULT_DISK_SAFETY_FLOOR_BYTES = 2 * 1024**3  # 2 GiB 安全水位线


class EnvironmentError(RuntimeError):
    """GPU、模型或关键依赖出现全局环境错误。"""


class CancelledError(RuntimeError):
    """任务或计算被显式取消。"""


class PausedError(RuntimeError):
    """任务被用户主动暂停，保留本地检查点以便后续续跑。"""


@contextmanager
def phase(name: str):
    start = time.monotonic()
    LOG.info("%s 开始", name)
    try:
        yield
    except BaseException as exc:
        if not hasattr(exc, "stage"):
            exc.stage = name
        LOG.exception("%s 失败 %.3fs", name, time.monotonic() - start)
        raise
    else:
        LOG.info("%s 完成 %.3fs", name, time.monotonic() - start)


def _is_ffmpeg_family(exe: str) -> bool:
    stem = Path(exe).stem.lower()
    return stem in {"ffmpeg", "ffprobe"}


def command(args, *, error=MediaError, **kwargs):
    args = list(map(str, args))
    LOG.debug("%s", shlex.join(args))
    if os.name == "nt" and "creationflags" not in kwargs:
        kwargs["creationflags"] = SUBPROCESS_FLAGS
    try:
        result = subprocess.run(args, capture_output=True, check=False, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EnvironmentError(f"命令启动或执行失败：{args[0]}：{exc}") from exc
    if result.returncode or (_is_ffmpeg_family(args[0]) and result.stderr):
        message = (result.stdout + result.stderr).decode("utf-8", "replace")
        LOG.error("%s (exit=%s)\n%s", shlex.join(args), result.returncode, message)
        failure = error(message.strip()[-6000:] or f"命令失败：{args[0]}")
        failure.exit_code = result.returncode
        raise failure
    return result.stdout


def canonical(data) -> bytes:
    return json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def identity(data) -> str:
    return hashlib.sha256(canonical(data)).hexdigest()


FAST_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MiB


def sha256(path: Path) -> str:
    with phase(f"SHA-256 {path.name}"), path.open("rb") as file:
        digest = hashlib.sha256()
        while chunk := file.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def fast_file_hash(path: Path, *, chunk_size: int = FAST_HASH_CHUNK_BYTES) -> str:
    """基于文件大小与头/中/尾固定块抽样计算快速文件指纹（返回 SHA-256 十六进制摘要）。"""
    with phase(f"快速指纹 {path.name}"), path.open("rb") as file:
        size = path.stat().st_size
        digest = hashlib.sha256()
        digest.update(f"fast-v1:{size}:".encode("ascii"))
        if size <= chunk_size * 3:
            while chunk := file.read(chunk_size):
                digest.update(chunk)
        else:
            digest.update(file.read(chunk_size))
            mid = max(0, (size - chunk_size) // 2)
            file.seek(mid)
            digest.update(file.read(chunk_size))
            file.seek(max(0, size - chunk_size))
            digest.update(file.read(chunk_size))
    return digest.hexdigest()


def safe_replace(src: Path, dst: Path, *, attempts: int = 6) -> None:
    """跨平台原子替换，兼容 Windows 杀毒/索引软件导致的瞬时文件占用。"""
    last_exc: PermissionError | None = None
    for idx in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            if os.name != "nt" or idx == attempts - 1:
                raise
            time.sleep(0.05 * (idx + 1))
    if last_exc is not None:
        raise last_exc


def safe_unlink(path: Path, *, attempts: int = 6) -> None:
    """跨平台安全删除，兼容 Windows 瞬时句柄占用。"""
    for idx in range(attempts):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if os.name != "nt" or idx == attempts - 1:
                raise
            time.sleep(0.05 * (idx + 1))


def atomic_record(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("xb") as file:
            file.write(canonical(data))
            file.flush()
            os.fsync(file.fileno())
        safe_replace(temp, path)
        if load_record(path) != data:
            raise MediaError(f"状态回读失败：{path}")
    finally:
        temp.unlink(missing_ok=True)


def atomic_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("xb") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        safe_replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_record(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def fingerprint(path: Path) -> dict:
    return {"size": path.stat().st_size, "sha256": sha256(path)}


def copy_synced(source: Path, target: Path) -> None:
    with phase(f"文件传输 {source.name} → {target.name}"):
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())


def is_enospc(exc: BaseException | str) -> bool:
    """判断异常或报错文本是否表示底层磁盘空间不足（ENOSPC / WinError 112）。"""
    if isinstance(exc, DiskSpaceError):
        return True
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112:
            return True
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "no space left on device",
            "errno 28",
            "winerror 112",
            "disk full",
            "not enough space on the disk",
            "空间不足",
            "磁盘已满",
        )
    )


def _resolve_existing_parent(path: Path) -> Path:
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    return target


def ensure_disk_space(
    path: Path,
    required: int = 0,
    reserve: int = 0,
    *,
    safety_floor: int = DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    label: str = "",
) -> int:
    """检查目标磁盘可用空间是否满足 required + max(reserve, safety_floor)，不足时抛出 DiskSpaceError。"""
    target = _resolve_existing_parent(path)
    try:
        free = shutil.disk_usage(target).free
    except OSError as exc:
        if is_enospc(exc):
            raise DiskSpaceError(
                f"{target} 空间不足：{exc}",
                target_path=str(target),
            ) from exc
        raise
    eff_reserve = max(max(0, int(reserve)), max(0, int(safety_floor)))
    eff_required = max(0, int(required)) + eff_reserve
    if free < eff_required:
        prefix = f"{label}：" if label else ""
        raise DiskSpaceError(
            f"{prefix}{target} 空间不足：当前 {free:,} B，需要 {eff_required:,} B",
            free_bytes=free,
            required_bytes=eff_required,
            target_path=str(target),
        )
    LOG.debug("空间水位线检查 %s，可用 %s B，安全门槛 %s B", target, free, eff_required)
    return free


def free_space(path: Path, required: int, reserve: int = 0) -> int:
    target = _resolve_existing_parent(path)
    free = shutil.disk_usage(target).free
    if free < required + reserve:
        raise DiskSpaceError(
            f"{target} 空间不足：当前 {free:,} B，需要 {required + reserve:,} B",
            free_bytes=free,
            required_bytes=required + reserve,
            target_path=str(target),
        )
    LOG.info("空间检查 %s，可用 %s B，本步估算 %s B", target, free, required + reserve)
    return free


def available_memory_bytes() -> int | None:
    """探测系统当前可用物理内存（字节）；零第三方依赖，失败返回 None。"""
    try:
        if os.name == "nt":
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return None
            avail = int(stat.ullAvailPhys)
            return avail if avail > 0 else None

        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="ascii", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdecimal():
                        avail = int(parts[1]) * 1024
                        return avail if avail > 0 else None
    except Exception:
        return None
    return None


def compute_stream_queue_frames(
    in_frame_bytes: int,
    out_frame_bytes: int,
    *,
    max_mib: int = 256,
    fallback_frames: int = 8,
    two_queues: bool = False,
    min_frames: int = 2,
    max_frames: int = 24,
) -> int:
    """按内存预算与系统可用物理内存自动换算流水线有界队列安全帧数。

    - max_mib <= 0：回退使用静态 fallback_frames（至少 1 帧）；
    - two_queues=False（pipeline.py）：单槽字节 = out_frame_bytes；
    - two_queues=True（direct_pipeline.py）：单槽字节 = in_frame_bytes + out_frame_bytes；
    - 有效预算 = min(max_mib * 1024^2, int(avail * 0.15))（avail 不可用时仅按 max_mib）；
    - 结果夹紧在 [min_frames, max_frames]（默认 [2, 24]）。
    """
    if int(max_mib) <= 0:
        return max(1, int(fallback_frames))
    slot_bytes = (
        max(0, int(in_frame_bytes)) + max(0, int(out_frame_bytes))
        if two_queues
        else max(0, int(out_frame_bytes))
    )
    budget_bytes = int(max_mib) * 1024 * 1024
    avail = available_memory_bytes()
    if avail is not None and avail > 0:
        budget_bytes = min(budget_bytes, int(avail * 0.15))
    frames = budget_bytes // max(1, slot_bytes)
    return max(int(min_frames), min(int(max_frames), frames))


def compute_detect_queue_frames(
    in_frame_bytes: int,
    *,
    max_mib: int = 4096,
    fallback_frames: int = 8,
    min_frames: int = 2,
) -> int:
    """为 direct_3stage 前端解码/判重缓冲队列（原分辨率待超分帧）按内存预算换算容量。

    - max_mib <= 0：回退到 fallback_frames（即与 infer_to_encode_q 相同容量，至少 1 帧）；
    - 单槽字节 = in_frame_bytes（原分辨率 yuv420p）；
    - 有效预算 = min(max_mib * 1024^2, int(avail * 0.25))（avail 不可用时仅按 max_mib）；
    - 下限至少保留 max(2, min_frames)，不设 24 帧硬封顶。
    """
    if int(max_mib) <= 0:
        return max(1, int(fallback_frames))
    slot_bytes = max(1, int(in_frame_bytes))
    budget_bytes = int(max_mib) * 1024 * 1024
    avail = available_memory_bytes()
    if avail is not None and avail > 0:
        budget_bytes = min(budget_bytes, int(avail * 0.25))
    frames = budget_bytes // slot_bytes
    return max(max(2, int(min_frames)), frames)


def normalize_local_path(raw: str | Path) -> Path:
    """规范化本地路径（展开用户目录、去除多余引号、resolve）。"""
    text = str(raw).strip()
    if len(text) >= 2 and ((text[0] == text[-1] == '"') or (text[0] == text[-1] == "'")):
        text = text[1:-1].strip()
    if not text:
        raise MediaError("路径不能为空")
    path = Path(text).expanduser()
    try:
        return path.resolve()
    except OSError as exc:
        raise MediaError(f"无效路径：{text}（{exc}）") from exc


def is_image_path(path: str | Path) -> bool:
    return Path(path).suffix.lower() in config.SUPPORTED_IMAGE_EXTENSIONS


def is_video_path(path: str | Path) -> bool:
    return Path(path).suffix.lower() in config.SUPPORTED_VIDEO_EXTENSIONS


def is_supported_media_path(path: str | Path) -> bool:
    return Path(path).suffix.lower() in config.SUPPORTED_MEDIA_EXTENSIONS


def list_supported_videos(directory: Path, *, recursive: bool = False) -> list[Path]:
    if not directory.is_dir():
        return []
    iterator = directory.rglob("*") if recursive else directory.iterdir()
    return sorted(
        (
            path
            for path in iterator
            if path.is_file() and path.suffix.lower() in config.SUPPORTED_VIDEO_EXTENSIONS
        ),
        key=lambda p: p.as_posix().casefold(),
    )


def list_supported_media(directory: Path, *, recursive: bool = False) -> list[Path]:
    if not directory.is_dir():
        return []
    iterator = directory.rglob("*") if recursive else directory.iterdir()
    return sorted(
        (
            path
            for path in iterator
            if path.is_file() and path.suffix.lower() in config.SUPPORTED_MEDIA_EXTENSIONS
        ),
        key=lambda p: p.as_posix().casefold(),
    )


class RateEstimator:
    """滑动窗口速率估算器（用于 MAE 扫描、超分与编码 FPS / ETA 平滑推送）。"""

    def __init__(self, window_s: float = 4.0, min_elapsed_s: float = 0.25) -> None:
        self.window_s = max(0.5, float(window_s))
        self.min_elapsed_s = max(0.05, float(min_elapsed_s))
        self._samples: deque[tuple[float, int]] = deque()
        self._last_count: int | None = None

    def update(self, count: int, now: float | None = None) -> float | None:
        t = time.monotonic() if now is None else float(now)
        c = max(0, int(count))
        if self._last_count is not None and c < self._last_count:
            self._samples.clear()
        self._last_count = c
        if not self._samples or self._samples[-1][1] != c:
            self._samples.append((t, c))
        cutoff = t - self.window_s
        while len(self._samples) > 2 and self._samples[0][0] < cutoff:
            self._samples.popleft()
        if len(self._samples) < 2:
            return None
        t0, c0 = self._samples[0]
        dt = t - t0
        dc = c - c0
        if dt < self.min_elapsed_s or dc <= 0:
            return None
        return round(dc / dt, 2)

    def eta(self, remaining: int, fps: float | None) -> float | None:
        if fps is None or fps <= 0:
            return None
        rem = max(0, int(remaining))
        if rem == 0:
            return 0.0
        return round(rem / fps, 1)


def _format_size_human(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def map_stage_key(raw_stage: str | None, *, fallback: str = "logs.stage.system") -> str:
    """将内部阶段标识映射为规范的 i18n 阶段键。"""
    if not raw_stage:
        return fallback
    s = str(raw_stage).strip()
    if s.startswith("logs.stage."):
        return s
    lower = s.lower()
    if any(k in lower for k in ("cfr", "帧率转换", "恒定帧率", "converting_cfr")):
        return "logs.stage.convert_cfr"
    if any(k in lower for k in ("probe", "探测")):
        return "logs.stage.probe"
    if any(k in lower for k in ("入队", "queue", "add")):
        return "logs.stage.enqueue"
    if any(k in lower for k in ("复查", "review", "confirm", "确认", "锁定")):
        return "logs.stage.review"
    if any(k in lower for k in ("预设", "preset", "config", "参数")):
        return "logs.stage.preset"
    if any(k in lower for k in ("封装", "mux", "校验", "validate", "verify", "发布", "publish", "文件传输")):
        return "logs.stage.mux_verify"
    if any(k in lower for k in ("预分析", "analyz", "mae", "扫描", "recalc")):
        return "logs.stage.analyze"
    if any(k in lower for k in ("超分", "exec", "infer", "direct", "encode", "video2x", "pipe", "chunk")):
        return "logs.stage.upscale"
    if any(k in lower for k in ("系统", "system", "env", "环境", "启动", "自检", "sha-256")):
        return "logs.stage.system"
    return fallback


def map_stage_label(raw_stage: str | None, *, fallback: str = "系统") -> str:
    """将内部阶段标识映射为面向用户的中文阶段名称。"""
    if not raw_stage:
        return fallback
    s = str(raw_stage).strip()
    lower = s.lower()
    if any(k in lower for k in ("cfr", "帧率转换", "恒定帧率", "converting_cfr")):
        return "帧率转换"
    if any(k in lower for k in ("入队", "queue", "add", "probe", "探测")):
        return "入队"
    if any(k in lower for k in ("复查", "review", "confirm", "确认", "锁定")):
        return "复查"
    if any(k in lower for k in ("预设", "preset", "config", "参数")):
        return "预设"
    if any(k in lower for k in ("封装", "mux", "校验", "validate", "verify", "发布", "publish", "文件传输")):
        return "封装校验"
    if any(k in lower for k in ("预分析", "analyz", "mae", "扫描", "recalc")):
        return "预分析"
    if any(k in lower for k in ("超分", "exec", "infer", "direct", "encode", "video2x", "pipe", "chunk")):
        return "超分"
    if any(k in lower for k in ("系统", "system", "env", "环境", "启动", "自检", "sha-256")):
        return "系统"
    if re.search(r"[\u4e00-\u9fff]", s) and len(s) <= 12:
        return s
    return fallback


def _extract_first_readable_line(text: str) -> str:
    """提取第一句适合用户阅读的错误摘要，剔除命令行、堆栈和冗余空行。"""
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("Traceback ", "File \"", "During handling of", "The above exception")):
            continue
        if re.match(r"^(?:[A-Za-z]:\\|/)?\S*(?:ffmpeg|ffprobe|video2x|nvidia-smi)(?:\.exe)?\s+-", line, re.I):
            continue
        if re.match(r"^\[20\d{2}-\d{2}-\d{2}.*\]\s*\[(?:debug|info|trace)\]", line, re.I):
            continue
        cleaned_lines.append(line)
    if not cleaned_lines:
        return "处理失败，请展开技术详情查看"
    first = cleaned_lines[0]
    first = re.sub(r"^\[(?:error|critical|warning|warn)\]\s*", "", first, flags=re.I)
    first = re.sub(r"^(?:RuntimeError|MediaError|EnvironmentError|OSError|ValueError|FileNotFoundError|PermissionError):\s*", "", first)
    # 截取第一句中文/英文终止符或限制长度
    sent = re.split(r"(?<=[。！？；])|(?<=\.)\s+", first, maxsplit=1)[0].strip()
    candidate = sent or first
    if len(candidate) > 120:
        candidate = candidate[:117].rstrip() + "…"
    return candidate


def classify_user_error(
    exc: BaseException | str,
    stage: str | None = None,
) -> tuple[str | None, dict[str, Any], str]:
    """将底层异常分类为 (i18n_key, params, 中文回退文案)，供多语言日志与弹窗复用。"""
    raw_text = str(exc).strip() if exc is not None else ""
    eff_stage = str(stage or getattr(exc, "stage", "") or "").strip()
    hay = f"{eff_stage}\n{raw_text}".lower()
    exc_name = type(exc).__name__.lower() if isinstance(exc, BaseException) else ""

    # 1. 磁盘空间不足（优先区分“已保存进度熔断”与常规容量不足，提取可用 / 需要大小）
    if isinstance(exc, DiskSpaceError) or any(
        k in hay for k in ("空间不足", "no space left", "errno 28", "winerror 112", "disk full", "磁盘已满")
    ):
        progress_saved = isinstance(exc, DiskSpaceError) and bool(exc.progress_saved)
        if progress_saved:
            return (
                "logs.error.disk_full_paused",
                {},
                "磁盘空间不足，已安全保存当前进度，清理空间后可继续处理",
            )
        m = re.search(r"当前\s*([\d,]+)\s*B.*?需要\s*([\d,]+)\s*B", raw_text)
        if m:
            free_b = int(m.group(1).replace(",", ""))
            need_b = int(m.group(2).replace(",", ""))
            free_h = _format_size_human(free_b)
            need_h = _format_size_human(need_b)
            return (
                "logs.error.disk_full_sized",
                {"free": free_h, "need": need_h},
                f"磁盘空间不足（可用 {free_h}，需要 {need_h}）",
            )
        return (
            "logs.error.disk_full",
            {},
            "磁盘空间不足，请清理目标或缓存所在磁盘后重试",
        )

    # 2. 输入文件不存在 / 权限不足 / 路径无效
    if (
        exc_name == "filenotfounderror"
        or any(k in hay for k in ("文件不存在", "路径不存在", "no such file", "cannot find the file", "the system cannot find"))
    ) and not any(k in hay for k in ("ffmpeg", "ffprobe", "video2x", "模型")):
        return ("logs.error.file_not_found", {}, "输入文件不存在或已被移动")
    if exc_name == "permissionerror" or any(k in hay for k in ("权限不足", "permission denied", "access is denied", "errno 13", "winerror 5")):
        return ("logs.error.permission_denied", {}, "文件或目录访问权限不足，请检查权限或关闭占用程序")
    if any(k in hay for k in ("无效路径", "路径不能为空", "invalid argument", "winerror 123")):
        return ("logs.error.invalid_path", {}, "文件或目录路径无效")

    # 3. 媒体规范不支持（VFR / 旋转 / HDR / 非 yuv420p / 隔行 / 数据流）
    if any(k in hay for k in ("可变帧率", "vfr", "帧率声明不兼容", "显示时长异常", "时长与 cfr 帧数不符", "无法得到可信的有理数帧率", "pts", "时间戳不连续")):
        return ("logs.error.vfr_unsupported", {}, "不支持可变帧率（VFR）或时间戳异常的视频，请先转为恒定帧率")
    if any(k in hay for k in ("旋转", "rotate", "side data")):
        return ("logs.error.rotation_unsupported", {}, "暂不支持带旋转元数据或特殊附加信息的视频")
    if any(k in hay for k in ("hdr", "smpte2084", "arib-std-b67")):
        return ("logs.error.hdr_unsupported", {}, "暂不支持 HDR 视频，请先转为 SDR（yuv420p）")
    if any(k in hay for k in ("yuv420p", "隔行扫描", "全范围 yuv", "非 8 位", "像素格式")):
        return ("logs.error.pixel_format_unsupported", {}, "暂不支持该像素格式或隔行视频（仅支持 8 位渐进 SDR yuv420p）")
    if "数据流或其他无法保真" in hay:
        return ("logs.error.data_stream_unsupported", {}, "视频包含无法无损保留的数据流")

    # 4. GPU 显存不足 / Video2X / Vulkan / 模型缺失
    if any(k in hay for k in ("out of memory", "显存不足", "vram", "可用显存", "below")):
        if "可用显存" in raw_text:
            return (None, {}, _extract_first_readable_line(raw_text))
        return ("logs.error.vram_oom", {}, "GPU 显存不足，请关闭占用显存的程序或降低倍率后重试")
    if any(k in hay for k in ("未找到 video2x", "缺少 real-cugan 模型", "未找到 real-cugan 模型")):
        return ("logs.error.video2x_missing", {}, "未找到 Video2X 或 Real-CUGAN 模型文件，请检查环境配置")
    if any(
        k in hay
        for k in (
            "vulkan",
            "vkqueue",
            "vkallocate",
            "llvmpipe",
            "video2x",
            "流式会话",
            "管道传输失败",
            "named pipe",
        )
    ):
        return ("logs.error.video2x_failed", {}, "Video2X / Vulkan 超分引擎初始化或执行失败，请展开技术详情查看")

    # 5. FFmpeg / FFprobe 缺失或执行失败
    if re.search(r"未找到\s*(?:ffmpeg|ffprobe)|命令启动或执行失败[：:].*(?:ffmpeg|ffprobe)", raw_text, re.I):
        return ("logs.error.ffmpeg_missing", {}, "未找到 FFmpeg / FFprobe 组件或无法启动，请检查环境配置")

    # 6. 断点失效或损坏（需先于通用“校验”匹配）
    if any(
        k in hay
        for k in (
            "检查点",
            "断点",
            "checkpoint",
            "mapping_sha256",
            "analysis_id",
            "映射拓扑无效",
            "源视频文件内容已发生变化",
            "源视频帧数",
            "源视频分辨率与分析记录不符",
            "缺少已确认的任务包",
        )
    ):
        return ("logs.error.progress_invalid", {}, "断点或分析缓存已失效或损坏，请重新分析或从头运行")

    # 7. 封装（mux_video）或成片校验（verify_mux / validate_video）失败
    if any(
        k in hay
        for k in (
            "封装",
            "mux_video",
            "verify_mux",
            "标签无法在目标容器保持",
            "章节数量变化",
            "章节时间戳变化",
            "音轨、字幕或附件数量",
            "包数据或延迟/修剪信息发生变化",
            "disposition 发生变化",
        )
    ):
        return ("logs.error.mux_failed", {}, "音视频封装失败，源流或标签无法无损写入目标容器")
    if any(
        k in hay
        for k in (
            "校验",
            "validate_video",
            "成片尺寸与计划不符",
            "成片编解码参数与计划不符",
            "输出帧率变化",
            "成片 sar",
            "实际帧数",
            "包顺序",
            "fmp4 编码器输出截断",
        )
    ):
        return ("logs.error.output_verify_failed", {}, "成片完整性校验未通过，输出文件可能存在帧数或参数异常")

    # 8. 通用 FFmpeg / FFprobe 失败兜底（忽略纯命令行回显）
    non_cmd_hay = "\n".join(
        ln
        for ln in raw_text.splitlines()
        if not re.match(r"^(?:[A-Za-z]:\\|/)?\S*(?:ffmpeg|ffprobe|video2x|nvidia-smi)(?:\.exe)?\s+-", ln.strip(), re.I)
    ).lower()
    if any(k in non_cmd_hay for k in ("ffmpeg", "ffprobe", "averror", "moov atom not found", "invalid data found")):
        return ("logs.error.ffmpeg_failed", {}, "FFmpeg / FFprobe 媒体处理失败，请展开技术详情查看")

    # 9. 未命中规则：保留原异常第一句可读文案
    fallback_line = _extract_first_readable_line(raw_text)
    if fallback_line == "处理失败，请展开技术详情查看":
        return ("logs.error.generic_failed", {}, fallback_line)
    return (None, {}, fallback_line)


def format_user_error(exc: BaseException | str, stage: str | None = None) -> str:
    """将底层异常翻译为面向用户的简短中文原因。"""
    return classify_user_error(exc, stage=stage)[2]


def format_error_detail(
    exc: BaseException | str,
    stage: str | None = None,
    *,
    max_chars: int = 800,
) -> str:
    """构造折叠展示的精简技术详情（阶段、异常类型、退出码与尾部摘要，不超过 max_chars）。"""
    parts: list[str] = []
    eff_stage = str(stage or getattr(exc, "stage", "") or "").strip()
    if eff_stage:
        parts.append(f"阶段: {eff_stage}")
    if isinstance(exc, BaseException):
        parts.append(f"类型: {type(exc).__name__}")
        exit_code = getattr(exc, "exit_code", None)
        if exit_code is not None:
            parts.append(f"退出码: {exit_code}")
    header = " | ".join(parts)
    raw = str(exc).strip() if exc is not None else ""
    if not raw:
        return header[:max_chars]
    prefix = f"{header}\n" if header else ""
    budget = max(80, max_chars - len(prefix))
    if len(raw) > budget:
        tail = "…\n" + raw[-(budget - 2) :].lstrip()
    else:
        tail = raw
    return (prefix + tail)[:max_chars]
