"""FrameScale 桌面端入口（pywebview + 本地 FastAPI 静态前端）。"""
from __future__ import annotations

import time

_PROCESS_STARTED_AT = time.monotonic()

import argparse
import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import multiprocessing
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _src_root = str(Path(__file__).resolve().parent.parent)
    if _src_root not in sys.path:
        sys.path.insert(0, _src_root)

from framescale import config
from framescale import updater
from framescale import version

LOG = logging.getLogger("framescale.desktop")

SPLASH_STATUS_UNPACKING = "正在解压运行环境…"
SPLASH_STATUS_INITIAL = "正在初始化运行环境…"
SPLASH_STATUS_MODULES = "正在加载核心模块…"
SPLASH_STATUS_SERVICE = "正在启动本地服务…"
SPLASH_STATUS_WINDOW = "正在准备桌面窗口…"
SPLASH_STATUS_OPENING = "正在打开主窗口…"
SPLASH_FALLBACK_TIMEOUT_S = 20.0
SPLASH_UI_READY_FALLBACK_S = 2.5

_DESKTOP_FALLBACK_MESSAGES: dict[str, str] = {
    "desktop.splash.unpacking": SPLASH_STATUS_UNPACKING,
    "desktop.splash.initial": SPLASH_STATUS_INITIAL,
    "desktop.splash.modules": SPLASH_STATUS_MODULES,
    "desktop.splash.service": SPLASH_STATUS_SERVICE,
    "desktop.splash.window": SPLASH_STATUS_WINDOW,
    "desktop.splash.opening": SPLASH_STATUS_OPENING,
    "desktop.file_dialog.all_media": "视频与图片 ({patterns})",
    "desktop.file_dialog.videos": "视频文件 ({patterns})",
    "desktop.file_dialog.images": "图片文件 ({patterns})",
    "desktop.file_dialog.all_files": "所有文件 (*.*)",
    "desktop.drop.cannot_read_folder": "无法读取文件夹",
    "desktop.drop.no_supported_in_folder": "文件夹内未找到受支持的视频或图片文件",
    "desktop.drop.unsupported_ext": "不支持 {ext} 格式",
    "desktop.drop.unsupported_format": "不支持的文件格式",
    "desktop.drop.path_not_found": "路径不存在或无法访问",
    "desktop.drop.path_inaccessible": "无法访问路径",
    "desktop.review_window_title_with_name": "帧复查 - {name} | FrameScale",
    "desktop.review_window_title": "帧复查 | FrameScale",
    "desktop.after_complete.unsupported_action": "不支持的操作：{action}",
    "desktop.after_complete.service_not_ready": "本地服务未就绪",
    "desktop.error.pywebview_missing": "未安装桌面窗口组件（pywebview）。请先安装桌面端依赖后重试。",
    "desktop.error.startup_failed_title": "FrameScale 启动失败",
    "desktop.error.startup_failed_detail": "桌面端启动失败：{error}",
    "desktop.error.log_file_line": "日志文件：{path}",
    "desktop.error.webview2_missing_title": "FrameScale 缺少运行环境",
    "desktop.error.webview2_missing_body": "未检测到可用的 Microsoft Edge WebView2 运行时，FrameScale 无法正常显示界面。\n\n常见于精简版 Windows、Windows 10 LTSC、Windows 沙盒或组件损坏的环境。请安装或修复 WebView2 运行时后重新启动 FrameScale。\n\n官方下载地址：{url}",
    "desktop.error.webview2_init_failed_detail": "检测详情：{detail}",
    "desktop.error.webview2_open_download_prompt": "是否立即在浏览器中打开微软 WebView2 官方下载页面？",
    "desktop.update.preparing": "正在准备更新…",
    "desktop.update.applying": "正在应用更新…",
    "desktop.update.launching": "正在启动新版本…",
    "desktop.update.failed_title": "FrameScale 更新失败",
    "desktop.update.failed_body": "未能完成更新，已尝试恢复旧版本。",
}

_LOCALE_CACHE: dict[tuple[str, str], dict[str, str]] = {}
_LOCALE_LOCK = threading.Lock()


def resolve_locales_dir() -> Path:
    """解析多语言词典目录（兼容源码运行与 PyInstaller 冻结态 _MEIPASS）。"""
    candidate = config.resolve_bundle_root() / "frontend" / "locales"
    if candidate.is_dir():
        return candidate
    return config.FRONTEND_DIR / "locales"


def resolve_app_icon_path() -> Path | None:
    """解析应用 Windows ICO 图标路径（兼容源码运行与 PyInstaller 冻结态）。"""
    for candidate in (
        config.resolve_bundle_root() / "assets" / "icon.ico",
        config.REPO_ROOT / "assets" / "icon.ico",
    ):
        if candidate.is_file():
            return candidate
    return None


def _set_windows_app_user_model_id(app_id: str = "FrameScale.Desktop") -> bool:
    """显式设置 Windows AppUserModelID，确保任务栏分组与固定图标与 EXE 一致。"""
    if os.name != "nt":
        return False
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        return int(shell32.SetCurrentProcessExplicitAppUserModelID(app_id)) == 0
    except Exception as exc:
        LOG.debug("设置 Windows AppUserModelID 失败：%s", exc)
        return False


def _acquire_app_mutex(mutex_name: str = version.APP_MUTEX_NAME) -> int | None:
    """在 Windows 下创建命名互斥量，供 Inno Setup AppMutex 检测正在运行的实例。"""
    if os.name != "nt" or not mutex_name:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        return int(handle) if handle else None
    except Exception as exc:
        LOG.debug("创建应用互斥量失败 (%s)：%s", mutex_name, exc)
        return None


def _release_app_mutex(handle: int | None) -> None:
    """释放 Windows 命名互斥量句柄。"""
    if os.name != "nt" or not handle:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception as exc:
        LOG.debug("释放应用互斥量失败：%s", exc)


def _apply_window_icon(form: Any, icon_path: Path | None = None) -> bool:
    """在 WinForms 窗口上应用统一 ICO 图标，保证标题栏/任务栏/Alt+Tab 视觉一致。"""
    if os.name != "nt" or form is None:
        return False
    target = icon_path if icon_path is not None else resolve_app_icon_path()
    if target is None or not target.is_file():
        return False
    try:
        from System import Action
        from System.Drawing import Icon

        def _apply() -> None:
            form.Icon = Icon(str(target))
            form.ShowIcon = True

        if getattr(form, "InvokeRequired", False):
            form.Invoke(Action(_apply))
        else:
            _apply()
        return True
    except Exception as exc:
        LOG.debug("设置窗口图标失败 (%s)：%s", target, exc)
        return False


