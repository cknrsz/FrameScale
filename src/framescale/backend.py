"""可插拔 GPU 超分后端抽象、Video2X 6.4.0（Windows 11 / Linux）适配与 Mock 后端。

注意：Video2X 6.4.0 内置 Real-CUGAN 底层为 realcugan-ncnn-vulkan（Vulkan 超分），
本模块保留 Video2X 作为外部子进程隔离边界，同时抽象 UpscaleBackend / UpscaleStreamSession
以便未来无缝挂载纯 PyTorch / CUDA / TensorRT 或独立 realcugan-ncnn-vulkan 引擎。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from framescale import config
from framescale import media
from framescale.common import (
    LOG,
    SUBPROCESS_FLAGS,
    CancelledError,
    EnvironmentError,
    MediaError,
    PausedError,
    command,
    phase,
    sha256,
)

VIDEO2X_TARGET_VERSION = "6.4.0"


class DeviceSelectionError(EnvironmentError):
    """Vulkan 推理设备探测或显式指定选卡失败。"""


_VULKAN_VENDOR_IDS: dict[int, str] = {
    0x10DE: "NVIDIA",
    0x1002: "AMD",
    0x1022: "AMD",
    0x8086: "Intel",
}

_SOFTWARE_TYPE_RE = re.compile(r"\b(?:cpu|software)\b", re.I)
_SOFTWARE_NAME_RE = re.compile(
    r"llvmpipe|lavapipe|swiftshader|microsoft basic render|software renderer",
    re.I,
)


def _detect_vulkan_vendor(name: str, vendor_id: int | None) -> str:
    """优先按 PCI Vendor ID，其次按设备名关键词识别 GPU 厂商。"""
    if vendor_id is not None and vendor_id in _VULKAN_VENDOR_IDS:
        return _VULKAN_VENDOR_IDS[vendor_id]
    lower = name.lower()
    if any(k in lower for k in ("nvidia", "geforce", "rtx", "gtx", "quadro", "tesla")):
        return "NVIDIA"
    if any(k in lower for k in ("amd", "radeon", "ati")):
        return "AMD"
    if any(k in lower for k in ("intel", "iris", "uhd", "arc")):
        return "Intel"
    return "Other"


def is_software_vulkan_device(name: str, dev_type: str) -> bool:
    """判定 Vulkan 设备是否为纯软件渲染器（如 llvmpipe / lavapipe / SwiftShader / CPU）。"""
    return bool(_SOFTWARE_TYPE_RE.search(dev_type or "") or _SOFTWARE_NAME_RE.search(name or ""))


def _terminate_process(proc: subprocess.Popen[Any] | None, timeout: float = 5.0) -> None:
    """强制终止子进程及其进程树并等待退出，确保 GPU 显存释放。"""
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=min(1.0, timeout))
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        check=False,
                        creationflags=SUBPROCESS_FLAGS,
                        timeout=5,
                    )
                except Exception:
                    pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                LOG.warning("子进程 PID=%s 在 %.1fs 内未完全退出", proc.pid, timeout)


def _close_proc_pipes(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    for attr in ("stdin", "stdout", "stderr"):
        handle = getattr(proc, attr, None)
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _PIPE_ACCESS_INBOUND = 0x00000001
    _PIPE_ACCESS_OUTBOUND = 0x00000002
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _PIPE_TYPE_BYTE = 0x00000000
    _PIPE_READMODE_BYTE = 0x00000000
    _PIPE_WAIT = 0x00000000
    _INFINITE = 0xFFFFFFFF
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_TIMEOUT = 0x00000102
    _ERROR_IO_PENDING = 997
    _ERROR_PIPE_CONNECTED = 535
    _ERROR_BROKEN_PIPE = 109
    _ERROR_NO_DATA = 232
    _ERROR_OPERATION_ABORTED = 995
    _ERROR_HANDLE_EOF = 38

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    _kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    _kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.SetEvent.restype = wintypes.BOOL
    _kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.ResetEvent.restype = wintypes.BOOL
    _kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
    _kernel32.ConnectNamedPipe.restype = wintypes.BOOL
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    _kernel32.GetOverlappedResult.restype = wintypes.BOOL
    _kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    _kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
    _kernel32.CancelIoEx.restype = wintypes.BOOL
    _kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _kernel32.FlushFileBuffers.restype = wintypes.BOOL
    _kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    class _OverlappedNamedPipe:
        """Windows 异步重叠 I/O Named Pipe 服务端封装（支持双端即时打断）。"""

        def __init__(self, name: str, *, outbound: bool, buf_size: int = 256 * 1024) -> None:
            self.name = name
            self.outbound = outbound
            access = (_PIPE_ACCESS_OUTBOUND if outbound else _PIPE_ACCESS_INBOUND) | _FILE_FLAG_OVERLAPPED
            self.handle = _kernel32.CreateNamedPipeW(
                name,
                access,
                _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT,
                1,
                buf_size,
                buf_size,
                0,
                None,
            )
            if not self.handle or self.handle == _INVALID_HANDLE_VALUE:
                raise ctypes.WinError(ctypes.get_last_error())
            self.io_event = _kernel32.CreateEventW(None, True, False, None)
            if not self.io_event:
                err = ctypes.get_last_error()
                _kernel32.CloseHandle(self.handle)
                raise ctypes.WinError(err)
            self.connected = False
            self.closed = False
            self._close_lock = threading.Lock()

        def _wait_io(self, ov: _OVERLAPPED, abort_handle: int, timeout_ms: int = _INFINITE) -> int:
            handles = (wintypes.HANDLE * 2)(self.io_event, abort_handle)
            res = _kernel32.WaitForMultipleObjects(2, handles, False, timeout_ms)
            if res == _WAIT_OBJECT_0:
                n = wintypes.DWORD(0)
                ok = _kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov), ctypes.byref(n), False)
                if not ok:
                    err = ctypes.get_last_error()
                    if err in (_ERROR_BROKEN_PIPE, _ERROR_NO_DATA, _ERROR_HANDLE_EOF):
                        return 0
                    if err == _ERROR_OPERATION_ABORTED:
                        raise InterruptedError("Named Pipe I/O aborted")
                    raise ctypes.WinError(err)
                return int(n.value)
            if res == _WAIT_OBJECT_0 + 1:
                _kernel32.CancelIoEx(self.handle, ctypes.byref(ov))
                n = wintypes.DWORD(0)
                _kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov), ctypes.byref(n), True)
                raise InterruptedError("Named Pipe wait aborted")
            if res == _WAIT_TIMEOUT:
                _kernel32.CancelIoEx(self.handle, ctypes.byref(ov))
                n = wintypes.DWORD(0)
                _kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov), ctypes.byref(n), True)
                raise TimeoutError(f"Named Pipe 连接或等待超时：{self.name}")
            raise ctypes.WinError(ctypes.get_last_error())

        def accept(self, abort_handle: int, timeout_ms: int = 15000) -> None:
            _kernel32.ResetEvent(self.io_event)
            ov = _OVERLAPPED()
            ov.hEvent = self.io_event
            ok = _kernel32.ConnectNamedPipe(self.handle, ctypes.byref(ov))
            if ok:
                self.connected = True
                return
            err = ctypes.get_last_error()
            if err == _ERROR_PIPE_CONNECTED:
                self.connected = True
                return
            if err == _ERROR_IO_PENDING:
                self._wait_io(ov, abort_handle, timeout_ms=timeout_ms)
                self.connected = True
                return
            raise ctypes.WinError(err)

        def write_all(self, data: bytes, abort_handle: int) -> None:
            view = memoryview(data)
            offset = 0
            total = len(data)
            while offset < total:
                chunk = bytes(view[offset : offset + 262144])
                _kernel32.ResetEvent(self.io_event)
                ov = _OVERLAPPED()
                ov.hEvent = self.io_event
                written = wintypes.DWORD(0)
                ok = _kernel32.WriteFile(
                    self.handle, chunk, len(chunk), ctypes.byref(written), ctypes.byref(ov)
                )
                if ok:
                    n = int(written.value)
                else:
                    err = ctypes.get_last_error()
                    if err == _ERROR_IO_PENDING:
                        n = self._wait_io(ov, abort_handle)
                    elif err in (_ERROR_BROKEN_PIPE, _ERROR_NO_DATA):
                        raise BrokenPipeError(f"Named Pipe 写端断开：{self.name}")
                    else:
                        raise ctypes.WinError(err)
                if n <= 0:
                    raise BrokenPipeError(f"Named Pipe 写入 0 字节：{self.name}")
                offset += n

        def read_chunk(self, max_bytes: int, abort_handle: int) -> bytes:
            buf = ctypes.create_string_buffer(max_bytes)
            _kernel32.ResetEvent(self.io_event)
            ov = _OVERLAPPED()
            ov.hEvent = self.io_event
            read_n = wintypes.DWORD(0)
            ok = _kernel32.ReadFile(self.handle, buf, max_bytes, ctypes.byref(read_n), ctypes.byref(ov))
            if ok:
                n = int(read_n.value)
            else:
                err = ctypes.get_last_error()
                if err == _ERROR_IO_PENDING:
                    n = self._wait_io(ov, abort_handle)
                elif err in (_ERROR_BROKEN_PIPE, _ERROR_NO_DATA, _ERROR_HANDLE_EOF):
                    return b""
                else:
                    raise ctypes.WinError(err)
            return buf.raw[:n]

        def close(self, *, abort: bool = False) -> None:
            with self._close_lock:
                if self.closed:
                    return
                self.closed = True
                if abort:
                    try:
                        _kernel32.CancelIoEx(self.handle, None)
                    except Exception:
                        pass
                    if self.connected:
                        try:
                            _kernel32.DisconnectNamedPipe(self.handle)
                        except Exception:
                            pass
                elif self.connected and self.outbound:
                    # 正常 EOF 仅刷新并关闭句柄，严禁 DisconnectNamedPipe 以免丢弃内核缓冲尾部数据包
                    try:
                        _kernel32.FlushFileBuffers(self.handle)
                    except Exception:
                        pass
                _kernel32.CloseHandle(self.handle)
                _kernel32.CloseHandle(self.io_event)


_REALESRGAN_META: dict[str, dict[str, Any]] = {
    "realesr-animevideov3": {"label": "animevideov3", "order": 110, "hint_key": "preset.model_tag_anime_video"},
    "realesrgan-plus-anime": {"label": "plus-anime", "order": 120, "hint_key": "preset.model_tag_anime"},
    "realesrgan-plus": {"label": "plus", "order": 130, "hint_key": "preset.model_tag_general"},
}

_LIBPLACEBO_META: dict[str, dict[str, Any]] = {
    "anime4k-v4-a": {"label": "Anime4K A", "order": 210},
    "anime4k-v4-a+a": {"label": "Anime4K A+A", "order": 215},
    "anime4k-v4-b": {"label": "Anime4K B", "order": 220},
    "anime4k-v4-b+b": {"label": "Anime4K B+B", "order": 225},
    "anime4k-v4-c": {"label": "Anime4K C", "order": 230},
    "anime4k-v4-c+a": {"label": "Anime4K C+A", "order": 235},
    "anime4k-v4.1-gan": {"label": "Anime4K v4.1 GAN", "order": 240},
}

_REALCUGAN_META: dict[str, dict[str, Any]] = {
    "models-se": {"label": "models-se", "order": 10},
    "models-pro": {"label": "models-pro", "order": 20},
    "models-nose": {"label": "models-nose", "order": 30},
}

_ENGINE_GROUP_LABELS: dict[str, str] = {
    "realcugan": "Real-CUGAN",
    "realesrgan": "Real-ESRGAN",
    "libplacebo": "libplacebo",
}


@dataclass(frozen=True)
class InferenceConfig:
    model: str = config.REALCUGAN_MODEL
    engine: str | None = None
    noise: int = -1
    threads: int = 1
    syncgap: int = 3
    shader_path: str | None = None

    def __post_init__(self) -> None:
        if not config.is_valid_model_id(self.model):
            raise EnvironmentError(f"不支持或非法的模型标识：{self.model!r}")
        resolved_engine = self.engine or config.infer_engine_from_model_id(self.model)
        if resolved_engine not in config.SUPPORTED_ENGINES:
            raise EnvironmentError(f"不支持的超分引擎：{resolved_engine!r}")
        object.__setattr__(self, "model", self.model.strip())
        object.__setattr__(self, "engine", resolved_engine)
        if resolved_engine == "realcugan":
            if self.model not in config.REALCUGAN_MODELS:
                raise EnvironmentError(f"不支持的 Real-CUGAN 模型目录：{self.model}")
            if not -1 <= self.noise <= 3 or self.threads < 1 or not 0 <= self.syncgap <= 3:
                raise EnvironmentError("Real-CUGAN noise、threads 或 syncgap 超出支持范围")

    def resolved_engine(self) -> str:
        return self.engine or config.infer_engine_from_model_id(self.model)

    def model_rel_paths(self, scale: int) -> list[Path]:
        engine = self.resolved_engine()
        if engine == "realcugan":
            usage = {-1: "conservative", 0: "no-denoise"}.get(self.noise, f"denoise{self.noise}x")
            base = Path("realcugan", self.model, f"up{scale}x-{usage}")
            return [base.with_suffix(ext) for ext in (".param", ".bin")]
        if engine == "realesrgan":
            base = Path("realesrgan", f"{self.model}-x{scale}")
            return [base.with_suffix(ext) for ext in (".param", ".bin")]
        if engine == "libplacebo":
            fname = self.model if self.model.lower().endswith(".glsl") else f"{self.model}.glsl"
            return [Path("libplacebo", fname)]
        raise EnvironmentError(f"不支持的超分引擎：{engine}")

    def shader_identifier(self) -> str:
        if self.shader_path:
            return Path(self.shader_path).stem
        return self.model[:-5] if self.model.lower().endswith(".glsl") else self.model


class UpscaleStreamSession(ABC):
    """逐帧流式超分会话接口（接收 yuv420p 帧字节并逐帧产出超分后的 yuv420p 字节）。"""

    @abstractmethod
    def write_frame(self, raw_yuv420p: bytes) -> None:
        """写入一帧源视频原始 yuv420p 字节。"""

    @abstractmethod
    def finish_input(self) -> None:
        """声明输入帧已全部写入并关闭输入通道。"""

    @abstractmethod
    def read_frame(self) -> bytes | None:
        """读取下一帧超分后的 yuv420p 字节；正常结束时返回 None。"""

    @abstractmethod
    def abort(self, reason: str = "aborted") -> None:
        """立即中止超分会话并释放底层进程/管道资源。"""

    @abstractmethod
    def close(self) -> None:
        """等待后台线程退出、校验退出码并清理资源。"""

    def __enter__(self) -> UpscaleStreamSession:
        return self

    def __exit__(self, exc_type, exc, _tb) -> None:
        if exc_type is not None:
            self.abort("exception")
        self.close()


class UpscaleBackend(ABC):
    """可插拔超分引擎后端接口。"""

    name: str = "abstract"
    supports_pipe: bool = False

    @abstractmethod
    def check(self, *, run_smoke_test: bool = False, scales: tuple[int, ...] = (2, 4)) -> dict[str, Any]:
        """自检后端依赖、GPU、权重文件，并可选执行最小 2 帧冒烟测试。"""

    @abstractmethod
    def runtime_spec(self, scale: int) -> dict[str, Any]:
        """返回仅用于执行记录的运行时环境摘要（不进入平台无关的 analysis_spec）。"""

    def checkpoint_spec(self, scale: int) -> dict[str, Any]:
        """返回用于检查点 run_key 隔离的稳定超分参数摘要。"""
        return {"backend": self.name, "scale": scale}

    @abstractmethod
    def upscale_nut(
        self,
        input_nut: Path,
        output_nut: Path,
        scale: int,
        *,
        pix_fmt: str = "yuv420p",
        input_size: tuple[int, int] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
    ) -> None:
        """对输入 NUT 文件执行超分并输出到目标 NUT 文件。"""

    @abstractmethod
    def open_stream(
        self,
        size: tuple[int, int],
        fps: Fraction,
        scale: int,
        *,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
    ) -> UpscaleStreamSession:
        """打开逐帧流式超分会话。"""


def query_nvidia_gpus(nvidia_smi_bin: str) -> list[dict[str, Any]]:
    """查询本机 NVIDIA GPU（Windows 下自动隐藏控制台窗口）。"""
    if not shutil.which(nvidia_smi_bin) and not Path(nvidia_smi_bin).is_file():
        return []
    query = [
        "name",
        "driver_version",
        "memory.total",
        "memory.free",
        "pci.device_id",
        "utilization.gpu",
        "pci.bus_id",
    ]
    rows = command(
        [nvidia_smi_bin, f"--query-gpu={','.join(query)}", "--format=csv,noheader,nounits"],
        error=EnvironmentError,
        timeout=15,
    ).decode("utf-8", "replace")
    gpus: list[dict[str, Any]] = []
    for row in rows.strip().splitlines():
        if not row.strip():
            continue
        gpu, driver, total, free, pci, utilization, bus = map(str.strip, row.split(","))
        gpus.append(
            {
                "name": gpu,
                "driver": driver,
                "total_mib": int(total),
                "free_mib": int(free),
                "pci_id": pci,
                "device_id": int(pci, 16) >> 16,
                "utilization": utilization,
                "bus": bus,
            }
        )
    return gpus


def safe_query_nvidia_gpus(nvidia_smi_bin: str) -> tuple[list[dict[str, Any]], str | None]:
    """容错查询 NVIDIA GPU：无工具或驱动异常时记录 warning 并返回空列表，不阻断 AMD/核显流程。"""
    try:
        return query_nvidia_gpus(nvidia_smi_bin), None
    except (EnvironmentError, OSError, subprocess.SubprocessError, ValueError) as exc:
        LOG.warning("nvidia-smi 查询失败，将忽略 NVIDIA 管理工具并继续使用 Vulkan 设备探测：%s", exc)
        return [], str(exc)


class Video2XStreamSession(UpscaleStreamSession):
    """基于 Windows Named Pipe 的 Video2X 6.4.0 双工流式超分会话。"""

    def __init__(
        self,
        backend: Video2XBackend,
        size: tuple[int, int],
        fps: Fraction,
        scale: int,
        *,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if os.name != "nt":
            raise EnvironmentError("Video2X Named Pipe 流式传输仅支持 Windows")
        if backend.binary is None or backend.models_dir is None:
            raise EnvironmentError("Video2X 或模型目录未配置")

        self.backend = backend
        self.cfg = backend.cfg
        self.scale = scale
        self.in_frame_bytes = media.frame_bytes(size)
        self.out_frame_bytes = media.frame_bytes(media.output_size(size, scale))
        self.pause_event = pause_event
        self.cancel_event = cancel_event

        self.in_pipe_name = experimental_named_pipe_path("framescale-in") + ".nut"
        self.out_pipe_name = experimental_named_pipe_path("framescale-out") + ".nut"

        args = backend.build_inference_args(
            self.in_pipe_name,
            self.out_pipe_name,
            scale,
            input_size=size,
            resolve_paths=False,
        )
        cwd = str(backend.models_dir.parent)

        self._abort_event = threading.Event()
        self._abort_win_event = _kernel32.CreateEventW(None, True, False, None)
        self._aborted_by_caller = False
        self._input_finished = False
        self._closed = False
        self._state_lock = threading.Lock()
        self._errors: list[BaseException] = []
        self._v2x_logs: list[bytes] = []

        self._in_pipe = _OverlappedNamedPipe(self.in_pipe_name, outbound=True)
        self._out_pipe = _OverlappedNamedPipe(self.out_pipe_name, outbound=False)

        kwargs: dict[str, Any] = {"creationflags": SUBPROCESS_FLAGS} if os.name == "nt" else {}
        self._muxer = subprocess.Popen(
            [
                *media.ffmpeg_base(self.cfg),
                *media.raw_args(size, fps),
                "-fps_mode",
                "passthrough",
                "-c:v",
                "copy",
                "-flush_packets",
                "1",
                "-f",
                "nut",
                "pipe:1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
        self._demuxer = subprocess.Popen(
            [
                *media.ffmpeg_base(self.cfg),
                "-f",
                "nut",
                "-analyzeduration",
                "1",
                "-probesize",
                "32",
                "-threads",
                "1",
                "-i",
                "pipe:0",
                "-map",
                "0:v:0",
                "-fps_mode",
                "passthrough",
                "-c:v",
                "copy",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
        self._v2x = subprocess.Popen(
            args,
            cwd=cwd,
            env=backend.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **kwargs,
        )

        self._threads = [
            threading.Thread(target=self._drain_v2x, daemon=True, name="v2x-pipe-drain"),
            threading.Thread(target=self._pump_in, daemon=True, name="v2x-pipe-in"),
            threading.Thread(target=self._pump_out, daemon=True, name="v2x-pipe-out"),
            threading.Thread(target=self._watch_control_events, daemon=True, name="v2x-pipe-watch"),
        ]
        for th in self._threads:
            th.start()

    def _record_error(self, exc: BaseException) -> None:
        with self._state_lock:
            self._errors.append(exc)

    def _raise_if_control_stopped(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise CancelledError("Video2X 流式超分已取消")
        if self.pause_event is not None and self.pause_event.is_set():
            raise PausedError("Video2X 流式超分已暂停")

    def _watch_control_events(self) -> None:
        while not self._abort_event.is_set() and self._v2x.poll() is None:
            if (self.cancel_event is not None and self.cancel_event.is_set()) or (
                self.pause_event is not None and self.pause_event.is_set()
            ):
                self.abort("control_event")
                return
            self._abort_event.wait(0.05)

    def _drain_v2x(self) -> None:
        assert self._v2x.stdout is not None
        try:
            while chunk := self._v2x.stdout.read(8192):
                self._v2x_logs.append(chunk)
        except Exception:
            pass
        # 若 video2x 在连接管道之前就异常退出，立刻唤醒可能阻塞在 ConnectNamedPipe 的线程
        rc = self._v2x.wait()
        if not self._in_pipe.connected or not self._out_pipe.connected:
            self._abort_event.set()
            _kernel32.SetEvent(self._abort_win_event)
        elif rc not in (0, 3221225477, -1073741819) and not self._abort_event.is_set():
            self._abort_event.set()
            _kernel32.SetEvent(self._abort_win_event)

    def _pump_in(self) -> None:
        assert self._muxer.stdout is not None
        try:
            self._in_pipe.accept(self._abort_win_event, timeout_ms=20000)
            while not self._abort_event.is_set():
                chunk = self._muxer.stdout.read(65536)
                if not chunk:
                    break
                self._in_pipe.write_all(chunk, self._abort_win_event)
        except InterruptedError:
            pass
        except BaseException as exc:
            if not self._abort_event.is_set():
                self._record_error(exc)
                self._abort_event.set()
                _kernel32.SetEvent(self._abort_win_event)
        finally:
            self._in_pipe.close(abort=self._abort_event.is_set())

    def _pump_out(self) -> None:
        assert self._demuxer.stdin is not None
        try:
            self._out_pipe.accept(self._abort_win_event, timeout_ms=20000)
            while not self._abort_event.is_set():
                chunk = self._out_pipe.read_chunk(65536, self._abort_win_event)
                if not chunk:
                    break
                self._demuxer.stdin.write(chunk)
                self._demuxer.stdin.flush()
        except InterruptedError:
            pass
        except BaseException as exc:
            if not self._abort_event.is_set():
                self._record_error(exc)
                self._abort_event.set()
                _kernel32.SetEvent(self._abort_win_event)
        finally:
            try:
                self._demuxer.stdin.close()
            except Exception:
                pass
            self._out_pipe.close(abort=self._abort_event.is_set())

    def write_frame(self, raw_yuv420p: bytes) -> None:
        self._raise_if_control_stopped()
        if len(raw_yuv420p) != self.in_frame_bytes:
            raise MediaError(f"流式写入帧字节数不匹配：{len(raw_yuv420p)}/{self.in_frame_bytes}")
        if self._abort_event.is_set():
            self._raise_terminal_error()
        assert self._muxer.stdin is not None
        try:
            self._muxer.stdin.write(raw_yuv420p)
            self._muxer.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self._raise_if_control_stopped()
            self._raise_terminal_error(fallback=exc)

    def finish_input(self) -> None:
        if self._input_finished:
            return
        self._input_finished = True
        if self._muxer.stdin is not None:
            try:
                self._muxer.stdin.close()
            except Exception:
                pass

    def read_frame(self) -> bytes | None:
        self._raise_if_control_stopped()
        assert self._demuxer.stdout is not None
        buf = bytearray()
        while len(buf) < self.out_frame_bytes:
            try:
                part = self._demuxer.stdout.read(self.out_frame_bytes - len(buf))
            except OSError:
                part = b""
            if not part:
                break
            buf.extend(part)
        if not buf:
            self._raise_if_control_stopped()
            if self._errors or (self._v2x.poll() is not None and self._v2x.returncode not in (0, 3221225477, -1073741819)):
                self._raise_terminal_error()
            return None
        if len(buf) != self.out_frame_bytes:
            self._raise_if_control_stopped()
            self._raise_terminal_error(
                fallback=MediaError(f"Video2X 流式输出帧被截断：{len(buf)}/{self.out_frame_bytes} B")
            )
        return bytes(buf)

    def _raise_terminal_error(self, fallback: BaseException | None = None) -> None:
        self._raise_if_control_stopped()
        if self._v2x.poll() is None:
            try:
                self._v2x.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
        rc = self._v2x.poll()
        log_text = b"".join(self._v2x_logs).decode("utf-8", "replace")
        if rc is not None:
            self.backend.check_inference(rc, log_text, self.scale)
        with self._state_lock:
            if self._errors:
                raise EnvironmentError(f"Video2X 管道传输失败：{self._errors[0]}") from self._errors[0]
        if fallback is not None:
            raise EnvironmentError(f"Video2X 流式会话中断：{fallback}") from fallback
        raise EnvironmentError("Video2X 流式会话意外终止")

    def abort(self, reason: str = "aborted") -> None:
        with self._state_lock:
            if self._aborted_by_caller and self._abort_event.is_set():
                return
            self._aborted_by_caller = True
            self._abort_event.set()
            _kernel32.SetEvent(self._abort_win_event)
        LOG.info("中止 Video2X Named Pipe 会话 (%s)", reason)
        _terminate_process(self._v2x)
        _terminate_process(self._muxer)
        _terminate_process(self._demuxer)
        self._in_pipe.close(abort=True)
        self._out_pipe.close(abort=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.finish_input()
            for th in self._threads:
                th.join(timeout=5.0)
            if not self._abort_event.is_set():
                self._abort_event.set()
                _kernel32.SetEvent(self._abort_win_event)
            for proc in (self._v2x, self._muxer, self._demuxer):
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        _terminate_process(proc)
        finally:
            self._in_pipe.close(abort=self._aborted_by_caller)
            self._out_pipe.close(abort=self._aborted_by_caller)
            _close_proc_pipes(self._v2x)
            _close_proc_pipes(self._muxer)
            _close_proc_pipes(self._demuxer)
            try:
                _kernel32.CloseHandle(self._abort_win_event)
            except Exception:
                pass

        self._raise_if_control_stopped()
        if not self._aborted_by_caller:
            log_text = b"".join(self._v2x_logs).decode("utf-8", "replace")
            self.backend.check_inference(self._v2x.returncode, log_text, self.scale)
            if self._muxer.returncode:
                raise EnvironmentError(f"Video2X 输入 NUT 复用进程失败 (exit={self._muxer.returncode})")
            if self._demuxer.returncode:
                raise EnvironmentError(f"Video2X 输出 NUT 解复用进程失败 (exit={self._demuxer.returncode})")
            with self._state_lock:
                if self._errors:
                    raise EnvironmentError(f"Video2X 流式管道错误：{self._errors[0]}") from self._errors[0]


class Video2XBackend(UpscaleBackend):
    """基于 Video2X 6.4.0 子进程的 Real-CUGAN Vulkan 超分后端（Windows 11 + Linux 兼容）。"""

    name = "Video2X/ncnn/Vulkan"
    supports_pipe = os.name == "nt"

    def __init__(
        self,
        cfg: config.AppConfig,
        inference: InferenceConfig | None = None,
        *,
        device: int | None = None,
    ) -> None:
        self.cfg = cfg
        self.binary = cfg.resolved_video2x_bin()
        self.models_dir = cfg.resolved_models_dir()
        if inference is not None:
            self.inference = inference
        else:
            self.inference = self._resolve_inference_from_cfg(cfg, self.models_dir)
        self.requested_device = cfg.device if device is None else device
        self.env = self._build_env()
        self._selected_device: int | None = None
        self._hardware: dict[str, Any] | None = None
        self._vulkan_devices: list[dict[str, Any]] = []
        self._version_text: str | None = None
        self._binary_hash: str | None = None

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if os.name != "nt" and self.binary is not None:
            # 仅在 Linux AppImage 提取目录布局下注入 LD_LIBRARY_PATH / APPDIR
            app_root = self.binary.parent.parent.parent
            if (app_root / "usr" / "bin" / "video2x").is_file():
                env["APPDIR"] = str(app_root)
                lib_dirs = [
                    str(app_root / suffix)
                    for suffix in ("usr/lib", "usr/lib/x86_64-linux-gnu", "lib")
                    if (app_root / suffix).is_dir()
                ]
                if existing := env.get("LD_LIBRARY_PATH"):
                    lib_dirs.append(existing)
                env["LD_LIBRARY_PATH"] = os.pathsep.join(lib_dirs)
        return env

    def _run_video2x(self, *args, timeout: int = 60) -> str:
        if self.binary is None or not self.binary.is_file():
            raise EnvironmentError(
                "未找到 Video2X 可执行文件，请在配置中指定 video2x_bin 或设置环境变量 VIDEO2X_BIN"
            )
        cwd = self.models_dir.parent if self.models_dir is not None else self.binary.parent
        return command(
            [self.binary, *args],
            env=self.env,
            cwd=str(cwd),
            error=EnvironmentError,
            timeout=timeout,
        ).decode("utf-8", "replace")

    @staticmethod
    def parse_vulkan_devices(output: str, *, include_software: bool = False) -> list[dict[str, Any]]:
        """解析 `video2x --list-devices` 输出。

        默认过滤纯软件渲染器（llvmpipe / lavapipe / SwiftShader / CPU 类型）；
        如需检查用户显式指定的索引是否指向软件设备，可传 `include_software=True`。
        """
        candidates: list[dict[str, Any]] = []
        for group in re.split(r"(?m)(?=^\d+\. )", output):
            match = re.match(r"(\d+)\. (.+)\r?\n", group)
            if not match:
                continue
            name = match[2].strip()
            pci = re.search(r"Device ID:\s*0x([a-f0-9]+)", group, re.I)
            vendor_match = re.search(r"Vendor ID:\s*0x([a-f0-9]+)", group, re.I)
            dev_type_match = re.search(r"Type:\s*(.+)", group, re.I)
            dev_type = dev_type_match[1].strip() if dev_type_match else ""
            vendor_id = int(vendor_match[1], 16) if vendor_match else None
            device_id = int(pci[1], 16) if pci else None
            is_sw = is_software_vulkan_device(name, dev_type)
            if is_sw and not include_software:
                continue
            is_discrete = False if is_sw else bool(re.search(r"\bdiscrete\b", dev_type, re.I))
            is_integrated = False if is_sw else bool(re.search(r"\bintegrated\b", dev_type, re.I))
            vendor = _detect_vulkan_vendor(name, vendor_id)
            candidates.append(
                {
                    "index": int(match[1]),
                    "name": name,
                    "device_id": device_id,
                    "vendor_id": vendor_id,
                    "vendor": vendor,
                    "type": dev_type,
                    "is_discrete": is_discrete,
                    "is_integrated": is_integrated,
                    "is_software": is_sw,
                }
            )
        return candidates

    def _public_vulkan_devices(self, selected_index: int | None) -> list[dict[str, Any]]:
        return [
            {
                "index": d["index"],
                "name": d["name"],
                "type": d["type"],
                "vendor": d["vendor"],
                "vendor_id": hex(d["vendor_id"]) if d["vendor_id"] is not None else None,
                "device_id": hex(d["device_id"]) if d["device_id"] is not None else None,
                "is_discrete": bool(d["is_discrete"]),
                "is_integrated": bool(d["is_integrated"]),
                "selected": selected_index is not None and d["index"] == selected_index,
            }
            for d in self._vulkan_devices
        ]

    def select_device(self) -> tuple[int, dict[str, Any]]:
        if self._selected_device is not None and self._hardware is not None:
            return self._selected_device, self._hardware

        devices_out = self._run_video2x("--list-devices")
        all_devices = self.parse_vulkan_devices(devices_out, include_software=True)
        hw_devices = [d for d in all_devices if not d["is_software"]]
        nvidia_gpus, _nvidia_err = safe_query_nvidia_gpus(self.cfg.nvidia_smi_bin)
        LOG.info("Video2X Vulkan 设备列表：\n%s", devices_out.strip())

        if self.requested_device is not None:
            matches = [d for d in all_devices if d["index"] == self.requested_device]
            if not matches:
                avail_desc = ", ".join(f"[{d['index']}] {d['name']}" for d in hw_devices) or "无"
                raise DeviceSelectionError(
                    f"Video2X 未找到指定的 Vulkan 设备索引：{self.requested_device}（可用硬件设备：{avail_desc}）"
                )
            chosen = matches[0]
            if chosen["is_software"]:
                raise DeviceSelectionError(
                    f"指定的 Vulkan 设备 [{chosen['index']}] {chosen['name']} 为软件渲染器，不支持 GPU 加速超分"
                )
        else:
            if not hw_devices:
                raise DeviceSelectionError(
                    "未检测到支持 Vulkan 的可用显卡设备（已忽略纯软件渲染器），请检查显卡驱动或 Vulkan 运行时是否正常安装"
                )
            discrete = [d for d in hw_devices if d["is_discrete"]]
            integrated = [d for d in hw_devices if d["is_integrated"]]
            if discrete:
                chosen = discrete[0]
                matched_nvidia_discrete = None
                if nvidia_gpus:
                    for cand in discrete:
                        if cand["device_id"] is not None and any(
                            cand["device_id"] == g["device_id"] for g in nvidia_gpus
                        ):
                            matched_nvidia_discrete = cand
                            break
                if matched_nvidia_discrete is not None:
                    chosen = matched_nvidia_discrete
                else:
                    nv_discrete = [d for d in discrete if d["vendor"] == "NVIDIA"]
                    if nv_discrete:
                        chosen = nv_discrete[0]
            elif integrated:
                chosen = integrated[0]
            else:
                chosen = hw_devices[0]

        hw: dict[str, Any] = {
            "vulkan_index": chosen["index"],
            "name": chosen["name"],
            "device_id": hex(chosen["device_id"]) if chosen["device_id"] is not None else None,
            "vendor_id": hex(chosen["vendor_id"]) if chosen["vendor_id"] is not None else None,
            "vendor": chosen["vendor"],
            "type": chosen["type"],
            "is_discrete": bool(chosen["is_discrete"]),
            "is_integrated": bool(chosen["is_integrated"]),
        }
        if chosen["vendor"] == "NVIDIA" and nvidia_gpus:
            matched_gpu = next(
                (
                    g
                    for g in nvidia_gpus
                    if chosen["device_id"] is not None
                    and g["device_id"] == chosen["device_id"]
                    and (g["name"].lower() in chosen["name"].lower() or chosen["name"].lower() in g["name"].lower())
                ),
                None,
            )
            if matched_gpu is not None:
                hw.update(matched_gpu)
            else:
                LOG.warning(
                    "无法将 Video2X Vulkan 设备 (%s) 与 nvidia-smi NVIDIA GPU 精确对应，将继续使用 Vulkan 设备信息",
                    chosen["name"],
                )

        self._vulkan_devices = hw_devices
        self._selected_device = chosen["index"]
        self._hardware = hw
        return chosen["index"], hw

    @staticmethod
    def _resolve_inference_from_cfg(cfg: config.AppConfig, models_dir: Path | None) -> InferenceConfig:
        available = discover_models(models_dir)
        meta = available.get(cfg.model)
        if meta is not None:
            engine = str(meta["engine"])
            shader_path = meta.get("shader_path")
            return InferenceConfig(
                model=cfg.model,
                engine=engine,
                noise=cfg.noise,
                threads=cfg.realcugan_threads,
                syncgap=cfg.syncgap,
                shader_path=shader_path,
            )
        return InferenceConfig(
            model=cfg.model,
            engine=config.infer_engine_from_model_id(cfg.model),
            noise=cfg.noise,
            threads=cfg.realcugan_threads,
            syncgap=cfg.syncgap,
        )

    def _effective_inference(self, *, allow_fallback: bool = False) -> tuple[InferenceConfig, dict[str, Any] | None]:
        """返回生效的推理配置；在自检场景下如当前模型已移除则安全回退到可用模型。"""
        if not allow_fallback:
            return self.inference, None
        available = discover_models(self.models_dir)
        if not available or self.inference.model in available:
            return self.inference, None
        fallback_id, fallback_meta, reason = resolve_available_model(self.inference.model, self.models_dir)
        if fallback_meta is None:
            return self.inference, None
        LOG.warning("%s", reason)
        fb_inf = InferenceConfig(
            model=fallback_id,
            engine=str(fallback_meta["engine"]),
            noise=self.cfg.noise if fallback_meta.get("supports_noise") else -1,
            threads=self.cfg.realcugan_threads,
            syncgap=self.cfg.syncgap,
            shader_path=fallback_meta.get("shader_path"),
        )
        return fb_inf, {
            "requested_model": self.inference.model,
            "selected_model": fallback_id,
            "engine": fb_inf.resolved_engine(),
            "reason": reason,
        }

    def _supported_scales_for(self, inf: InferenceConfig, default_scales: tuple[int, ...] = (2, 4)) -> tuple[int, ...]:
        available = discover_models(self.models_dir)
        meta = available.get(inf.model)
        if meta and meta.get("scales"):
            model_scales = tuple(int(s) for s in meta["scales"])
            inter = tuple(s for s in default_scales if s in model_scales)
            return inter or model_scales
        return default_scales

    def verify_weights(
        self,
        scales: tuple[int, ...] = (2, 4),
        *,
        inference: InferenceConfig | None = None,
    ) -> dict[str, str]:
        inf = inference or self.inference
        engine = inf.resolved_engine()
        if self.models_dir is None or not self.models_dir.is_dir():
            if engine == "libplacebo" and inf.shader_path and Path(inf.shader_path).is_file():
                p = Path(inf.shader_path)
                return {p.name: str(p)}
            raise EnvironmentError(
                "未找到 Video2X 模型目录，请设置 video2x_models_dir 或环境变量 VIDEO2X_MODELS_DIR"
            )
        verified: dict[str, str] = {}
        if engine == "libplacebo":
            if inf.shader_path:
                full = Path(inf.shader_path)
                if not full.is_file():
                    raise EnvironmentError(f"缺少 libplacebo 着色器文件：{full}")
                verified[full.name] = str(full)
                return verified
            for rel in inf.model_rel_paths(scales[0] if scales else 2):
                full = self.models_dir / rel
                if not full.is_file():
                    raise EnvironmentError(f"缺少 libplacebo 着色器文件：{full}")
                verified[rel.as_posix()] = str(full)
            return verified
        label = "Real-CUGAN" if engine == "realcugan" else "Real-ESRGAN"
        for scale in scales:
            for rel in inf.model_rel_paths(scale):
                full = self.models_dir / rel
                if not full.is_file():
                    raise EnvironmentError(f"缺少 {label} 模型权重文件：{full}")
                verified[rel.as_posix()] = str(full)
        return verified

    def check_vram(self) -> dict[str, Any] | None:
        _, hw = self.select_device()
        if hw.get("is_integrated"):
            LOG.info(
                "当前推理设备为核显（%s），使用系统共享内存，跳过 NVML 显存检查；AI 超分推理速度可能较慢",
                hw.get("name", "iGPU"),
            )
            return None
        vendor = hw.get("vendor")
        if vendor is not None and vendor != "NVIDIA":
            LOG.info(
                "当前推理设备为非 NVIDIA 显卡（%s，厂商：%s），跳过 NVML 显存检查",
                hw.get("name", "GPU"),
                vendor,
            )
            return None
        gpus, _nvidia_err = safe_query_nvidia_gpus(self.cfg.nvidia_smi_bin)
        if not gpus:
            LOG.info(
                "未获取到 nvidia-smi 显存信息（%s），跳过 NVML 显存检查",
                hw.get("name", "GPU"),
            )
            return None
        hw_dev_id = hw.get("device_id")
        current = next(
            (g for g in gpus if hw_dev_id is not None and hex(g["device_id"]) == hw_dev_id),
            gpus[0],
        )
        free_mib = current["free_mib"]
        if free_mib < self.cfg.min_free_vram_mib:
            msg = (
                f"GPU 当前可用显存 {free_mib} MiB，低于建议阈值 {self.cfg.min_free_vram_mib} MiB "
                f"({current['name']})"
            )
            if self.cfg.strict_vram_check:
                raise EnvironmentError(msg)
            LOG.warning("%s（已配置非严格模式，继续执行）", msg)
        return current

    def check(self, *, run_smoke_test: bool = False, scales: tuple[int, ...] = (2, 4)) -> dict[str, Any]:
        with phase("Video2X 与 GPU 后端自检"):
            version_out = self._run_video2x("--version").strip()
            self._version_text = version_out
            if not re.search(rf"Video2X\s+version\s+{re.escape(VIDEO2X_TARGET_VERSION)}\b", version_out, re.I):
                LOG.warning("检测到 Video2X 版本并非 %s：%s", VIDEO2X_TARGET_VERSION, version_out)
            device_idx, hw = self.select_device()
            eff_inf, model_fallback = self._effective_inference(allow_fallback=True)
            check_scales = self._supported_scales_for(eff_inf, scales)
            prev_inf = self.inference
            self.inference = eff_inf
            try:
                weights = self.verify_weights(check_scales, inference=eff_inf)
                vram = self.check_vram()
                if self._binary_hash is None and self.binary is not None:
                    self._binary_hash = sha256(self.binary)

                smoke_result: dict[str, Any] | None = None
                if run_smoke_test:
                    smoke_scale = 2 if 2 in check_scales else check_scales[0]
                    smoke_result = self._run_smoke_test(scale=smoke_scale)
            finally:
                self.inference = prev_inf

            vulkan_devices = self._public_vulkan_devices(device_idx)
            selected_info = next((d for d in vulkan_devices if d["selected"]), None)
            result: dict[str, Any] = {
                "available": True,
                "backend": self.name,
                "binary": str(self.binary),
                "version": version_out,
                "models_dir": str(self.models_dir),
                "selected_device": device_idx,
                "selected_device_info": selected_info,
                "vulkan_devices": vulkan_devices,
                "gpu": vram or hw,
                "weights_count": len(weights),
                "supports_pipe": self.supports_pipe,
                "checked_engine": eff_inf.resolved_engine(),
                "checked_model": eff_inf.model,
                "smoke_test": smoke_result,
            }
            if model_fallback is not None:
                result["model_fallback"] = model_fallback
            return result

    def _run_smoke_test(self, *, scale: int = 2) -> dict[str, Any]:
        self.cfg.runtime_path.mkdir(parents=True, exist_ok=True)
        with phase("Video2X 2 帧最小超分冒烟测试"), tempfile.TemporaryDirectory(
            prefix="framescale-smoke-", dir=str(self.cfg.runtime_path)
        ) as tmp:
            work = Path(tmp)
            in_nut = work / "smoke_in.nut"
            out_nut = work / "smoke_out.nut"
            size = (96, 64)
            fps = Fraction(24)
            pixels = size[0] * size[1]
            frame = bytes([16]) * pixels + bytes([128]) * (pixels // 2)
            with media.raw_nut_writer(in_nut, size, fps, cfg=self.cfg) as writer:
                writer.write(frame)
                writer.write(frame)
            started = time.monotonic()
            self.upscale_nut(in_nut, out_nut, scale, input_size=size)
            elapsed = time.monotonic() - started

            out_size = media.output_size(size, scale)
            out_bytes = media.frame_bytes(out_size)
            with media.raw_reader(out_nut, cfg=self.cfg) as reader:
                for _ in range(2):
                    media.read_frame(reader, out_bytes)
                if reader.read(1):
                    raise MediaError("冒烟测试返回了多余的帧")
            return {"passed": True, "scale": scale, "frames": 2, "elapsed_s": round(elapsed, 3)}

    def runtime_spec(self, scale: int) -> dict[str, Any]:
        engine = self.inference.resolved_engine()
        inf_dict: dict[str, Any] = {
            "engine": engine,
            "model": self.inference.model,
            "scale": scale,
        }
        if engine == "realcugan":
            inf_dict["noise"] = self.inference.noise
            inf_dict["threads"] = self.inference.threads
            inf_dict["syncgap"] = self.inference.syncgap
        elif engine == "libplacebo":
            inf_dict["shader"] = self.inference.shader_identifier()
            if self.inference.shader_path:
                inf_dict["shader_path"] = self.inference.shader_path
        return {
            "backend": self.name,
            "engine": engine,
            "binary": str(self.binary) if self.binary else None,
            "version": self._version_text or VIDEO2X_TARGET_VERSION,
            "binary_sha256": self._binary_hash,
            "models_dir": str(self.models_dir) if self.models_dir else None,
            "inference": inf_dict,
            "hardware": self._hardware,
            "transport_mode": self.cfg.transport_mode,
        }

    def checkpoint_spec(self, scale: int) -> dict[str, Any]:
        engine = self.inference.resolved_engine()
        if engine == "realesrgan":
            return {
                "backend": self.name,
                "version": VIDEO2X_TARGET_VERSION,
                "scale": scale,
                "engine": "realesrgan",
                "model": self.inference.model,
            }
        if engine == "libplacebo":
            return {
                "backend": self.name,
                "version": VIDEO2X_TARGET_VERSION,
                "scale": scale,
                "engine": "libplacebo",
                "model": self.inference.model,
                "shader": self.inference.shader_identifier(),
            }
        return {
            "backend": self.name,
            "version": VIDEO2X_TARGET_VERSION,
            "scale": scale,
            "engine": "realcugan",
            "model": self.inference.model,
            "noise": self.inference.noise,
            "syncgap": self.inference.syncgap,
        }

    def _resolve_shader_arg(self) -> str:
        if self.inference.shader_path:
            p = Path(self.inference.shader_path)
            if p.is_file():
                return str(p)
        if self.models_dir is not None:
            fname = (
                self.inference.model
                if self.inference.model.lower().endswith(".glsl")
                else f"{self.inference.model}.glsl"
            )
            direct = self.models_dir / "libplacebo" / fname
            if direct.is_file():
                return str(direct)
            available = discover_models(self.models_dir)
            meta = available.get(self.inference.model)
            if meta and meta.get("shader_path"):
                return str(meta["shader_path"])
        return self.inference.model

    def _resolve_input_size(self, source: Path | str, input_size: tuple[int, int] | None) -> tuple[int, int]:
        if input_size is not None and len(input_size) == 2 and input_size[0] > 0 and input_size[1] > 0:
            return int(input_size[0]), int(input_size[1])
        src_path = Path(source)
        if src_path.is_file():
            info = media.describe(src_path, cfg=self.cfg)
            stream = media.video_stream(info)
            w, h = int(stream["width"]), int(stream["height"])
            if w > 0 and h > 0:
                return w, h
        raise EnvironmentError(f"libplacebo 引擎需要有效的输入宽高以计算输出分辨率：{source}")

    def build_inference_args(
        self,
        source: Path | str,
        target: Path | str,
        scale: int,
        *,
        pix_fmt: str = "yuv420p",
        input_size: tuple[int, int] | None = None,
        resolve_paths: bool = True,
    ) -> list[str]:
        device_idx, _ = self.select_device()
        self.verify_weights((scale,))
        self.check_vram()
        src_str = str(Path(source).resolve()) if resolve_paths else str(source)
        dst_str = str(Path(target).resolve()) if resolve_paths else str(target)
        engine = self.inference.resolved_engine()
        args = [
            str(self.binary),
            "-i",
            src_str,
            "-o",
            dst_str,
        ]
        if engine == "realcugan":
            args += [
                "-p",
                "realcugan",
                "-s",
                str(scale),
                "--device",
                str(device_idx),
                "--hwaccel",
                "none",
                "--realcugan-model",
                self.inference.model,
                "--realcugan-threads",
                str(self.inference.threads),
                "--realcugan-syncgap",
                str(self.inference.syncgap),
            ]
            if self.inference.noise != -1:
                args += ["--noise-level", str(self.inference.noise)]
        elif engine == "realesrgan":
            args += [
                "-p",
                "realesrgan",
                "-s",
                str(scale),
                "--device",
                str(device_idx),
                "--hwaccel",
                "none",
                "--realesrgan-model",
                self.inference.model,
            ]
        elif engine == "libplacebo":
            in_w, in_h = self._resolve_input_size(source, input_size)
            out_w, out_h = media.output_size((in_w, in_h), scale)
            args += [
                "-p",
                "libplacebo",
                "-w",
                str(out_w),
                "-h",
                str(out_h),
                "--device",
                str(device_idx),
                "--hwaccel",
                "none",
                "--libplacebo-shader",
                self._resolve_shader_arg(),
            ]
        else:
            raise EnvironmentError(f"不支持的超分引擎：{engine}")
        args += [
            "-c",
            "rawvideo",
            "--pix-fmt",
            pix_fmt,
            "--no-copy-streams",
            "--gop-size",
            "1",
            "--max-b-frames",
            "0",
            "--thread-count",
            "1",
            "--no-progress",
            "--log-level",
            "info",
        ]
        return args

    def open_stream(
        self,
        size: tuple[int, int],
        fps: Fraction,
        scale: int,
        *,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
    ) -> UpscaleStreamSession:
        return Video2XStreamSession(
            self,
            size,
            fps,
            scale,
            pause_event=pause_event,
            cancel_event=cancel_event,
        )

    def upscale_nut(
        self,
        input_nut: Path,
        output_nut: Path,
        scale: int,
        *,
        pix_fmt: str = "yuv420p",
        input_size: tuple[int, int] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
    ) -> None:
        if self.binary is None or self.models_dir is None:
            raise EnvironmentError("Video2X 或模型目录未配置")
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("Video2X 超分已取消")
        if pause_event is not None and pause_event.is_set():
            raise PausedError("Video2X 超分已暂停")
        args = self.build_inference_args(input_nut, output_nut, scale, pix_fmt=pix_fmt, input_size=input_size)
        cwd = str(self.models_dir.parent)
        kwargs: dict[str, Any] = {"creationflags": SUBPROCESS_FLAGS} if os.name == "nt" else {}
        LOG.info("启动 Video2X x%s 超分：%s", scale, input_nut.name)
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
        chunks: list[bytes] = []

        def _drain():
            assert proc.stdout is not None
            while chunk := proc.stdout.read(8192):
                chunks.append(chunk)

        drainer = threading.Thread(target=_drain, daemon=True)
        drainer.start()
        try:
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process(proc)
                    raise CancelledError("Video2X 超分已取消")
                if pause_event is not None and pause_event.is_set():
                    _terminate_process(proc)
                    raise PausedError("Video2X 超分已暂停")
                time.sleep(0.05)
            drainer.join(timeout=5)
        finally:
            if proc.stdout is not None:
                proc.stdout.close()

        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("Video2X 超分已取消")
        if pause_event is not None and pause_event.is_set():
            raise PausedError("Video2X 超分已暂停")

        text = b"".join(chunks).decode("utf-8", "replace")
        LOG.debug("Video2X x%s (exit=%s)\n%s", scale, proc.returncode, text[-4000:])
        self.check_inference(proc.returncode, text, scale)
        if not output_nut.is_file() or output_nut.stat().st_size == 0:
            raise EnvironmentError(f"Video2X 未生成有效的输出文件：{output_nut}")

    @staticmethod
    def check_inference(returncode: int, text: str, scale: int) -> None:
        has_error = bool(
            re.search(
                r"\[(?:error|critical)\]|\bfailed\b|vk\w+.*(?:error|returned -\d+)"
                r"|fallback|llvmpipe|out of memory",
                text,
                re.I,
            )
        )
        # Video2X 6.4.0 Windows Qt6 构建在完成所有帧并写出 Summary 后，
        # 进程退出销毁 Vulkan/ncnn 全局对象时可能触发 0xC0000005 (3221225477)。
        # 仅在明确出现成功摘要且无任何错误/回退日志时放行，并由后续逐帧读取兜底校验完整性。
        win_teardown_ok = (
            os.name == "nt"
            and returncode in (3221225477, -1073741819)
            and not has_error
            and "Video processed successfully" in text
            and "====== Video2X Processing summary ======" in text
            and "Total frames processed:" in text
            and "Output written to:" in text
        )
        if win_teardown_ok:
            LOG.warning("Video2X x%s 已完成输出但在进程退出清理阶段返回 %s，将由后续逐帧读取校验完整性", scale, returncode)
            return
        if returncode or has_error:
            raise EnvironmentError(f"Video2X x{scale} 超分失败 (exit={returncode})：{text[-2500:]}")


class MockStreamSession(UpscaleStreamSession):
    """基于 FFmpeg rawvideo stdin/stdout 的流式 Mock 超分会话（支持可控延迟与暂停/取消钩子）。"""

    def __init__(
        self,
        backend: MockUpscaleBackend,
        size: tuple[int, int],
        fps: Fraction,
        scale: int,
        *,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.backend = backend
        self.cfg = backend.cfg
        self.scale = scale
        self.in_frame_bytes = media.frame_bytes(size)
        self.out_frame_bytes = media.frame_bytes(media.output_size(size, scale))
        self.pause_event = pause_event
        self.cancel_event = cancel_event
        self._abort_event = threading.Event()
        self._aborted = False
        self._closed = False
        self._input_finished = False
        self._frames_written = 0
        self._frames_read = 0

        kwargs: dict[str, Any] = {"creationflags": SUBPROCESS_FLAGS} if os.name == "nt" else {}
        self._proc = subprocess.Popen(
            [
                *media.ffmpeg_base(self.cfg),
                *media.raw_args(size, fps),
                "-vf",
                f"scale=iw*{scale}:ih*{scale}:flags=neighbor",
                "-fps_mode",
                "passthrough",
                "-c:v",
                "rawvideo",
                "-pix_fmt",
                "+yuv420p",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
        self._watcher = threading.Thread(target=self._watch_events, daemon=True, name="mock-stream-watch")
        self._watcher.start()

    def _raise_if_stopped(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise CancelledError("Mock 流式超分已取消")
        if self.pause_event is not None and self.pause_event.is_set():
            raise PausedError("Mock 流式超分已暂停")

    def _watch_events(self) -> None:
        while not self._abort_event.is_set() and self._proc.poll() is None:
            if (self.cancel_event is not None and self.cancel_event.is_set()) or (
                self.pause_event is not None and self.pause_event.is_set()
            ):
                self.abort("control_event")
                return
            self._abort_event.wait(0.02)

    def write_frame(self, raw_yuv420p: bytes) -> None:
        self._raise_if_stopped()
        if len(raw_yuv420p) != self.in_frame_bytes:
            raise MediaError(f"Mock 流式写入帧字节数不匹配：{len(raw_yuv420p)}/{self.in_frame_bytes}")
        if self.backend.delay_per_frame_s > 0:
            deadline = time.monotonic() + self.backend.delay_per_frame_s
            while time.monotonic() < deadline:
                self._raise_if_stopped()
                time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        if self.backend.on_frame_hook is not None:
            self.backend.on_frame_hook(self._frames_written)
            self._raise_if_stopped()
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(raw_yuv420p)
            self._proc.stdin.flush()
            self._frames_written += 1
        except (BrokenPipeError, OSError) as exc:
            self._raise_if_stopped()
            raise EnvironmentError(f"Mock 流式写入失败：{exc}") from exc

    def finish_input(self) -> None:
        if self._input_finished:
            return
        self._input_finished = True
        if self._proc.stdin is not None:
            try:
                self._proc.stdin.close()
            except Exception:
                pass

    def read_frame(self) -> bytes | None:
        self._raise_if_stopped()
        assert self._proc.stdout is not None
        buf = bytearray()
        while len(buf) < self.out_frame_bytes:
            try:
                part = self._proc.stdout.read(self.out_frame_bytes - len(buf))
            except OSError:
                part = b""
            if not part:
                break
            buf.extend(part)
        if not buf:
            self._raise_if_stopped()
            return None
        if len(buf) != self.out_frame_bytes:
            self._raise_if_stopped()
            raise EnvironmentError(f"Mock 流式输出帧被截断：{len(buf)}/{self.out_frame_bytes}")
        self._frames_read += 1
        self.backend.stream_frames += 1
        return bytes(buf)

    def abort(self, reason: str = "aborted") -> None:
        if self._aborted and self._abort_event.is_set():
            return
        self._aborted = True
        self._abort_event.set()
        _terminate_process(self._proc)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.finish_input()
            self._abort_event.set()
            self._watcher.join(timeout=2.0)
            if self._proc.poll() is None:
                try:
                    self._proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    _terminate_process(self._proc)
            err_text = ""
            if self._proc.stderr is not None:
                try:
                    err_text = self._proc.stderr.read().decode("utf-8", "replace")
                except Exception:
                    pass
        finally:
            _close_proc_pipes(self._proc)

        self._raise_if_stopped()
        if not self._aborted and self._proc.returncode:
            raise EnvironmentError(f"Mock 流式 FFmpeg 失败 ({self._proc.returncode})：{err_text[-1000:]}")


class MockUpscaleBackend(UpscaleBackend):
    """基于 FFmpeg 最近邻缩放的确定性 Mock 超分后端（支持分块与流式两种模式）。"""

    name = "MockFFmpeg/Scale"

    def __init__(
        self,
        cfg: config.AppConfig | None = None,
        *,
        delay_per_chunk_s: float = 0.0,
        delay_per_frame_s: float = 0.0,
        supports_pipe: bool = False,
        on_frame_hook: Callable[[int], None] | None = None,
    ) -> None:
        self.cfg = cfg or config.AppConfig()
        self.delay_per_chunk_s = delay_per_chunk_s
        self.delay_per_frame_s = delay_per_frame_s
        self.supports_pipe = supports_pipe
        self.on_frame_hook = on_frame_hook
        self.calls: list[dict[str, Any]] = []
        self.stream_sessions: int = 0
        self.stream_frames: int = 0

    def check(self, *, run_smoke_test: bool = False, scales: tuple[int, ...] = (2, 4)) -> dict[str, Any]:
        return {
            "available": True,
            "backend": self.name,
            "scales": list(scales),
            "supports_pipe": self.supports_pipe,
            "smoke_test": {"passed": True} if run_smoke_test else None,
        }

    def runtime_spec(self, scale: int) -> dict[str, Any]:
        return {"backend": self.name, "scale": scale}

    def checkpoint_spec(self, scale: int) -> dict[str, Any]:
        engine = config.infer_engine_from_model_id(self.cfg.model)
        if engine == "realesrgan":
            return {
                "backend": self.name,
                "version": "mock-1",
                "scale": scale,
                "engine": "realesrgan",
                "model": self.cfg.model,
            }
        if engine == "libplacebo":
            return {
                "backend": self.name,
                "version": "mock-1",
                "scale": scale,
                "engine": "libplacebo",
                "model": self.cfg.model,
                "shader": self.cfg.model[:-5] if self.cfg.model.lower().endswith(".glsl") else self.cfg.model,
            }
        return {
            "backend": self.name,
            "version": "mock-1",
            "scale": scale,
            "model": self.cfg.model,
            "noise": self.cfg.noise,
            "syncgap": self.cfg.syncgap,
        }

    def open_stream(
        self,
        size: tuple[int, int],
        fps: Fraction,
        scale: int,
        *,
        pause_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
    ) -> UpscaleStreamSession:
        self.stream_sessions += 1
        return MockStreamSession(
            self,
            size,
            fps,
            scale,
            pause_event=pause_event,
            cancel_event=cancel_event,
        )

    def upscale_nut(
        self,
        input_nut: Path,
        output_nut: Path,
        scale: int,
        *,
        pix_fmt: str = "yuv420p",
        input_size: tuple[int, int] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("Mock 超分已取消")
        if pause_event is not None and pause_event.is_set():
            raise PausedError("Mock 超分已暂停")
        if self.delay_per_chunk_s > 0:
            deadline = time.monotonic() + self.delay_per_chunk_s
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError("Mock 推理已取消")
                if pause_event is not None and pause_event.is_set():
                    raise PausedError("Mock 推理已暂停")
                time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        if self.on_frame_hook is not None:
            self.on_frame_hook(len(self.calls))
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError("Mock 推理已取消")
            if pause_event is not None and pause_event.is_set():
                raise PausedError("Mock 推理已暂停")
        self.calls.append({"input": str(input_nut), "output": str(output_nut), "scale": scale, "pix_fmt": pix_fmt})
        command(
            [
                *media.ffmpeg_base(self.cfg),
                "-y",
                "-i",
                input_nut,
                "-vf",
                f"scale=iw*{scale}:ih*{scale}:flags=neighbor",
                "-fps_mode",
                "passthrough",
                "-c:v",
                "rawvideo",
                "-pix_fmt",
                f"+{pix_fmt}",
                "-f",
                "nut",
                output_nut,
            ],
            error=EnvironmentError,
            timeout=120,
        )


def create_backend(cfg: config.AppConfig, *, use_mock: bool = False) -> UpscaleBackend:
    if use_mock:
        return MockUpscaleBackend(cfg)
    return Video2XBackend(cfg)


def _discover_realcugan_entries(models_dir: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    root = models_dir / "realcugan"
    if not root.is_dir():
        return result
    usage_to_noise = {
        "conservative": -1,
        "no-denoise": 0,
        "denoise1x": 1,
        "denoise2x": 2,
        "denoise3x": 3,
    }
    pattern = re.compile(r"^up([234])x-(conservative|no-denoise|denoise[123]x)\.param$")
    for model_name in config.REALCUGAN_MODELS:
        model_dir = root / model_name
        if not model_dir.is_dir():
            continue
        scales_map: dict[int, list[int]] = {}
        for param_file in sorted(model_dir.glob("*.param")):
            m = pattern.match(param_file.name)
            if not m:
                continue
            if not param_file.with_suffix(".bin").is_file():
                continue
            scale_val = int(m.group(1))
            noise_val = usage_to_noise[m.group(2)]
            scales_map.setdefault(scale_val, []).append(noise_val)
        if scales_map:
            meta = _REALCUGAN_META.get(model_name, {"label": model_name, "order": 50})
            result[model_name] = {
                "id": model_name,
                "engine": "realcugan",
                "group": _ENGINE_GROUP_LABELS["realcugan"],
                "label": meta["label"],
                "order": int(meta["order"]),
                "scales": sorted(scales_map.keys()),
                "noise_by_scale": {str(s): sorted(noises) for s, noises in sorted(scales_map.items())},
                "supports_noise": True,
                "hint_key": meta.get("hint_key"),
            }
    return result


def _short_realesrgan_label(model_id: str) -> str:
    meta = _REALESRGAN_META.get(model_id)
    if meta:
        return str(meta["label"])
    for prefix in ("realesrgan-", "realesr-"):
        if model_id.startswith(prefix) and len(model_id) > len(prefix):
            return model_id[len(prefix) :]
    return model_id


def _discover_realesrgan_entries(models_dir: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    root = models_dir / "realesrgan"
    if not root.is_dir():
        return result
    pattern = re.compile(r"^(.+)-x([234])\.param$")
    grouped: dict[str, set[int]] = {}
    for param_file in sorted(root.glob("*.param")):
        m = pattern.match(param_file.name)
        if not m:
            continue
        if not param_file.with_suffix(".bin").is_file():
            continue
        model_id = m.group(1)
        scale_val = int(m.group(2))
        if not config.is_valid_model_id(model_id):
            continue
        grouped.setdefault(model_id, set()).add(scale_val)
    extra_idx = 0
    for model_id in sorted(
        grouped.keys(),
        key=lambda mid: (int(_REALESRGAN_META.get(mid, {}).get("order", 150)), mid.lower()),
    ):
        scales = sorted(grouped[model_id])
        meta = _REALESRGAN_META.get(model_id)
        order = int(meta["order"]) if meta else 150 + extra_idx
        if not meta:
            extra_idx += 1
        hint_key = meta.get("hint_key") if meta else None
        result[model_id] = {
            "id": model_id,
            "engine": "realesrgan",
            "group": _ENGINE_GROUP_LABELS["realesrgan"],
            "label": _short_realesrgan_label(model_id),
            "order": order,
            "scales": scales,
            "noise_by_scale": {},
            "supports_noise": False,
            "hint_key": hint_key,
        }
    return result


def _discover_libplacebo_entries(models_dir: Path, existing_ids: set[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    root = models_dir / "libplacebo"
    if not root.is_dir():
        return result
    shader_files = sorted(
        (p for p in root.rglob("*.glsl") if p.is_file()),
        key=lambda p: (
            int(_LIBPLACEBO_META.get(p.stem, {}).get("order", 260)),
            p.stem.lower(),
            p.as_posix().lower(),
        ),
    )
    extra_idx = 0
    for shader_file in shader_files:
        stem = shader_file.stem
        model_id = (
            stem
            if config.is_valid_model_id(stem) and stem not in existing_ids and stem not in result
            else f"libplacebo:{stem}"
        )
        if not config.is_valid_model_id(model_id) or model_id in existing_ids or model_id in result:
            continue
        meta = _LIBPLACEBO_META.get(stem)
        order = int(meta["order"]) if meta else 260 + extra_idx
        if not meta:
            extra_idx += 1
        result[model_id] = {
            "id": model_id,
            "engine": "libplacebo",
            "group": _ENGINE_GROUP_LABELS["libplacebo"],
            "label": str(meta["label"]) if meta else stem,
            "order": order,
            "scales": [2, 3, 4],
            "noise_by_scale": {},
            "supports_noise": False,
            "hint_key": meta.get("hint_key") if meta else None,
            "shader_path": str(shader_file.resolve()),
        }
    return result


def discover_models(models_dir: Path | None) -> dict[str, dict[str, Any]]:
    """统一扫描本地 models 目录，返回 Real-CUGAN / Real-ESRGAN / libplacebo 实际可用模型。"""
    result: dict[str, dict[str, Any]] = {}
    if models_dir is None or not Path(models_dir).is_dir():
        return result
    base = Path(models_dir)
    rc = _discover_realcugan_entries(base)
    re_entries = _discover_realesrgan_entries(base)
    lp = _discover_libplacebo_entries(base, set(rc.keys()) | set(re_entries.keys()))
    result.update(rc)
    result.update(re_entries)
    result.update(lp)
    return result


def build_model_groups(models: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """将可用模型字典按引擎分组并按稳定顺序排列。"""
    by_engine: dict[str, list[dict[str, Any]]] = {e: [] for e in config.SUPPORTED_ENGINES}
    for model_id, meta in models.items():
        engine = str(meta.get("engine") or config.infer_engine_from_model_id(model_id))
        if engine not in by_engine:
            by_engine[engine] = []
        by_engine[engine].append({"id": model_id, **meta})
    groups: list[dict[str, Any]] = []
    for engine in sorted(by_engine.keys(), key=lambda e: config.ENGINE_ORDER.get(e, 99)):
        items = sorted(by_engine[engine], key=lambda item: (int(item.get("order", 999)), str(item["id"]).lower()))
        if not items:
            continue
        groups.append(
            {
                "engine": engine,
                "label": _ENGINE_GROUP_LABELS.get(engine, engine),
                "models": items,
            }
        )
    return groups


def resolve_available_model(
    requested_model: str,
    models_dir: Path | None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """当已保存或指定的模型未安装/已移除时，安全回退至默认可用模型。"""
    available = discover_models(models_dir)
    if not available:
        return requested_model, None, None
    if requested_model in available:
        return requested_model, available[requested_model], None
    if config.REALCUGAN_MODEL in available:
        fb_id = config.REALCUGAN_MODEL
    else:
        ordered = sorted(available.values(), key=lambda item: (int(item.get("order", 999)), str(item["id"]).lower()))
        fb_id = str(ordered[0]["id"])
    reason = f"模型 {requested_model!r} 当前未安装或已移除，已安全回退到可用模型 {fb_id!r}"
    return fb_id, available[fb_id], reason


def discover_realcugan_models(models_dir: Path | None) -> dict[str, Any]:
    """兼容旧接口：扫描本地 models/realcugan 目录，返回各模型实际可用的放大倍率与降噪等级。"""
    if models_dir is None or not Path(models_dir).is_dir():
        return {}
    entries = _discover_realcugan_entries(Path(models_dir))
    return {
        model_id: {
            "scales": list(meta["scales"]),
            "noise_by_scale": dict(meta["noise_by_scale"]),
        }
        for model_id, meta in entries.items()
    }


def experimental_named_pipe_path(prefix: str = "framescale") -> str:
    """Windows Named Pipe 路径辅助。"""
    if os.name != "nt":
        raise EnvironmentError("Named Pipe 仅适用于 Windows")
    return rf"\\.\pipe\{prefix}-{uuid.uuid4().hex}"