def load_locale_messages(lang: str | None = None, *, locales_dir: Path | None = None) -> dict[str, str]:
    """加载指定语言的 JSON 词典；读取失败时静默返回空字典。"""
    code = config.normalize_language(lang)
    base_dir = locales_dir or resolve_locales_dir()
    cache_key = (str(base_dir), code)
    with _LOCALE_LOCK:
        cached = _LOCALE_CACHE.get(cache_key)
        if cached is not None:
            return cached
    target = base_dir / f"{code}.json"
    loaded: dict[str, str] = {}
    try:
        if target.is_file():
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                loaded = {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
    except Exception as exc:
        LOG.debug("读取语言词典失败 (%s)：%s", target, exc)
    with _LOCALE_LOCK:
        _LOCALE_CACHE[cache_key] = loaded
    return loaded


def resolve_desktop_language(
    cfg: config.AppConfig | None = None,
    config_path: Path | None = None,
) -> str:
    """获取当前保存的界面语言；配置缺失或读取失败时静默回退至 zh-CN。"""
    if cfg is not None:
        return config.normalize_language(getattr(cfg, "language", None))
    path = config_path or (config.resolve_app_root() / config.DEFAULT_CONFIG_FILENAME)
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return config.normalize_language(data.get("language"))
    except Exception:
        pass
    return config.DEFAULT_LANGUAGE


def t_desktop(key: str, lang: str | None = None, **kwargs: Any) -> str:
    """桌面端文案翻译（缺失键自动回退至 zh-CN 词典及内置兜底文案）。"""
    code = config.normalize_language(lang)
    messages = load_locale_messages(code)
    template = messages.get(key)
    if template is None and code != config.DEFAULT_LANGUAGE:
        template = load_locale_messages(config.DEFAULT_LANGUAGE).get(key)
    if template is None:
        template = _DESKTOP_FALLBACK_MESSAGES.get(key, key)
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except Exception:
        return template


def _build_review_window_title(title: str = "", lang: str | None = None) -> str:
    clean = str(title or "").strip()
    if clean:
        return t_desktop("desktop.review_window_title_with_name", lang, name=clean)
    return t_desktop("desktop.review_window_title", lang)


def build_update_transition_texts(lang: str | None = None) -> dict[str, str]:
    """生成应用更新替换过渡小框所需的多语言文案。"""
    return {
        "title": "FrameScale",
        "preparing": t_desktop("desktop.update.preparing", lang),
        "applying": t_desktop("desktop.update.applying", lang),
        "launching": t_desktop("desktop.update.launching", lang),
        "failed_title": t_desktop("desktop.update.failed_title", lang),
        "failed_body": t_desktop("desktop.update.failed_body", lang),
    }


def _resolve_webview_storage_path(cfg: config.AppConfig) -> Path | None:
    """返回持久化的 WebView2 UserDataFolder，避免每次启动重建临时冷缓存。"""
    candidates: list[Path] = []
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidates.append(Path(local_app_data) / "FrameScale" / "webview")
    candidates.append(cfg.data_path / "webview")
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except OSError as exc:
            LOG.debug("创建 WebView2 缓存目录失败 (%s)：%s", candidate, exc)
    return None


class SplashScreenController:
    """安全封装冻结态 ``pyi_splash``；源码运行或模块缺失时静默降级。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._module: Any | None = None
        self._import_attempted = False
        self._closed = False
        self._stage = -1

    def _load_module(self) -> Any | None:
        if self._import_attempted:
            return self._module
        self._import_attempted = True
        try:
            import pyi_splash as splash_module  # type: ignore[import-not-found]
        except (ImportError, ModuleNotFoundError):
            return None
        except Exception as exc:
            LOG.debug("加载 pyi_splash 失败，已降级为无启动图模式：%s", exc)
            return None
        self._module = splash_module
        return splash_module

    def update_text(self, message: str) -> bool:
        """更新启动图状态文字；任何缺失或 IPC 异常均不影响主流程。"""
        with self._lock:
            if self._closed:
                return False
            module = self._load_module()
            if module is None:
                return False
            try:
                module.update_text(str(message))
                return True
            except Exception as exc:
                LOG.debug("更新启动图文字失败，已忽略：%s", exc)
                return False

    def update_stage(self, stage: int, message: str) -> bool:
        """仅在阶段单调前进时更新文字，避免并行线程让状态回退。"""
        with self._lock:
            if stage < self._stage:
                return False
            self._stage = stage
            return self.update_text(message)

    def close(self) -> bool:
        """关闭启动图；重复调用与非冻结态均安全返回。"""
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            module = self._load_module()
            if module is None:
                return False
            try:
                module.close()
                return True
            except Exception as exc:
                LOG.debug("关闭启动图失败，已忽略：%s", exc)
                return False


_SPLASH = SplashScreenController()


def _splash_update_text(message: str, *, stage: int | None = None) -> bool:
    if stage is None:
        return _SPLASH.update_text(message)
    return _SPLASH.update_stage(stage, message)


def _splash_close() -> bool:
    return _SPLASH.close()


class ColdStartTrace:
    """记录桌面端冷启动关键阶段相对桌面模块加载时刻的耗时。"""

    def __init__(self, started_at: float | None = None) -> None:
        self._started_at = _PROCESS_STARTED_AT if started_at is None else started_at
        self._lock = threading.Lock()

    def mark(self, stage: str, label: str, *, at: float | None = None) -> float:
        now = time.monotonic() if at is None else at
        elapsed_ms = max(0.0, (now - self._started_at) * 1000.0)
        with self._lock:
            LOG.info("冷启动打点 [%s] %s：+%.1f ms", stage, label, elapsed_ms)
        return elapsed_ms

# Windows 11 DWM & Win32 frameless window constants
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_DEFAULT = 0
DWMWCP_DONOTROUND = 1
DWMWCP_ROUND = 2
DWMWA_BORDER_COLOR = 34
DWMWA_COLOR_NONE = 0xFFFFFFFE
DWMWA_BORDER_COLOR_DARK = 0x003B291E  # #1e293b in Win32 COLORREF (0x00BBGGRR)
DWMWA_BORDER_COLOR_LIGHT = 0x00E1D5CB  # #cbd5e1 in Win32 COLORREF (0x00BBGGRR)
_THEME_TRANSITION_DURATION_S = 0.44
_THEME_TRANSITION_FRAME_S = 1.0 / 60.0

GWL_STYLE = -16
GWLP_WNDPROC = -4
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
WM_GETMINMAXINFO = 0x0024
WM_NCDESTROY = 0x0082
WM_NCCALCSIZE = 0x0083
WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17
_RESIZE_HT_MAP: dict[str, int] = {
    "w": HTLEFT,
    "e": HTRIGHT,
    "n": HTTOP,
    "nw": HTTOPLEFT,
    "ne": HTTOPRIGHT,
    "s": HTBOTTOM,
    "sw": HTBOTTOMLEFT,
    "se": HTBOTTOMRIGHT,
}
VK_LBUTTON = 0x01
MONITOR_DEFAULTTONEAREST = 2


class _WinPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", _WinRect),
        ("rcWork", _WinRect),
        ("dwFlags", ctypes.c_uint32),
    ]


class _MinMaxInfo(ctypes.Structure):
    _fields_ = [
        ("ptReserved", _WinPoint),
        ("ptMaxSize", _WinPoint),
        ("ptMaxPosition", _WinPoint),
        ("ptMinTrackSize", _WinPoint),
        ("ptMaxTrackSize", _WinPoint),
    ]


def _get_window_hwnd(window: Any) -> int | None:
    """安全获取 pywebview 原生窗口句柄（HWND）。"""
    native = getattr(window, "native", None)
    if native is None:
        return None
    handle = getattr(native, "Handle", None)
    if handle is None:
        return None
    try:
        if hasattr(handle, "ToInt64"):
            val = int(handle.ToInt64())
        elif hasattr(handle, "ToInt32"):
            val = int(handle.ToInt32())
        else:
            val = int(handle)
        return val if val else None
    except Exception:
        return None


_PRIVATE_USER32: Any = None
_PRIVATE_DWMAPI: Any = None


def _get_private_user32() -> Any:
    """返回独立的 WinDLL('user32') 实例，避免修改 ctypes.windll.user32 的全局 argtypes 影响 pywebview。"""
    global _PRIVATE_USER32
    if _PRIVATE_USER32 is None:
        _PRIVATE_USER32 = ctypes.WinDLL("user32", use_last_error=True)
    return _PRIVATE_USER32


def _get_private_dwmapi() -> Any:
    """返回独立的 WinDLL('dwmapi') 实例，避免修改 ctypes.windll.dwmapi 的全局 argtypes。"""
    global _PRIVATE_DWMAPI
    if _PRIVATE_DWMAPI is None:
        _PRIVATE_DWMAPI = ctypes.WinDLL("dwmapi", use_last_error=True)
    return _PRIVATE_DWMAPI


def _get_monitor_areas(hwnd: int) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """获取窗口所在显示器的 (rcWork, rcMonitor)，坐标格式为 (left, top, right, bottom)。"""
    if os.name != "nt" or not hwnd:
        return None
    try:
        user32 = _get_private_user32()
        user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        user32.MonitorFromWindow.restype = ctypes.c_void_p
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MonitorInfo)]
        user32.GetMonitorInfoW.restype = ctypes.c_int

        hmon = user32.MonitorFromWindow(ctypes.c_void_p(hwnd), MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(_MonitorInfo)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return None
        w = info.rcWork
        m = info.rcMonitor
        return (w.left, w.top, w.right, w.bottom), (m.left, m.top, m.right, m.bottom)
    except Exception as exc:
        LOG.debug("获取显示器工作区失败：%s", exc)
        return None


def _theme_border_colorref(theme: str) -> int:
    return DWMWA_BORDER_COLOR_LIGHT if theme == "light" else DWMWA_BORDER_COLOR_DARK


def _cubic_bezier_sample(
    progress: float,
    x1: float = 0.22,
    y1: float = 1.0,
    x2: float = 0.36,
    y2: float = 1.0,
) -> float:
    """按 CSS cubic-bezier(x1, y1, x2, y2) 计算缓动进度，与前端 440ms 色彩过渡曲线保持一致。"""
    x = float(progress)
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0

    def _bezier(u: float, p1: float, p2: float) -> float:
        inv = 1.0 - u
        return 3.0 * inv * inv * u * p1 + 3.0 * inv * u * u * p2 + u * u * u

    lo, hi = 0.0, 1.0
    for _ in range(20):
        mid = 0.5 * (lo + hi)
        if _bezier(mid, x1, x2) < x:
            lo = mid
        else:
            hi = mid
    return _bezier(0.5 * (lo + hi), y1, y2)


def _interpolate_colorref(start: int, end: int, progress: float) -> int:
    """在 Win32 COLORREF (0x00BBGGRR) 空间对两个颜色做线性插值。"""
    t = max(0.0, min(1.0, float(progress)))
    sr, sg, sb = start & 0xFF, (start >> 8) & 0xFF, (start >> 16) & 0xFF
    er, eg, eb = end & 0xFF, (end >> 8) & 0xFF, (end >> 16) & 0xFF
    r = max(0, min(255, round(sr + (er - sr) * t)))
    g = max(0, min(255, round(sg + (eg - sg) * t)))
    b = max(0, min(255, round(sb + (eb - sb) * t)))
    return (b << 16) | (g << 8) | r


def apply_win11_dwm_border_color(hwnd: int | None, colorref: int) -> bool:
    """仅更新 Windows 11 DWM 1px 边框色（用于主题切换平滑插值，避免重复触碰圆角属性）。"""
    if os.name != "nt" or not hwnd:
        return False
    try:
        from ctypes import wintypes

        dwm_set = _get_private_dwmapi().DwmSetWindowAttribute
        dwm_set.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm_set.restype = ctypes.c_long
        border_color = ctypes.c_uint32(int(colorref) & 0xFFFFFFFF)
        hr_border = dwm_set(
            wintypes.HWND(hwnd),
            DWMWA_BORDER_COLOR,
            ctypes.byref(border_color),
            ctypes.sizeof(border_color),
        )
        return hr_border == 0
    except Exception as exc:
        LOG.debug("更新 Windows 11 DWM 边框色失败：%s", exc)
        return False


def apply_win11_dwm_style(hwnd: int | None, *, maximized: bool = False, theme: str = "dark") -> bool:
    """设置 Windows 11 DWM 圆角与 1px 主题边框（最大化时切回直角并隐藏边框）。"""
    if os.name != "nt" or not hwnd:
        return False
    try:
        from ctypes import wintypes

        dwm_set = _get_private_dwmapi().DwmSetWindowAttribute
        dwm_set.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwm_set.restype = ctypes.c_long

        corner_pref = ctypes.c_uint32(DWMWCP_DONOTROUND if maximized else DWMWCP_ROUND)
        border_val = _theme_border_colorref(theme)
        border_color = ctypes.c_uint32(DWMWA_COLOR_NONE if maximized else border_val)
        hr_corner = dwm_set(
            wintypes.HWND(hwnd),
            DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(corner_pref),
            ctypes.sizeof(corner_pref),
        )
        hr_border = dwm_set(
            wintypes.HWND(hwnd),
            DWMWA_BORDER_COLOR,
            ctypes.byref(border_color),
            ctypes.sizeof(border_color),
        )
        if hr_corner != 0 or hr_border != 0:
            LOG.debug(
                "DwmSetWindowAttribute 返回非零状态：corner=0x%X, border=0x%X",
                hr_corner & 0xFFFFFFFF,
                hr_border & 0xFFFFFFFF,
            )
            return False
        return True
    except Exception as exc:
        LOG.debug("应用 Windows 11 DWM 样式失败：%s", exc)
        return False


def _update_maximized_bounds(form: Any) -> bool:
    """在 WinForms Form 上同步 MaximizedBounds 为当前显示器 WorkingArea，防止最大化遮挡任务栏。"""
    if os.name != "nt" or form is None:
        return False
    try:
        import System.Windows.Forms as WinForms
        from System import Func, Type
        from System.Drawing import Rectangle

        def _apply() -> None:
            screen = WinForms.Screen.FromHandle(form.Handle)
            wa = screen.WorkingArea
            bounds = screen.Bounds
            form.MaximizedBounds = Rectangle(wa.X - bounds.X, wa.Y - bounds.Y, wa.Width, wa.Height)

        if getattr(form, "InvokeRequired", False):
            form.Invoke(Func[Type](_apply))
        else:
            _apply()
        return True
    except Exception as exc:
        LOG.debug("设置 WinForms MaximizedBounds 失败：%s", exc)
        return False


class _FramelessWndProcHook:
    """为无边框 WinForms 窗口保留原生缩放边框、Aero Snap 与任务栏安全最大化。"""

    def __init__(self, hwnd: int) -> None:
        self._hwnd = hwnd
        self._orig_wndproc: int | None = None
        self._wndproc_cb: Any = None
        self._installed = False

    def install(self) -> bool:
        if os.name != "nt" or not self._hwnd or self._installed:
            return self._installed
        try:
            user32 = _get_private_user32()
            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            get_long_ptr = user32.GetWindowLongPtrW if is_64 and hasattr(user32, "GetWindowLongPtrW") else user32.GetWindowLongW
            set_long_ptr = user32.SetWindowLongPtrW if is_64 and hasattr(user32, "SetWindowLongPtrW") else user32.SetWindowLongW
            lresult_t = ctypes.c_ssize_t
            wparam_t = ctypes.c_size_t
            lparam_t = ctypes.c_ssize_t

            get_long_ptr.argtypes = [ctypes.c_void_p, ctypes.c_int]
            get_long_ptr.restype = ctypes.c_ssize_t
            set_long_ptr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            set_long_ptr.restype = ctypes.c_ssize_t
            user32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, wparam_t, lparam_t]
            user32.CallWindowProcW.restype = lresult_t
            user32.IsZoomed.argtypes = [ctypes.c_void_p]
            user32.IsZoomed.restype = ctypes.c_int
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int

            wndproc_type = ctypes.WINFUNCTYPE(lresult_t, ctypes.c_void_p, ctypes.c_uint, wparam_t, lparam_t)
            orig_proc = int(get_long_ptr(ctypes.c_void_p(self._hwnd), GWLP_WNDPROC))
            if not orig_proc:
                return False

            self._orig_wndproc = orig_proc

            def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                try:
                    if msg == WM_NCCALCSIZE and wparam and lparam:
                        if bool(user32.IsZoomed(ctypes.c_void_p(hwnd))):
                            areas = _get_monitor_areas(hwnd)
                            if areas is not None:
                                rc_work, _ = areas
                                rect_ptr = ctypes.cast(lparam, ctypes.POINTER(_WinRect))
                                rect_ptr[0].left = rc_work[0]
                                rect_ptr[0].top = rc_work[1]
                                rect_ptr[0].right = rc_work[2]
                                rect_ptr[0].bottom = rc_work[3]
                        return 0
                    if msg == WM_GETMINMAXINFO and lparam:
                        result = int(user32.CallWindowProcW(ctypes.c_void_p(orig_proc), hwnd, msg, wparam, lparam))
                        areas = _get_monitor_areas(hwnd)
                        if areas is not None:
                            rc_work, rc_mon = areas
                            mmi = ctypes.cast(lparam, ctypes.POINTER(_MinMaxInfo)).contents
                            mmi.ptMaxPosition.x = rc_work[0] - rc_mon[0]
                            mmi.ptMaxPosition.y = rc_work[1] - rc_mon[1]
                            mmi.ptMaxSize.x = rc_work[2] - rc_work[0]
                            mmi.ptMaxSize.y = rc_work[3] - rc_work[1]
                        return result
                    if msg == WM_NCDESTROY:
                        result = int(user32.CallWindowProcW(ctypes.c_void_p(orig_proc), hwnd, msg, wparam, lparam))
                        self._installed = False
                        self._orig_wndproc = None
                        self._wndproc_cb = None
                        return result
                except Exception:
                    pass
                return int(user32.CallWindowProcW(ctypes.c_void_p(orig_proc), hwnd, msg, wparam, lparam))

            self._wndproc_cb = wndproc_type(_wndproc)
            cb_addr = ctypes.cast(self._wndproc_cb, ctypes.c_void_p).value
            if not cb_addr:
                self._wndproc_cb = None
                self._orig_wndproc = None
                return False

            set_long_ptr(ctypes.c_void_p(self._hwnd), GWLP_WNDPROC, int(cb_addr))

            # 恢复缩放边框与最小化/最大化样式（不加 WS_CAPTION，由 WM_NCCALCSIZE 保持无白框）
            style = int(get_long_ptr(ctypes.c_void_p(self._hwnd), GWL_STYLE))
            desired = style | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
            if desired != style:
                set_long_ptr(ctypes.c_void_p(self._hwnd), GWL_STYLE, desired)
            user32.SetWindowPos(
                ctypes.c_void_p(self._hwnd),
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
            self._installed = True
            return True
        except Exception as exc:
            LOG.warning("安装无边框窗口缩放/工作区钩子失败，保留基础无边框模式：%s", exc)
            self._installed = False
            return False

    def uninstall(self) -> None:
        if os.name != "nt" or not self._installed or not self._hwnd or not self._orig_wndproc:
            return
        try:
            user32 = _get_private_user32()
            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            set_long_ptr = user32.SetWindowLongPtrW if is_64 and hasattr(user32, "SetWindowLongPtrW") else user32.SetWindowLongW
            set_long_ptr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            set_long_ptr.restype = ctypes.c_ssize_t
            set_long_ptr(ctypes.c_void_p(self._hwnd), GWLP_WNDPROC, int(self._orig_wndproc))
        except Exception:
            pass
        finally:
            self._installed = False
            self._orig_wndproc = None
            self._wndproc_cb = None


def find_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def wait_for_server(url: str, *, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


def build_video_file_types(lang: str | None = None) -> tuple[str, ...]:
    all_patterns = ";".join(f"*{ext}" for ext in sorted(config.SUPPORTED_MEDIA_EXTENSIONS))
    video_patterns = ";".join(f"*{ext}" for ext in sorted(config.SUPPORTED_VIDEO_EXTENSIONS))
    image_patterns = ";".join(f"*{ext}" for ext in sorted(config.SUPPORTED_IMAGE_EXTENSIONS))
    return (
        t_desktop("desktop.file_dialog.all_media", lang, patterns=all_patterns),
        t_desktop("desktop.file_dialog.videos", lang, patterns=video_patterns),
        t_desktop("desktop.file_dialog.images", lang, patterns=image_patterns),
        t_desktop("desktop.file_dialog.all_files", lang),
    )


def _norm_path_key(raw_path: str) -> str:
    """生成用于去重的规范化路径键（Windows 下忽略大小写与斜杠差异）。"""
    cleaned = os.path.normpath(raw_path)
    return os.path.normcase(cleaned)


def _count_top_level_videos(directory: Path, supported_exts: set[str]) -> int:
    """快速统计目录顶层受支持的视频文件数（与 recursive=False 行为一致，先查扩展名避免多余 stat）。"""
    count = 0
    with os.scandir(directory) as it:
        for entry in it:
            if os.path.splitext(entry.name)[1].lower() in supported_exts:
                try:
                    if entry.is_file():
                        count += 1
                except OSError:
                    continue
    return count


def filter_dropped_paths(
    raw_paths: list[str],
    *,
    supported_extensions: set[str] | frozenset[str] | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    """轻量预校验拖入路径（仅用 pathlib/os.scandir，不做 ffprobe、哈希或重 IO）。"""
    supported = {ext.lower() for ext in (supported_extensions or config.SUPPORTED_MEDIA_EXTENSIONS)}
    image_exts = {ext.lower() for ext in config.SUPPORTED_IMAGE_EXTENSIONS}
    accepted: list[str] = []
    ignored: list[dict[str, str]] = []
    seen: set[str] = set()
    video_count = 0
    image_count = 0
    folder_count = 0
    folder_video_count = 0

    for raw in raw_paths:
        text = str(raw or "").strip()
        if not text:
            continue
        key = _norm_path_key(text)
        if key in seen:
            continue
        seen.add(key)

        p = Path(text)
        name = p.name or text
        try:
            if p.is_dir():
                try:
                    matched = _count_top_level_videos(p, supported)
                except OSError:
                    ignored.append({"path": text, "name": name, "reason": t_desktop("desktop.drop.cannot_read_folder", lang)})
                    continue
                if matched > 0:
                    accepted.append(text)
                    folder_count += 1
                    folder_video_count += matched
                else:
                    ignored.append(
                        {"path": text, "name": name, "reason": t_desktop("desktop.drop.no_supported_in_folder", lang)}
                    )
            elif p.is_file():
                ext = p.suffix.lower()
                if ext in supported:
                    accepted.append(text)
                    if ext in image_exts:
                        image_count += 1
                    else:
                        video_count += 1
                else:
                    reason = (
                        t_desktop("desktop.drop.unsupported_ext", lang, ext=ext)
                        if ext
                        else t_desktop("desktop.drop.unsupported_format", lang)
                    )
                    ignored.append({"path": text, "name": name, "reason": reason})
            else:
                ignored.append({"path": text, "name": name, "reason": t_desktop("desktop.drop.path_not_found", lang)})
        except OSError:
            ignored.append({"path": text, "name": name, "reason": t_desktop("desktop.drop.path_inaccessible", lang)})

    return {
        "paths": accepted,
        "ignored": ignored,
        "video_count": video_count,
        "image_count": image_count,
        "folder_count": folder_count,
        "folder_video_count": folder_video_count,
        "total_video_count": video_count + image_count + folder_video_count,
        "supported_extensions": sorted(supported),
    }


def extract_dropped_paths(event: dict[str, Any]) -> list[str]:
    """从 pywebview DOMEventHandler 的 drop 事件中提取本地绝对路径（pywebviewFullPath）。"""
    dt = event.get("dataTransfer") if isinstance(event, dict) else None
    files = dt.get("files") if isinstance(dt, dict) else None
    if not isinstance(files, list):
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            continue
        full_path = item.get("pywebviewFullPath") or item.get("path")
        if full_path:
            p = str(full_path).strip()
            if p:
                key = _norm_path_key(p)
                if key not in seen:
                    seen.add(key)
                    paths.append(p)
    return paths


def open_in_file_manager(raw_path: str) -> bool:
    """在系统文件管理器中打开目录或定位到成片文件。"""
    if not raw_path:
        return False
    target = Path(raw_path).expanduser().resolve()
    if os.name == "nt":
        if target.is_file():
            subprocess.Popen(["explorer", f"/select,{target}"])
            return True
        if target.is_dir():
            os.startfile(str(target))  # type: ignore[attr-defined]
            return True
        if target.parent.is_dir():
            os.startfile(str(target.parent))  # type: ignore[attr-defined]
            return True
        return False
    if sys.platform == "darwin":
        args = ["open", "-R", str(target)] if target.is_file() else ["open", str(target if target.is_dir() else target.parent)]
        subprocess.Popen(args)
        return True
    folder = str(target if target.is_dir() else target.parent)
    subprocess.Popen(["xdg-open", folder])
    return True


class _NativeWindowController:
    """共享的无边框原生窗口控制逻辑（缩放、拖拽、最大化、DWM 样式同步）。"""

    def __init__(self) -> None:
        self._window: Any = None
        self._maximized = False
        self._last_synced_maximized: bool | None = None
        self._native_setup_done = False
        self._wndproc_hook: _FramelessWndProcHook | None = None
        self._theme: str = "dark"
        self._dwm_border_lock = threading.Lock()
        self._dwm_border_seq = 0
        self._current_border_color: int = DWMWA_BORDER_COLOR_DARK

    def _cancel_border_animation(self, target_color: int | None = None) -> None:
        with self._dwm_border_lock:
            self._dwm_border_seq += 1
            if target_color is not None:
                self._current_border_color = target_color

    def attach_window(self, window: Any) -> None:
        self._window = window

    def set_window_theme(self, theme: str, animate: bool = False) -> bool:
        """同步窗口主题并更新 Windows 11 DWM 边框色（切换时与 CSS 440ms 曲线同步插值）。"""
        clean_theme = "light" if str(theme or "").strip().lower() == "light" else "dark"
        target_color = _theme_border_colorref(clean_theme)
        self._theme = clean_theme
        if os.name != "nt" or self._window is None:
            self._cancel_border_animation(target_color)
            return True
        try:
            hwnd = _get_window_hwnd(self._window)
            is_max = self.is_maximized()
            if not animate or is_max or not hwnd:
                self._cancel_border_animation(target_color)
                apply_win11_dwm_style(hwnd, maximized=is_max, theme=clean_theme)
                return True

            with self._dwm_border_lock:
                self._dwm_border_seq += 1
                seq = self._dwm_border_seq
                start_color = self._current_border_color

            if start_color == target_color:
                return True

            def _animate_border() -> None:
                t0 = time.monotonic()
                while True:
                    with self._dwm_border_lock:
                        if self._dwm_border_seq != seq:
                            return
                    if self._window is None or self.is_maximized():
                        return
                    elapsed = time.monotonic() - t0
                    if elapsed >= _THEME_TRANSITION_DURATION_S:
                        apply_win11_dwm_border_color(hwnd, target_color)
                        with self._dwm_border_lock:
                            if self._dwm_border_seq == seq:
                                self._current_border_color = target_color
                        return
                    eased = _cubic_bezier_sample(elapsed / _THEME_TRANSITION_DURATION_S)
                    cur_color = _interpolate_colorref(start_color, target_color, eased)
                    if not apply_win11_dwm_border_color(hwnd, cur_color):
                        return
                    with self._dwm_border_lock:
                        if self._dwm_border_seq == seq:
                            self._current_border_color = cur_color
                    time.sleep(_THEME_TRANSITION_FRAME_S)

            threading.Thread(
                target=_animate_border,
                daemon=True,
                name="framescale-dwm-border",
            ).start()
            return True
        except Exception as exc:
            LOG.debug("同步窗口主题 DWM 样式失败 (%s)：%s", clean_theme, exc)
            return False

    def _push_maximized_js(self, is_max: bool) -> None:
        if self._window is None:
            return
        js = f"window.__setWindowMaximized && window.__setWindowMaximized({'true' if is_max else 'false'})"

        def _run() -> None:
            try:
                self._window.evaluate_js(js)
            except Exception as exc:
                LOG.debug("同步窗口最大化状态到前端失败：%s", exc)

        # EdgeChromium evaluate_js 会阻塞等待 UI 线程回调；存在原生窗体时切到后台线程防死锁。
        if getattr(self._window, "native", None) is not None:
            threading.Thread(target=_run, daemon=True, name="framescale-win-state").start()
        else:
            _run()

    def setup_native_window(self) -> None:
        """在窗口 shown 后应用 Win11 无边框增强：工作区最大化、DWM 圆角/暗色边框与原生缩放。"""
        if self._window is None or self._native_setup_done:
            return
        self._native_setup_done = True
        if os.name != "nt":
            return
        native = getattr(self._window, "native", None)
        hwnd = _get_window_hwnd(self._window)
        if native is not None:
            _apply_window_icon(native)
            _update_maximized_bounds(native)
        if hwnd:
            hook = _FramelessWndProcHook(hwnd)
            if hook.install():
                self._wndproc_hook = hook
                LOG.info("已启用无边框窗口原生缩放与任务栏安全最大化钩子")
            is_max = self.is_maximized()
            self._cancel_border_animation(_theme_border_colorref(self._theme))
            ok = apply_win11_dwm_style(hwnd, maximized=is_max, theme=self._theme)
            LOG.info("Windows 11 DWM 圆角与边框应用结果：%s", "已生效" if ok else "未生效/不支持")

    def cleanup_native_window(self) -> None:
        self._cancel_border_animation()
        if self._wndproc_hook is not None:
            self._wndproc_hook.uninstall()
            self._wndproc_hook = None

    def is_maximized(self) -> bool:
        if self._window is None:
            return False
        native = getattr(self._window, "native", None)
        if native is not None:
            win_state = getattr(native, "WindowState", None)
            if win_state is not None:
                return str(win_state).endswith("Maximized")
            hwnd = _get_window_hwnd(self._window)
            if os.name == "nt" and hwnd:
                try:
                    user32 = _get_private_user32()
                    user32.IsZoomed.argtypes = [ctypes.c_void_p]
                    user32.IsZoomed.restype = ctypes.c_int
                    return bool(user32.IsZoomed(ctypes.c_void_p(hwnd)))
                except Exception:
                    pass
        return bool(self._maximized)

    def sync_window_state(self, explicit_maximized: bool | None = None) -> bool:
        """将当前最大化状态同步至 DWM 属性与前端窗口控制按钮图标。"""
        is_max = self.is_maximized() if explicit_maximized is None else bool(explicit_maximized)
        changed = self._last_synced_maximized is not is_max
        self._maximized = is_max
        self._last_synced_maximized = is_max

        if os.name == "nt" and self._window is not None:
            native = getattr(self._window, "native", None)
            if native is not None and not is_max:
                _update_maximized_bounds(native)
            if changed:
                self._cancel_border_animation(_theme_border_colorref(self._theme))
                apply_win11_dwm_style(_get_window_hwnd(self._window), maximized=is_max, theme=self._theme)

        if changed or explicit_maximized is not None:
            self._push_maximized_js(is_max)
        return is_max

    def minimize_window(self) -> bool:
        if self._window is None:
            return False
        try:
            self._window.minimize()
            return True
        except Exception as exc:
            LOG.warning("最小化窗口失败：%s", exc)
            return False

    def maximize_window(self) -> bool:
        """将窗口最大化到当前显示器工作区（不遮挡任务栏）。"""
        if self._window is None:
            return False
        try:
            native = getattr(self._window, "native", None)
            if native is not None:
                _update_maximized_bounds(native)
            self._window.maximize()
            self._maximized = True
            self._last_synced_maximized = True
            if os.name == "nt":
                self._cancel_border_animation(_theme_border_colorref(self._theme))
                apply_win11_dwm_style(_get_window_hwnd(self._window), maximized=True, theme=self._theme)
            self._push_maximized_js(True)
            return True
        except Exception as exc:
            LOG.warning("最大化窗口失败：%s", exc)
            return False

    def toggle_maximize_window(self) -> bool:
        if self._window is None:
            return False
        try:
            currently_max = self.is_maximized()
            if currently_max:
                self._window.restore()
                new_state = False
            else:
                native = getattr(self._window, "native", None)
                if native is not None:
                    _update_maximized_bounds(native)
                self._window.maximize()
                new_state = True
            self._maximized = new_state
            self._last_synced_maximized = new_state
            if os.name == "nt":
                self._cancel_border_animation(_theme_border_colorref(self._theme))
                apply_win11_dwm_style(_get_window_hwnd(self._window), maximized=new_state, theme=self._theme)
            self._push_maximized_js(new_state)
            return new_state
        except Exception as exc:
            LOG.warning("切换最大化/还原失败：%s", exc)
            return self.is_maximized()

    def start_window_drag(self) -> bool:
        """使用 Windows 原生 HTCAPTION 拖拽（最大化时先按鼠标相对位置还原为常规窗口再继续挪动）。"""
        if os.name != "nt" or self._window is None:
            return False
        hwnd = _get_window_hwnd(self._window)
        native = getattr(self._window, "native", None)
        if not hwnd or native is None:
            return False
        try:
            import System.Windows.Forms as WinForms
            from System import Func, Type
            from System.Drawing import Point

            user32 = _get_private_user32()
            user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            user32.GetAsyncKeyState.restype = ctypes.c_short
            user32.GetCursorPos.argtypes = [ctypes.POINTER(_WinPoint)]
            user32.GetCursorPos.restype = ctypes.c_int
            user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WinRect)]
            user32.GetWindowRect.restype = ctypes.c_int
            user32.ReleaseCapture.argtypes = []
            user32.ReleaseCapture.restype = ctypes.c_int
            user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
            user32.PostMessageW.restype = ctypes.c_int

            if (user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000) == 0:
                return False

            cursor = _WinPoint()
            if not user32.GetCursorPos(ctypes.byref(cursor)):
                return False
            cx, cy = int(cursor.x), int(cursor.y)

            was_maximized = self.is_maximized()
            ratio_x = 0.5
            offset_y = 24
            if was_maximized:
                rect = _WinRect()
                if user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
                    cur_w = max(1, rect.right - rect.left)
                    ratio_x = min(0.95, max(0.05, (cx - rect.left) / cur_w))
                    offset_y = min(44, max(8, cy - rect.top))

            def _begin_drag() -> None:
                if was_maximized:
                    native.WindowState = WinForms.FormWindowState.Normal
                    new_w = max(200, int(native.Width))
                    target_x = int(cx - new_w * ratio_x)
                    target_y = int(cy - offset_y)
                    areas = _get_monitor_areas(hwnd)
                    if areas is not None:
                        rc_work, _ = areas
                        target_y = max(rc_work[1], min(target_y, rc_work[3] - 40))
                    native.Location = Point(target_x, target_y)

                # 先同步最新光标位置，避免还原瞬间偏差
                cur2 = _WinPoint()
                if user32.GetCursorPos(ctypes.byref(cur2)):
                    lparam = ((int(cur2.y) & 0xFFFF) << 16) | (int(cur2.x) & 0xFFFF)
                else:
                    lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)

                user32.ReleaseCapture()
                user32.PostMessageW(ctypes.c_void_p(hwnd), WM_NCLBUTTONDOWN, HTCAPTION, lparam)

            if getattr(native, "InvokeRequired", False):
                native.Invoke(Func[Type](_begin_drag))
            else:
                _begin_drag()

            if was_maximized:
                self._maximized = False
                self._last_synced_maximized = False
                self._cancel_border_animation(_theme_border_colorref(self._theme))
                apply_win11_dwm_style(hwnd, maximized=False, theme=self._theme)
                self._push_maximized_js(False)
            return True
        except Exception as exc:
            LOG.warning("启动原生窗口拖拽失败：%s", exc)
            return False

    def start_window_resize(self, edge: str) -> bool:
        """通过前端透明边缘/角落热区触发 Windows 原生无边框窗口缩放。"""
        ht_code = _RESIZE_HT_MAP.get(str(edge or "").lower())
        if not ht_code or os.name != "nt" or self._window is None:
            return False
        if self.is_maximized():
            return False
        hwnd = _get_window_hwnd(self._window)
        native = getattr(self._window, "native", None)
        if not hwnd or native is None:
            return False
        try:
            from System import Func, Type

            user32 = _get_private_user32()
            user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            user32.GetAsyncKeyState.restype = ctypes.c_short
            user32.GetCursorPos.argtypes = [ctypes.POINTER(_WinPoint)]
            user32.GetCursorPos.restype = ctypes.c_int
            user32.ReleaseCapture.argtypes = []
            user32.ReleaseCapture.restype = ctypes.c_int
            user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
            user32.PostMessageW.restype = ctypes.c_int

            if (user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000) == 0:
                return False

            def _begin_resize() -> None:
                cur = _WinPoint()
                if user32.GetCursorPos(ctypes.byref(cur)):
                    lparam = ((int(cur.y) & 0xFFFF) << 16) | (int(cur.x) & 0xFFFF)
                else:
                    lparam = 0
                user32.ReleaseCapture()
                user32.PostMessageW(ctypes.c_void_p(hwnd), WM_NCLBUTTONDOWN, ht_code, lparam)

            if getattr(native, "InvokeRequired", False):
                native.Invoke(Func[Type](_begin_resize))
            else:
                _begin_resize()
            return True
        except Exception as exc:
            LOG.warning("启动原生窗口缩放失败 (%s)：%s", edge, exc)
            return False


class ReviewWindowBridge(_NativeWindowController):
    """独立帧复查窗口暴露给前端的受限原生桥接接口。"""

    def __init__(self, video_id: str, on_closed=None) -> None:
        super().__init__()
        self.video_id = video_id
        self._on_closed = on_closed
        self._allow_close = False
        self._closing_lock = threading.Lock()
        self._closed_notified = False

    def _notify_closed(self) -> None:
        with self._closing_lock:
            if self._closed_notified:
                return
            self._closed_notified = True
        self.cleanup_native_window()
        if self._on_closed is not None:
            try:
                self._on_closed(self.video_id)
            except Exception as exc:
                LOG.debug("清理复查窗口引用失败 (%s)：%s", self.video_id, exc)

    def handle_window_closing(self) -> bool:
        """拦截关闭事件，通知前端检查是否存在未保存修改。"""
        with self._closing_lock:
            if self._allow_close:
                return True
        if self._window is None:
            return True
        js = "window.__requestReviewClose && window.__requestReviewClose()"

        def _invoke() -> None:
            try:
                self._window.evaluate_js(js)
            except Exception as exc:
                LOG.warning("调用复查窗口关闭确认失败 (%s)：%s", self.video_id, exc)

        if getattr(self._window, "native", None) is not None:
            threading.Thread(target=_invoke, daemon=True, name="framescale-review-close").start()
        else:
            _invoke()
        return False

    def close_window(self) -> bool:
        return self.handle_window_closing()

    def force_close_window(self) -> bool:
        """前端确认无需挽留或已完成回滚/保存后直接销毁复查窗口。"""
        with self._closing_lock:
            self._allow_close = True
        self.cleanup_native_window()
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception as exc:
                LOG.warning("销毁复查窗口失败 (%s)：%s", self.video_id, exc)
                self._notify_closed()
                return False
        self._notify_closed()
        return True

    def focus_window(self) -> bool:
        """将已打开的复查窗口还原并前置聚焦。"""
        if self._window is None:
            return False
        try:
            native = getattr(self._window, "native", None)
            if native is not None and os.name == "nt":
                import System.Windows.Forms as WinForms
                from System import Func, Type

                def _activate() -> None:
                    if str(getattr(native, "WindowState", "")).endswith("Minimized"):
                        native.WindowState = WinForms.FormWindowState.Maximized
                    native.Activate()

                if getattr(native, "InvokeRequired", False):
                    native.Invoke(Func[Type](_activate))
                else:
                    _activate()
            else:
                self._window.show()
            return True
        except Exception as exc:
            LOG.debug("聚焦复查窗口失败 (%s)：%s", self.video_id, exc)
            return False


class DesktopBridge(_NativeWindowController):
    """暴露给前端 window.pywebview.api 的受限原生桥接接口。"""

    def __init__(
        self,
        service: Any = None,
        on_shutdown_request=None,
        base_url: str = "",
    ) -> None:
        super().__init__()
        self._service = service
        self._on_shutdown_request = on_shutdown_request
        self._base_url = base_url.rstrip("/")
        self._allow_close = False
        self._closing_lock = threading.Lock()
        self._review_windows: dict[str, tuple[Any, ReviewWindowBridge]] = {}
        self._review_titles: dict[str, str] = {}
        self._review_lock = threading.Lock()
        self._on_ui_ready = None
        self._language = resolve_desktop_language(getattr(service, "cfg", None)) if service is not None else config.DEFAULT_LANGUAGE

    def attach_service(self, service: Any) -> None:
        """在后台服务就绪后接入服务实例；窗口创建阶段允许先构造轻量桥接对象。"""
        self._service = service
        if service is not None and getattr(service, "cfg", None) is not None:
            self._language = resolve_desktop_language(service.cfg)

    def get_language(self) -> str:
        if self._service is not None and getattr(self._service, "cfg", None) is not None:
            return resolve_desktop_language(self._service.cfg)
        return config.normalize_language(self._language)

    def set_window_language(self, language: str) -> bool:
        """同步当前界面语言，并更新已打开的独立复查窗口标题与前端语言状态。"""
        code = config.normalize_language(language)
        self._language = code
        with self._review_lock:
            review_items = [
                (vid, win, rbridge, self._review_titles.get(vid, ""))
                for vid, (win, rbridge) in self._review_windows.items()
            ]
        for _vid, win, _rbridge, raw_title in review_items:
            new_title = _build_review_window_title(raw_title, code)
            try:
                if hasattr(win, "set_title"):
                    win.set_title(new_title)
                else:
                    win.title = new_title
            except Exception as exc:
                LOG.debug("更新复查窗口标题失败：%s", exc)
            try:
                js = f"window.__setAppLanguage && window.__setAppLanguage({json.dumps(code)})"
                if getattr(win, "native", None) is not None:
                    threading.Thread(target=lambda w=win, s=js: w.evaluate_js(s), daemon=True).start()
                elif hasattr(win, "evaluate_js"):
                    win.evaluate_js(js)
            except Exception as exc:
                LOG.debug("同步复查窗口语言失败：%s", exc)
        return True

    def attach_ui_ready_handler(self, handler) -> None:
        """注册主窗口首帧渲染完成回调（用于隐藏创建后的原子切屏）。"""
        self._on_ui_ready = handler

    def notify_ui_ready(self, metrics: dict[str, Any] | None = None) -> bool:
        """前端完成首屏队列渲染与首帧绘制后调用，触发显示主窗口并关闭启动图。"""
        handler = self._on_ui_ready
        if handler is None:
            return False
        try:
            handler(metrics if isinstance(metrics, dict) else None)
            return True
        except Exception as exc:
            LOG.debug("处理 ui_ready 回调失败：%s", exc)
            return False

    def _push_reviewing_ids_js(self) -> None:
        if self._window is None:
            return
        ids = self.get_open_review_video_ids()
        js = f"window.__setReviewingVideoIds && window.__setReviewingVideoIds({json.dumps(ids)})"

        def _run() -> None:
            try:
                self._window.evaluate_js(js)
            except Exception as exc:
                LOG.debug("同步复查窗口列表到前端失败：%s", exc)

        if getattr(self._window, "native", None) is not None:
            threading.Thread(target=_run, daemon=True, name="framescale-review-state").start()
        else:
            _run()

    def get_open_review_video_ids(self) -> list[str]:
        """返回当前已打开独立帧复查窗口的视频 ID 列表。"""
        with self._review_lock:
            return sorted(self._review_windows.keys())

    def close_review_window(self, video_id: str) -> bool:
        """强制关闭指定视频对应的独立帧复查窗口（供主窗口确认取消/删除后调用）。"""
        vid = str(video_id or "").strip()
        if not vid:
            return False
        with self._review_lock:
            entry = self._review_windows.pop(vid, None)
            self._review_titles.pop(vid, None)
        if entry is None:
            self._push_reviewing_ids_js()
            return False
        _win, rbridge = entry
        try:
            rbridge.force_close_window()
        except Exception as exc:
            LOG.debug("关闭指定复查窗口失败 (%s)：%s", vid, exc)
            self._on_review_window_closed(vid)
        self._push_reviewing_ids_js()
        return True

    def _on_review_window_closed(self, video_id: str) -> None:
        with self._review_lock:
            self._review_windows.pop(video_id, None)
            self._review_titles.pop(video_id, None)
        if self._service is not None and hasattr(self._service, "release_preview_decoder"):
            try:
                self._service.release_preview_decoder(video_id)
            except Exception as exc:
                LOG.debug("释放复查窗口解码器句柄失败 (%s)：%s", video_id, exc)
        self._push_reviewing_ids_js()

    def _close_all_review_windows(self) -> None:
        with self._review_lock:
            items = list(self._review_windows.values())
            self._review_windows.clear()
            self._review_titles.clear()
        for _win, rbridge in items:
            try:
                rbridge.force_close_window()
            except Exception as exc:
                LOG.debug("关闭关联复查窗口失败：%s", exc)
        self._push_reviewing_ids_js()

    def set_window_theme(self, theme: str, animate: bool = False) -> bool:
        """同步主窗口与所有已打开复查窗口的主题 DWM 样式。"""
        ok = super().set_window_theme(theme, animate=animate)
        with self._review_lock:
            review_items = list(self._review_windows.values())
        for _win, rbridge in review_items:
            try:
                rbridge.set_window_theme(self._theme, animate=animate)
            except Exception as exc:
                LOG.debug("同步复查窗口主题失败：%s", exc)
        return ok

    def open_review_window(self, video_id: str, title: str = "") -> bool:
        """为指定视频打开（或聚焦）独立的帧复查窗口，并在显示后自动最大化。"""
        vid = str(video_id or "").strip()
        if not vid or not self._base_url:
            return False
        with self._review_lock:
            existing = self._review_windows.get(vid)
        if existing is not None:
            _win, rbridge = existing
            return rbridge.focus_window()

        try:
            import webview
        except ImportError:
            LOG.warning("无法打开独立复查窗口：pywebview 不可用")
            return False

        win_title = _build_review_window_title(title, self.get_language())
        review_url = f"{self._base_url}/?desktop=1&view=review&video_id={urllib.parse.quote(vid)}"
        review_bridge = ReviewWindowBridge(vid, on_closed=self._on_review_window_closed)
        review_bridge._theme = self._theme
        review_bridge._current_border_color = _theme_border_colorref(self._theme)
        try:
            review_win = webview.create_window(
                win_title,
                url=review_url,
                js_api=review_bridge,
                width=1360,
                height=840,
                min_size=(960, 620),
                resizable=True,
                frameless=True,
                easy_drag=False,
                background_color="#f3f6fa" if self._theme == "light" else "#0b0f14",
            )
            review_bridge.attach_window(review_win)
            review_win.events.shown += lambda: (
                review_bridge.setup_native_window(),
                review_bridge.maximize_window(),
            )
            review_win.events.loaded += lambda: review_bridge.sync_window_state(review_bridge.is_maximized())
            review_win.events.maximized += lambda: review_bridge.sync_window_state(True)
            review_win.events.restored += lambda: review_bridge.sync_window_state(False)
            review_win.events.resized += lambda *_args: review_bridge.sync_window_state()
            review_win.events.closing += review_bridge.handle_window_closing
            review_win.events.closed += review_bridge._notify_closed
            with self._review_lock:
                self._review_windows[vid] = (review_win, review_bridge)
                self._review_titles[vid] = str(title or "")
            self._push_reviewing_ids_js()
            return True
        except Exception as exc:
            LOG.warning("创建独立复查窗口失败 (%s)：%s", vid, exc)
            return False

    def close_window(self) -> bool:
        """复用 handle_window_closing 的任务保护逻辑关闭窗口。"""
        if not self.handle_window_closing():
            return False
        self._close_all_review_windows()
        self.cleanup_native_window()
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception as exc:
                LOG.warning("销毁窗口失败：%s", exc)
                return False
        return True

    def pick_videos(self) -> list[str]:
        import webview

        if self._window is None:
            return []
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG,
            allow_multiple=True,
            file_types=build_video_file_types(self.get_language()),
        )
        return [str(p) for p in result] if result else []

    def pick_folder(self) -> str | None:
        import webview

        if self._window is None:
            return None
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        if not result:
            return None
        return str(result[0]) if isinstance(result, (list, tuple)) else str(result)

    def pick_output_dir(self) -> str | None:
        import webview

        if self._window is None:
            return None
        if self._service is None:
            return None
        initial = str(self._service.cfg.output_path)
        result = self._window.create_file_dialog(
            webview.FOLDER_DIALOG,
            directory=initial if Path(initial).is_dir() else "",
        )
        if not result:
            return None
        return str(result[0]) if isinstance(result, (list, tuple)) else str(result)

    def pick_temp_dir(self) -> str | None:
        import webview

        if self._window is None or self._service is None:
            return None
        initial = str(self._service.cfg.temp_path)
        if not Path(initial).is_dir():
            initial = str(self._service.cfg.data_path)
        result = self._window.create_file_dialog(
            webview.FOLDER_DIALOG,
            directory=initial if Path(initial).is_dir() else "",
        )
        if not result:
            return None
        return str(result[0]) if isinstance(result, (list, tuple)) else str(result)

    def open_path(self, path: str) -> bool:
        try:
            return open_in_file_manager(path)
        except Exception as exc:
            LOG.warning("打开路径失败 (%s)：%s", path, exc)
            return False

    def open_logs_dir(self) -> bool:
        try:
            if self._service is None:
                return False
            logs_dir = self._service.cfg.logs_path
            logs_dir.mkdir(parents=True, exist_ok=True)
            return open_in_file_manager(str(logs_dir))
        except Exception as exc:
            LOG.warning("打开日志目录失败：%s", exc)
            return False

    def confirm_exit(self, mode: str = "pause") -> bool:
        """用户从关闭保护弹窗选择「暂停并保存断点后退出」或「取消任务并退出」。"""
        clean_mode = "cancel" if mode == "cancel" else "pause"
        with self._closing_lock:
            self._allow_close = True
        try:
            self._close_all_review_windows()
            if self._service is not None:
                self._service.shutdown(mode=clean_mode, timeout=8.0)
            if self._on_shutdown_request is not None:
                self._on_shutdown_request()
            self.cleanup_native_window()
            if self._window is not None:
                self._window.destroy()
            return True
        except Exception as exc:
            LOG.exception("确认退出清理异常：%s", exc)
            return False

    def get_app_version(self) -> str:
        """返回当前应用版本号（单一版本真源）。"""
        return version.get_current_version()

    def apply_update_and_restart(self) -> dict[str, Any]:
        """校验无活动任务后拉起独立过渡替换脚本，并优雅关闭当前桌面端进程。"""
        lang = self.get_language()
        service = self._service
        if service is None:
            return {
                "ok": False,
                "code": "service_not_ready",
                "error": t_desktop("desktop.after_complete.service_not_ready", lang),
            }
        try:
            result = service.apply_prepared_update()
        except updater.UpdateError as exc:
            return {
                "ok": False,
                "code": exc.code,
                "error": str(exc),
                "detail": exc.detail,
            }
        except Exception as exc:
            LOG.exception("准备更新接力失败：%s", exc)
            return {"ok": False, "code": "apply_failed", "error": str(exc)}

        # 接力脚本已拉起并等待旧 PID 退出：在后台短延迟后优雅退出当前窗口，让 JS 能先收到返回结果
        def _exit_soon() -> None:
            time.sleep(0.08)
            self.confirm_exit("pause")

        if self._window is not None and getattr(self._window, "native", None) is not None:
            threading.Thread(target=_exit_soon, daemon=True, name="framescale-update-exit").start()
        else:
            self.confirm_exit("pause")
        return result

    def execute_after_complete_action(self, action: str, token: int | None = None) -> dict[str, Any]:
        """倒计时结束后由前端调用：先释放防休眠，再执行退出程序 / 系统睡眠 / 关闭电脑。"""
        lang = self.get_language()
        clean_action = str(action or "").strip().lower()
        if clean_action not in {"exit", "sleep", "shutdown"}:
            return {
                "ok": False,
                "executed": False,
                "action": clean_action,
                "error": t_desktop("desktop.after_complete.unsupported_action", lang, action=action),
            }
        service = self._service
        if clean_action == "exit":
            if service is not None and hasattr(service, "prepare_after_complete_action"):
                prep = service.prepare_after_complete_action("exit", token=token)
                if not prep.get("ok"):
                    return {**prep, "executed": False}
            ok = self.confirm_exit("pause")
            return {"ok": ok, "executed": ok, "action": "exit"}
        if service is not None and hasattr(service, "execute_after_complete_action"):
            return service.execute_after_complete_action(clean_action, token=token)
        return {
            "ok": False,
            "executed": False,
            "action": clean_action,
            "error": t_desktop("desktop.after_complete.service_not_ready", lang),
        }

    def handle_window_closing(self) -> bool:
        """pywebview closing 事件回调：有活动任务时拦截并弹出三选一确认框。"""
        with self._closing_lock:
            if self._allow_close:
                return True
        service = self._service
        if service is not None and service.has_active_tasks() and self._window is not None:
            try:
                self._window.evaluate_js("window.__promptExitWithActiveTasks && window.__promptExitWithActiveTasks()")
                return False
            except Exception as exc:
                LOG.warning("调用前端退出确认框失败，回退为暂停并退出：%s", exc)
        # 无活动任务或前端弹窗不可用：优雅停止并退出
        with self._closing_lock:
            self._allow_close = True
        self._close_all_review_windows()
        if service is not None:
            service.shutdown(mode="pause", timeout=6.0)
        if self._on_shutdown_request is not None:
            self._on_shutdown_request()
        return True


def _bind_native_drop(window: Any) -> None:
    """仅监听原生 drop 事件以读取 pywebviewFullPath 并做轻量预过滤；悬停蒙层完全由前端维护。"""
    try:
        from webview.dom import DOMEventHandler
    except ImportError:
        LOG.warning("当前 pywebview 版本不支持 DOMEventHandler，原生拖放路径可能不可用")
        return

    def _on_drop(e: Any) -> None:
        paths = extract_dropped_paths(e)
        if not paths:
            return
        get_lang = getattr(window, "_framescale_get_language", None)
        lang = get_lang() if callable(get_lang) else None
        result = filter_dropped_paths(paths, lang=lang)
        payload = json.dumps(result, ensure_ascii=False)
        try:
            window.evaluate_js(f"window.__handleNativeDrop && window.__handleNativeDrop({payload})")
        except Exception as exc:
            LOG.warning("回传拖放路径失败：%s", exc)

    doc = window.dom.document
    # 不绑定 dragenter/dragover/dragleave，避免高频 IPC 序列化与线程开销；
    # stop_propagation=False 让前端 window 监听器仍可即时收尾蒙层状态。
    doc.events.drop += DOMEventHandler(_on_drop, prevent_default=True, stop_propagation=False)


def _configure_logging(cfg: config.AppConfig) -> Path | None:
    """配置开发与冻结态共用的日志处理器（默认启用 desktop.log 轮转落盘）。"""
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if sys.stderr is not None and not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers
    ):
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(fmt)
        root.addHandler(stream_handler)

    log_path: Path | None = None
    candidate = cfg.logs_path / "desktop.log"
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        resolved_candidate = candidate.resolve()
        has_file_handler = False
        for h in root.handlers:
            if not isinstance(h, logging.FileHandler):
                continue
            base = getattr(h, "baseFilename", "")
            if not base:
                continue
            try:
                if Path(base).resolve() == resolved_candidate:
                    has_file_handler = True
                    break
            except (OSError, ValueError):
                continue
        if not has_file_handler:
            file_handler = RotatingFileHandler(
                resolved_candidate,
                maxBytes=5 * 1024 * 1024,
                backupCount=4,
                encoding="utf-8",
            )
            file_handler.setFormatter(fmt)
            root.addHandler(file_handler)
        log_path = resolved_candidate
    except OSError:
        log_path = None
    return log_path


def _show_error_dialog(title: str, message: str) -> None:
    """在 Windows 无控制台模式下弹出错误对话框。"""
    _splash_close()
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x10)
        except Exception:
            pass


WEBVIEW2_DOWNLOAD_URL = "https://developer.microsoft.com/en-us/microsoft-edge/webview2/"
_WEBVIEW2_MIN_VERSION = (86, 0, 622, 0)
_NET_FRAMEWORK_MIN_RELEASE = 394802  # .NET Framework 4.6.2
_WEBVIEW2_CLIENT_GUIDS: tuple[str, ...] = (
    "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",  # Runtime
    "{2CD8A007-E189-409D-A2C8-9AF4EF3C72AA}",  # Beta
    "{0D50BFEC-CD6A-4F9A-964C-C7416E3ACB10}",  # Dev
    "{65C35B14-6C1D-4122-AC46-7148CC9D6497}",  # Canary
)
_MB_YESNO = 0x04
_MB_ICONERROR = 0x10
_IDYES = 6


def _parse_version_tuple(raw: str | None) -> tuple[int, int, int, int] | None:
    """将形如 '130.0.2849.80' 的版本号解析为 4 元整数元组；非法返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    parts = text.split(".")
    nums: list[int] = []
    for part in parts[:4]:
        if not part.isdigit():
            return None
        nums.append(int(part))
    if not nums:
        return None
    while len(nums) < 4:
        nums.append(0)
    return (nums[0], nums[1], nums[2], nums[3])


def _detect_windows_webview2_runtime() -> dict[str, Any]:
    """启动前检测 Windows 上是否存在可用的 Microsoft Edge WebView2 Runtime。"""
    if os.name != "nt":
        return {"ok": True, "reason": "non_windows", "version": None}

    custom_runtime = os.environ.get("WEBVIEW2_RUNTIME_PATH", "").strip()
    if custom_runtime and Path(custom_runtime).exists():
        return {"ok": True, "reason": "custom_runtime_path", "version": None}

    try:
        import platform
        import winreg
    except ImportError:
        return {"ok": True, "reason": "winreg_unavailable", "version": None}

    # 1. .NET Framework 4.6.2+ 是 WebView2 WinForms 互操作的先决条件。
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full",
        ) as net_key:
            release, _ = winreg.QueryValueEx(net_key, "Release")
            if int(release) < _NET_FRAMEWORK_MIN_RELEASE:
                return {"ok": False, "reason": "missing_dotnet", "version": None}
    except OSError:
        return {"ok": False, "reason": "missing_dotnet", "version": None}
    except Exception:
        return {"ok": False, "reason": "missing_dotnet", "version": None}

    # 2. 检索 HKCU / HKLM（含 WOW6432Node）下的官方 WebView2 客户端版本号。
    is_x86 = platform.machine().lower() in ("x86", "i386", "i686")
    for guid in _WEBVIEW2_CLIENT_GUIDS:
        candidates: list[tuple[Any, str]] = [
            (winreg.HKEY_CURRENT_USER, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
        ]
        if is_x86:
            candidates.append((winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"))
        else:
            candidates.append((winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}"))
            candidates.append((winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"))
        for hive, subkey in candidates:
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    build, _ = winreg.QueryValueEx(key, "pv")
            except OSError:
                continue
            parsed = _parse_version_tuple(str(build))
            if parsed is not None and parsed >= _WEBVIEW2_MIN_VERSION:
                return {"ok": True, "reason": "ok", "version": str(build).strip()}

    return {"ok": False, "reason": "missing_runtime", "version": None}


def _is_webview2_init_error_record(record: logging.LogRecord) -> bool:
    """识别 pywebview 发出的 WebView2 初始化失败日志。"""
    if record.name != "pywebview":
        return False
    try:
        msg = record.getMessage()
    except Exception:
        return False
    return "webview2 initialization failed" in msg.lower()


def _extract_webview2_error_summary(message: str, *, max_len: int = 240) -> str:
    """从 pywebview 异常日志中提取首行可读摘要，避免把完整堆栈塞进提示框。"""
    lines = [line.strip() for line in str(message or "").splitlines() if line.strip()]
    summary = ""
    for line in lines:
        if "webview2 initialization failed" in line.lower():
            continue
        if line.startswith("at ") or line.startswith("---"):
            continue
        summary = line
        break
    if not summary and lines:
        summary = lines[0]
    if " --->" in summary:
        summary = summary.split(" --->", 1)[0].strip()
    if len(summary) > max_len:
        summary = summary[: max_len - 1].rstrip() + "…"
    return summary


class _WebView2ErrorLogWatcher(logging.Handler):
    """在 webview.start() 期间监听 pywebview 日志，第一时间捕获 WebView2 初始化失败。"""

    def __init__(self, on_failure) -> None:
        super().__init__(level=logging.ERROR)
        self._on_failure = on_failure
        self._lock = threading.Lock()
        self._triggered = False
        self._thread: threading.Thread | None = None

    @property
    def triggered(self) -> bool:
        with self._lock:
            return self._triggered

    def emit(self, record: logging.LogRecord) -> None:
        if not _is_webview2_init_error_record(record):
            return
        with self._lock:
            if self._triggered:
                return
            self._triggered = True
        detail = _extract_webview2_error_summary(record.getMessage())

        def _dispatch() -> None:
            try:
                self._on_failure(detail)
            except Exception as exc:
                LOG.debug("处理 WebView2 初始化失败回调异常：%s", exc)

        # 不在日志锁或 WinForms STA 线程内同步弹 MessageBoxW，改为独立守护线程派发。
        thread = threading.Thread(
            target=_dispatch,
            daemon=True,
            name="framescale-webview2-error-dialog",
        )
        self._thread = thread
        thread.start()


def _show_webview2_missing_dialog(
    lang: str | None,
    *,
    reason: str | None = None,
    error_detail: str | None = None,
    log_path: Path | None = None,
) -> bool:
    """弹出友好的 WebView2 缺失/初始化失败提示框，并询问是否打开官方下载页面。"""
    _splash_close()
    title = t_desktop("desktop.error.webview2_missing_title", lang)
    parts = [
        t_desktop("desktop.error.webview2_missing_body", lang, url=WEBVIEW2_DOWNLOAD_URL),
    ]
    detail_text = str(error_detail or "").strip()
    if not detail_text and reason == "missing_dotnet":
        detail_text = ".NET Framework 4.6.2+ missing"
    elif not detail_text and reason == "missing_runtime":
        detail_text = "Microsoft Edge WebView2 Runtime not found"
    if detail_text:
        parts.append(t_desktop("desktop.error.webview2_init_failed_detail", lang, detail=detail_text))
    if log_path is not None:
        parts.append(t_desktop("desktop.error.log_file_line", lang, path=log_path))
    parts.append(t_desktop("desktop.error.webview2_open_download_prompt", lang))
    message = "\n\n".join(parts)

    if os.name != "nt":
        return False
    try:
        choice = ctypes.windll.user32.MessageBoxW(
            0,
            str(message),
            str(title),
            _MB_YESNO | _MB_ICONERROR,
        )
        if int(choice) == _IDYES:
            import webbrowser

            webbrowser.open(WEBVIEW2_DOWNLOAD_URL)
            return True
    except Exception as exc:
        LOG.debug("弹出 WebView2 缺失提示框失败：%s", exc)
    return False


def run_self_test(
    report_path: Path | None = None,
    progress_path: Path | None = None,
) -> dict[str, Any]:
    """冻结态与桌面端启动冒烟自检（无需弹出 GUI 窗口，支持进度文件上报）。"""
    def _emit_progress(percent: float, step: str, *, done: int | None = None, total: int | None = None) -> None:
        if progress_path is None:
            return
        try:
            payload: dict[str, Any] = {"percent": round(float(percent), 1), "step": step}
            if done is not None:
                payload["done"] = int(done)
            if total is not None:
                payload["total"] = int(total)
            tmp = Path(progress_path).with_suffix(".tmp")
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, progress_path)
        except OSError:
            pass

    _emit_progress(45.0, "core_modules")
    from framescale import reuse
    import uvicorn
    from framescale.api import create_app
    from framescale.service import FrameScaleService

    checked_urls: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "ok": False,
        "version": version.get_current_version(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": str(Path(sys.executable).resolve()),
        "bundle_root": str(config.resolve_bundle_root()),
        "app_root": str(config.resolve_app_root()),
        "frontend_dir": str(config.FRONTEND_DIR),
        "webview_renderer": None,
        "checked_urls": checked_urls,
        "error": None,
    }
    try:
        index_html = config.FRONTEND_DIR / "index.html"
        if not config.FRONTEND_DIR.is_dir() or not index_html.is_file():
            raise FileNotFoundError(f"未找到内置前端资源：{index_html}")

        report["reuse_native_accel"] = bool(reuse.NATIVE_ACCEL_AVAILABLE)
        report["reuse_accel_backend"] = str(reuse.NATIVE_ACCEL_BACKEND)
        report["reuse_algorithm"] = reuse.ALGORITHM_VERSIONS["reuse"]

        _emit_progress(58.0, "webview_runtime")
        import webview

        if os.name == "nt":
            import webview.platforms.edgechromium  # noqa: F401
            import webview.platforms.winforms  # noqa: F401
            from webview.util import interop_dll_path

            for item in (
                "Microsoft.Web.WebView2.Core.dll",
                "Microsoft.Web.WebView2.WinForms.dll",
                "win-x64",
            ):
                resolved = Path(interop_dll_path(item))
                if not resolved.exists():
                    raise FileNotFoundError(f"WebView2 依赖缺失：{resolved}")
            report["webview_renderer"] = "edgechromium"
        else:
            report["webview_renderer"] = webview.__name__

        _emit_progress(68.0, "starting_service")
        host = "127.0.0.1"
        port = find_free_port(host)
        base_url = f"http://{host}:{port}"

        with tempfile.TemporaryDirectory(prefix="framescale-selftest-") as tmp:
            tmp_root = Path(tmp)
            test_cfg = config.AppConfig(
                data_dir=str(tmp_root / "data"),
                output_dir=str(tmp_root / "output"),
            )
            svc = FrameScaleService(cfg=test_cfg)
            app = create_app(svc)
            uv_config = uvicorn.Config(
                app,
                host=host,
                port=port,
                log_level="warning",
                access_log=False,
                log_config=None,
            )
            server = uvicorn.Server(uv_config)
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            server_thread = threading.Thread(target=server.run, daemon=True, name="framescale-selftest-api")
            server_thread.start()
            try:
                if not wait_for_server(f"{base_url}/api/config", timeout_s=15.0):
                    raise TimeoutError(f"自检 API 服务启动超时：{base_url}")

                assets = (
                    "/static/styles.css",
                    "/static/js/i18n.js",
                    "/static/js/app.js",
                    "/static/js/api.js",
                    "/static/js/utils.js",
                    "/static/js/review.js",
                    *(f"/static/locales/{lang}.json" for lang in config.SUPPORTED_LANGUAGES),
                )
                total_checks = 1 + len(assets) + 3
                done_checks = 0

                def _step_check() -> None:
                    nonlocal done_checks
                    done_checks += 1
                    pct = 74.0 + (22.0 * done_checks / max(1, total_checks))
                    _emit_progress(pct, "checking_assets", done=done_checks, total=total_checks)

                def _fetch(rel_path: str) -> tuple[int, bytes]:
                    with urllib.request.urlopen(f"{base_url}{rel_path}", timeout=5.0) as resp:
                        return int(resp.status), resp.read()

                status, body = _fetch("/")
                checked_urls.append({"path": "/", "status": status})
                if status != 200 or "FrameScale" not in body.decode("utf-8", errors="replace"):
                    raise RuntimeError(f"首页自检失败：status={status}")
                _step_check()

                for asset in assets:
                    status, asset_body = _fetch(asset)
                    checked_urls.append({"path": asset, "status": status})
                    if status != 200:
                        raise RuntimeError(f"静态资源自检失败：{asset} status={status}")
                    if asset.endswith(".json"):
                        parsed = json.loads(asset_body.decode("utf-8"))
                        if not isinstance(parsed, dict) or not parsed:
                            raise RuntimeError(f"多语言词典格式无效：{asset}")
                    _step_check()

                status, cfg_raw = _fetch("/api/config")
                checked_urls.append({"path": "/api/config", "status": status})
                if status != 200 or not isinstance(json.loads(cfg_raw.decode("utf-8")), dict):
                    raise RuntimeError(f"/api/config 自检失败：status={status}")
                _step_check()

                status, vid_raw = _fetch("/api/videos")
                checked_urls.append({"path": "/api/videos", "status": status})
                if status != 200 or not isinstance(json.loads(vid_raw.decode("utf-8")), list):
                    raise RuntimeError(f"/api/videos 自检失败：status={status}")
                _step_check()

                status, logs_raw = _fetch("/api/logs")
                checked_urls.append({"path": "/api/logs", "status": status})
                logs_obj = json.loads(logs_raw.decode("utf-8"))
                if status != 200 or not isinstance(logs_obj, dict) or "items" not in logs_obj:
                    raise RuntimeError(f"/api/logs 自检失败：status={status}")
                _step_check()
            finally:
                server.should_exit = True
                svc.shutdown(mode="pause", timeout=3.0)
                server_thread.join(timeout=3.0)

        report["ok"] = True
        _emit_progress(100.0, "done")
        try:
            from framescale import media as _media_mod
            report["pyav_available"] = bool(_media_mod.pyav_available())
            if _media_mod.pyav_available():
                import av as _av_mod
                report["pyav_version"] = str(_av_mod.__version__)
        except Exception as _av_exc:
            report["pyav_available"] = False
            report["pyav_error"] = str(_av_exc)
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"

    if report_path is not None:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


class _LocalServiceRuntime:
    """后台本地 FastAPI 服务及其生命周期句柄。"""

    def __init__(
        self,
        *,
        service: Any,
        server: Any,
        server_thread: threading.Thread,
        url: str,
    ) -> None:
        self.service = service
        self.server = server
        self.server_thread = server_thread
        self.url = url
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False

    def request_stop(self) -> None:
        try:
            self.server.should_exit = True
        except Exception:
            pass

    def shutdown(self, *, timeout: float = 6.0) -> None:
        """停止服务并等待 API 线程退出；重复调用安全。"""
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        try:
            self.service.shutdown(mode="pause", timeout=timeout)
        except Exception as exc:
            LOG.debug("关闭本地服务时出错，继续回收 API 线程：%s", exc)
        finally:
            self.request_stop()
            try:
                self.server_thread.join(timeout=min(3.0, max(0.1, timeout)))
            except Exception:
                pass


class _ServiceBootstrap:
    """在后台线程初始化并启动本地服务，供主线程并行准备桌面窗口。"""

    def __init__(
        self,
        *,
        config_path: Path,
        host: str,
        port: int,
        trace: ColdStartTrace,
    ) -> None:
        self._config_path = config_path
        self._host = host
        self._port = port
        self._trace = trace
        self._done = threading.Event()
        self._cancel_requested = threading.Event()
        self._lock = threading.Lock()
        self._runtime: _LocalServiceRuntime | None = None
        self._error: BaseException | None = None
        self.thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="framescale-api-bootstrap",
        )

    def start(self) -> None:
        self.thread.start()

    def cancel(self) -> None:
        self._cancel_requested.set()
        with self._lock:
            runtime = self._runtime
        if runtime is not None:
            runtime.shutdown(timeout=3.0)

    def wait(self, *, timeout: float = 30.0) -> _LocalServiceRuntime:
        if not self._done.wait(timeout):
            self.cancel()
            raise TimeoutError("本地服务初始化超时")
        with self._lock:
            error = self._error
            runtime = self._runtime
        if error is not None:
            raise error
        if runtime is None:
            raise RuntimeError("本地服务初始化已取消")
        return runtime

    def _run(self) -> None:
        try:
            runtime = _initialize_local_service(
                config_path=self._config_path,
                host=self._host,
                port=self._port,
                trace=self._trace,
            )
            with self._lock:
                if self._cancel_requested.is_set():
                    cancelled = True
                else:
                    self._runtime = runtime
                    cancelled = False
            if cancelled:
                runtime.shutdown(timeout=3.0)
        except BaseException as exc:
            with self._lock:
                self._error = exc
        finally:
            self._done.set()


def _initialize_local_service(
    *,
    config_path: Path,
    host: str,
    port: int,
    trace: ColdStartTrace,
) -> _LocalServiceRuntime:
    """后台线程入口：延迟导入核心模块、创建并等待本地服务就绪。"""
    from framescale import reuse as _reuse  # noqa: F401  # 保留在后台导入路径中，避免拖慢入口
    from framescale import service as service_module
    import uvicorn
    from framescale import api as api_module

    trace.mark("module_import", "核心模块导入完成")
    lang = resolve_desktop_language(config_path=config_path)
    _splash_update_text(t_desktop("desktop.splash.service", lang), stage=2)

    url = f"http://{host}:{port}"
    service: Any | None = None
    server: Any | None = None
    server_thread: threading.Thread | None = None
    try:
        service = service_module.FrameScaleService(config_path=config_path)
        app = api_module.create_app(service)
        uv_config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
            log_config=None,
        )
        server = uvicorn.Server(uv_config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        server_thread = threading.Thread(target=server.run, daemon=True, name="framescale-api")
        server_thread.start()

        if not wait_for_server(f"{url}/api/config", timeout_s=15.0):
            raise TimeoutError(f"本地 API 服务启动超时：{url}")

        runtime = _LocalServiceRuntime(
            service=service,
            server=server,
            server_thread=server_thread,
            url=url,
        )
        trace.mark("service_ready", "本地服务就绪")
        return runtime
    except Exception:
        if server is not None:
            try:
                server.should_exit = True
            except Exception:
                pass
        if service is not None:
            try:
                service.shutdown(mode="pause", timeout=3.0)
            except Exception:
                pass
        if server_thread is not None:
            server_thread.join(timeout=3.0)
        raise


def _format_ui_ready_metrics(metrics: dict[str, Any] | None) -> str:
    if not isinstance(metrics, dict) or not metrics:
        return ""
    parts: list[str] = []
    for key in ("module_start_ms", "queue_rendered_ms", "first_raf_ms", "sse_connected_ms"):
        val = metrics.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            parts.append(f"{key}={val:.1f}ms")
    return f" [{', '.join(parts)}]" if parts else ""


def _compute_centered_window_position(width: int, height: int) -> tuple[int, int] | None:
    """根据主显示器工作区（不含任务栏）计算窗口居中坐标 (x, y)。"""
    if os.name != "nt":
        return None
    try:
        user32 = _get_private_user32()
        rect = _WinRect()
        # SPI_GETWORKAREA = 0x0030
        if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return None
        work_w = rect.right - rect.left
        work_h = rect.bottom - rect.top
        if work_w <= 0 or work_h <= 0:
            return None
        x = rect.left + max(0, (work_w - int(width)) // 2)
        y = rect.top + max(0, (work_h - int(height)) // 2)
        return x, y
    except Exception as exc:
        LOG.debug("计算窗口居中坐标失败：%s", exc)
        return None


def _center_window_on_work_area(window: Any) -> bool:
    """在 WinForms 原生窗口首次显示前按实际尺寸再次居中到所在显示器工作区。"""
    if os.name != "nt" or window is None:
        return False
    form = getattr(window, "native", None)
    if form is None:
        return False
    try:
        import System.Windows.Forms as WinForms
        from System import Action
        from System.Drawing import Point

        def _apply() -> None:
            screen = WinForms.Screen.FromHandle(form.Handle)
            wa = screen.WorkingArea
            x = wa.X + max(0, (wa.Width - form.Width) // 2)
            y = wa.Y + max(0, (wa.Height - form.Height) // 2)
            form.Location = Point(x, y)

        if getattr(form, "InvokeRequired", False):
            form.Invoke(Action(_apply))
        else:
            _apply()
        return True
    except Exception as exc:
        LOG.debug("居中主窗口失败：%s", exc)
        return False


def _create_main_window_revealer(
    window: Any,
    bridge: DesktopBridge,
    trace: ColdStartTrace,
    *,
    splash: SplashScreenController | None = None,
    ready_event: threading.Event | None = None,
):
    """生成幂等的主窗口展示器：先显示已绘好的主窗口，再关闭置顶启动图，消除黑壳/空白闪烁。"""
    splash_controller = splash or _SPLASH
    lock = threading.Lock()
    revealed = False

    def _reveal(reason: str, metrics: dict[str, Any] | None = None) -> bool:
        nonlocal revealed
        with lock:
            if revealed:
                return False
            revealed = True

        if metrics:
            LOG.info("前端首屏打点 (%s)%s", reason, _format_ui_ready_metrics(metrics))

        if reason != "closed":
            _center_window_on_work_area(window)
            show_fn = getattr(window, "show", None)
            if callable(show_fn):
                try:
                    show_fn()
                except Exception as exc:
                    LOG.warning("显示主窗口失败 (%s)：%s", reason, exc)
            try:
                bridge.setup_native_window()
            except Exception as exc:
                LOG.debug("初始化原生窗口样式失败 (%s)：%s", reason, exc)

        splash_controller.close()
        if ready_event is not None:
            ready_event.set()
        trace.mark("window_revealed", f"主窗口就绪展示 ({reason})")
        return True

    return _reveal


def _bind_main_window_lifecycle(
    window: Any,
    bridge: DesktopBridge,
    trace: ColdStartTrace,
    *,
    splash: SplashScreenController | None = None,
    ready_event: threading.Event | None = None,
    abort_event: threading.Event | None = None,
    ui_ready_fallback_s: float = SPLASH_UI_READY_FALLBACK_S,
):
    """绑定主窗口事件；等待前端 ui_ready 后再原子切屏（保留 loaded 超时兜底防卡死）。"""
    splash_controller = splash or _SPLASH
    reveal_raw = _create_main_window_revealer(
        window,
        bridge,
        trace,
        splash=splash_controller,
        ready_event=ready_event,
    )
    fallback_timer_lock = threading.Lock()
    fallback_timer_holder: dict[str, threading.Timer | None] = {"timer": None}

    def _cancel_fallback_timer() -> None:
        with fallback_timer_lock:
            timer = fallback_timer_holder["timer"]
            fallback_timer_holder["timer"] = None
        if timer is not None:
            timer.cancel()

    def reveal(reason: str, metrics: dict[str, Any] | None = None) -> bool:
        _cancel_fallback_timer()
        if reason != "closed" and abort_event is not None and abort_event.is_set():
            return False
        return reveal_raw(reason, metrics)

    bridge.attach_ui_ready_handler(lambda metrics=None: reveal("ui_ready", metrics))

    def _on_shown(*_args: Any) -> None:
        bridge.setup_native_window()
        trace.mark("window_shown", "主窗口原生窗体已创建")

    def _on_loaded(*_args: Any) -> None:
        trace.mark("window_loaded", "主窗口页面资源加载完成")
        try:
            setattr(window, "_framescale_get_language", bridge.get_language)
        except Exception:
            pass
        _bind_native_drop(window)
        bridge.sync_window_state(bridge.is_maximized())
        if ready_event is not None and ready_event.is_set():
            return
        if ui_ready_fallback_s <= 0:
            reveal("loaded_fallback")
            return
        with fallback_timer_lock:
            if fallback_timer_holder["timer"] is None:
                timer = threading.Timer(ui_ready_fallback_s, reveal, args=("loaded_fallback",))
                timer.daemon = True
                timer.name = "framescale-ui-ready-fallback"
                fallback_timer_holder["timer"] = timer
                timer.start()

    def _on_closed(*_args: Any) -> None:
        _cancel_fallback_timer()
        reveal("closed")
        bridge.cleanup_native_window()

    window.events.closing += bridge.handle_window_closing
    window.events.shown += _on_shown
    window.events.loaded += _on_loaded
    window.events.maximized += lambda: bridge.sync_window_state(True)
    window.events.restored += lambda: bridge.sync_window_state(False)
    window.events.resized += lambda *_args: bridge.sync_window_state()
    window.events.closed += _on_closed
    return reveal


def _start_splash_watchdog(
    ready_event: threading.Event,
    *,
    timeout_s: float = SPLASH_FALLBACK_TIMEOUT_S,
    splash: SplashScreenController | None = None,
    on_timeout=None,
) -> threading.Thread:
    """主窗口长时间未完成首屏渲染时自动显示主窗口并关闭启动图，避免异常滞留。"""
    splash_controller = splash or _SPLASH

    def _watch() -> None:
        if ready_event.wait(timeout_s):
            return
        if ready_event.is_set():
            return
        LOG.warning("主窗口在 %.1f 秒内未完成首屏渲染，自动显示窗口并关闭启动图兜底", timeout_s)
        if callable(on_timeout):
            on_timeout()
        else:
            splash_controller.close()

    thread = threading.Thread(target=_watch, daemon=True, name="framescale-splash-watchdog")
    thread.start()
    return thread


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="FrameScale 桌面端")
    parser.add_argument("--self-test", action="store_true", help="运行无窗口自检并退出")
    parser.add_argument("--self-test-report", type=Path, default=None, help="将自检 JSON 报告写入指定路径")
    parser.add_argument("--self-test-progress", type=Path, default=None, help="将自检实时进度 JSON 写入指定路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    # --self-test 必须在入口最早期关闭启动图，避免无头自检期间残留置顶窗口。
    if "--self-test" in raw_args:
        _splash_close()
    args, _ = _build_parser().parse_known_args(raw_args)
    if args.self_test:
        if args.self_test_progress is not None:
            report = run_self_test(args.self_test_report, progress_path=args.self_test_progress)
        else:
            report = run_self_test(args.self_test_report)
        if sys.stdout is not None:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    entry_at = time.monotonic()
    trace = ColdStartTrace(_PROCESS_STARTED_AT)
    log_path: Path | None = None
    bootstrap: _ServiceBootstrap | None = None
    bridge: DesktopBridge | None = None
    app_mutex_handle: int | None = None
    window_ready = threading.Event()
    runtime_holder: dict[str, _LocalServiceRuntime | None] = {"runtime": None}
    lang = config.DEFAULT_LANGUAGE
    try:
        app_mutex_handle = _acquire_app_mutex()
        cfg_path = config.REPO_ROOT / config.DEFAULT_CONFIG_FILENAME
        try:
            cfg = config.load_app_config(cfg_path)
        except Exception:
            cfg = config.AppConfig()
        lang = resolve_desktop_language(cfg)
        log_path = _configure_logging(cfg)
        LOG.info("FrameScale v%s 启动", version.get_current_version())
        try:
            cleaned = updater.cleanup_update_artifacts()
            if cleaned:
                LOG.info("已清理上次更新遗留备份与临时文件：%d 项", len(cleaned))
        except Exception as exc:
            LOG.debug("清理更新残留文件失败（已忽略）：%s", exc)
        trace.mark("entry", "入口启动", at=entry_at)

        if os.name == "nt":
            wv2_status = _detect_windows_webview2_runtime()
            if not wv2_status.get("ok"):
                reason = str(wv2_status.get("reason") or "missing_runtime")
                LOG.error("启动前未检测到可用的 Microsoft Edge WebView2 运行时（reason=%s）", reason)
                _show_webview2_missing_dialog(lang, reason=reason, log_path=log_path)
                return 1

        _splash_update_text(t_desktop("desktop.splash.initial", lang), stage=0)

        host = "127.0.0.1"
        port = find_free_port(host)
        url = f"http://{host}:{port}"

        # 本地服务初始化与桌面端框架导入/窗口对象创建并行执行。
        bootstrap = _ServiceBootstrap(
            config_path=cfg_path,
            host=host,
            port=port,
            trace=trace,
        )
        _splash_update_text(t_desktop("desktop.splash.modules", lang), stage=1)
        bootstrap.start()

        try:
            import webview
        except ImportError:
            msg = t_desktop("desktop.error.pywebview_missing", lang)
            LOG.error("%s", msg)
            if sys.stderr is not None:
                print(msg, file=sys.stderr)
            else:
                _show_error_dialog("FrameScale", msg)
            return 1
        trace.mark("desktop_import", "桌面框架导入完成")
        _splash_update_text(t_desktop("desktop.splash.window", lang), stage=3)

        # Windows 下使用原生 WM_NCLBUTTONDOWN + HTCAPTION 拖拽（支持最大化拖出还原与 Aero Snap），
        # 禁用 pywebview 内置 JS mousemove -> SetWindowPos 循环防止双重拖拽冲突。
        if os.name == "nt":
            try:
                webview.settings["DRAG_REGION_SELECTOR"] = ".__framescale-no-js-drag"
            except Exception:
                pass

        def _request_server_stop() -> None:
            runtime = runtime_holder.get("runtime")
            if runtime is not None:
                runtime.request_stop()

        # create_window 仅构造窗口描述；先以 hidden=True 隐藏创建，等前端首帧就绪后再原子展示并关闭启动图。
        _set_windows_app_user_model_id()
        icon_path = resolve_app_icon_path()
        bridge = DesktopBridge(None, on_shutdown_request=_request_server_stop, base_url=url)
        bridge._language = lang
        desktop_url = f"{url}/?desktop=1"
        window_kwargs: dict[str, Any] = {
            "url": desktop_url,
            "js_api": bridge,
            "width": 1320,
            "height": 820,
            "min_size": (820, 520),
            "resizable": True,
            "frameless": True,
            "easy_drag": False,
            "hidden": True,
            "background_color": "#0b0f14",
        }
        centered_pos = _compute_centered_window_position(1320, 820)
        if centered_pos is not None:
            window_kwargs["x"], window_kwargs["y"] = centered_pos
        window = webview.create_window("FrameScale", **window_kwargs)
        bridge.attach_window(window)
        webview2_failed = threading.Event()
        reveal_window = _bind_main_window_lifecycle(
            window,
            bridge,
            trace,
            ready_event=window_ready,
            abort_event=webview2_failed,
        )

        runtime = bootstrap.wait(timeout=30.0)
        runtime_holder["runtime"] = runtime
        bridge.attach_service(runtime.service)
        _splash_update_text(t_desktop("desktop.splash.opening", lang), stage=4)
        _start_splash_watchdog(
            window_ready,
            on_timeout=lambda: reveal_window("watchdog_timeout"),
        )

        start_kwargs: dict[str, Any] = {"debug": False}
        if icon_path is not None:
            start_kwargs["icon"] = str(icon_path)
        storage_path = _resolve_webview_storage_path(cfg)
        if storage_path is not None:
            start_kwargs["private_mode"] = False
            start_kwargs["storage_path"] = str(storage_path)

        def _handle_webview2_init_failed(detail: str) -> None:
            webview2_failed.set()
            window_ready.set()
            LOG.error("WebView2 初始化失败，已中止等待并向用户提示：%s", detail)
            _splash_close()
            _show_webview2_missing_dialog(lang, error_detail=detail, log_path=log_path)
            destroy_fn = getattr(window, "destroy", None)
            if callable(destroy_fn):
                try:
                    destroy_fn()
                except Exception as exc:
                    LOG.debug("关闭失败主窗口异常：%s", exc)

        pywebview_logger = logging.getLogger("pywebview")
        wv2_watcher = _WebView2ErrorLogWatcher(_handle_webview2_init_failed)
        pywebview_logger.addHandler(wv2_watcher)
        try:
            webview.start(**start_kwargs)
        finally:
            pywebview_logger.removeHandler(wv2_watcher)
            window_ready.set()
            _splash_close()
        return 1 if webview2_failed.is_set() else 0
    except Exception as exc:
        LOG.exception("桌面端启动异常：%s", exc)
        _splash_close()
        if getattr(sys, "frozen", False) or sys.stderr is None:
            detail = t_desktop("desktop.error.startup_failed_detail", lang, error=exc)
            if log_path is not None:
                detail += "\n\n" + t_desktop("desktop.error.log_file_line", lang, path=log_path)
            _show_error_dialog(t_desktop("desktop.error.startup_failed_title", lang), detail)
        return 1
    finally:
        window_ready.set()
        _splash_close()
        if bootstrap is not None:
            bootstrap.cancel()
        if bridge is not None:
            bridge.cleanup_native_window()
        runtime = runtime_holder.get("runtime")
        if runtime is not None:
            runtime.shutdown(timeout=6.0)
        _release_app_mutex(app_mutex_handle)


if __name__ == "__main__":
    raise SystemExit(main())
