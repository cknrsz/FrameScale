"""FrameScale 应用内更新核心模块（面向用户级免提权安装形态）。

职责边界：
- 仅负责版本检查、清单解析、流式下载与完整性校验、离线预检、安全替换接力与失败回滚；
- 绝不触碰帧复用判重逻辑、两阶段/直跑流水线、analysis_spec 或断点 run_key；
- 绝不删除或覆盖用户配置、队列数据、原视频或已有成片。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from framescale import config
from framescale import version

LOG = logging.getLogger("framescale.updater")

SUPPORTED_PACKAGE_TYPES = ("zip", "exe", "installer")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# 替换用户级目录（zip / 增量模式）时必须无条件保留的用户数据、配置与安装器卸载文件（不区分大小写）
PRESERVED_USER_ENTRIES: frozenset[str] = frozenset(
    {
        config.DEFAULT_CONFIG_FILENAME.lower(),
        "data",
        "output",
        "logs",
        "tools",
        "unins000.exe",
        "unins000.dat",
        "unins000.msg",
        "framescale_update_staging",
        ".framescale_update_staging",
        ".framescale_update_cleanup.json",
    }
)
_UNINSTALLER_ENTRY_RE = re.compile(r"^unins\d+\.(exe|dat|msg)$", re.IGNORECASE)

# 增量更新策略常量：当变更下载量超过完整包 85% 时自动回退完整 zip 下载
INCREMENTAL_FALLBACK_RATIO = 0.85
INCREMENTAL_RANGE_MERGE_GAP_BYTES = 64 * 1024
INCREMENTAL_RANGE_MAX_BATCH_BYTES = 8 * 1024 * 1024

STAGING_DIR_NAME = ".framescale_update_staging"
CLEANUP_MARKER_FILENAME = ".framescale_update_cleanup.json"
DEFAULT_CHECK_TIMEOUT_S = 6.0
DEFAULT_DOWNLOAD_TIMEOUT_S = 20.0
DEFAULT_SELF_TEST_TIMEOUT_S = 90.0
DOWNLOAD_CHUNK_BYTES = 64 * 1024

# PyInstaller --onefile 子进程绝不能继承父进程的 _MEI 环境变量，否则父进程退出删掉 _MEI 后子进程会报 python312.dll 缺失
_PYI_INHERITED_ENV_KEYS: tuple[str, ...] = (
    "_MEIPASS2",
    "_PYI_APPLICATION_HOME_DIR",
    "_PYI_ARCHIVE_FILE",
    "_PYI_PARENT_PROCESS_LEVEL",
    "_PYI_SPLASH_IPC",
)


def clean_pyinstaller_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """清理从当前 PyInstaller --onefile 进程继承的 _MEI 环境变量与 PATH 条目。"""
    env = dict(os.environ if base_env is None else base_env)
    for key in _PYI_INHERITED_ENV_KEYS:
        env.pop(key, None)
    for tk_key in ("TCL_LIBRARY", "TK_LIBRARY"):
        val = env.get(tk_key, "")
        if "_mei" in val.lower():
            env.pop(tk_key, None)
    raw_path = env.get("PATH") or env.get("Path")
    if raw_path:
        sep = os.pathsep
        cleaned_parts = [p for p in raw_path.split(sep) if "_mei" not in p.lower()]
        path_key = "PATH" if "PATH" in env else "Path"
        env[path_key] = sep.join(cleaned_parts)
    return env


def prepare_transition_icon_png(icon_path: Path | None, out_dir: Path) -> str | None:
    """将 ICO/图片转为干净的 RGBA PNG（规避 .NET WinForms Icon.ToBitmap 解析 PNG-ICO 花屏）。"""
    if icon_path is None or not icon_path.is_file():
        return None
    dst_png = out_dir / "icon.png"
    try:
        from PIL import Image

        with Image.open(icon_path) as img:
            rgba = img.convert("RGBA")
            if rgba.size != (88, 88):
                rgba = rgba.resize((88, 88), Image.Resampling.LANCZOS)
            rgba.save(dst_png, format="PNG")
        return str(dst_png)
    except Exception as exc:
        LOG.debug("生成过渡窗口 PNG 图标失败 (%s)：%s", icon_path, exc)
        return None

# 过渡小框视觉常量（严格对齐 scripts/generate_splash.py 当前极简深色启动图配置）
TRANSITION_UI_THEME: dict[str, Any] = {
    "width": 400,
    "height": 116,
    "bg_color": "#0d121a",
    "border_color": "#223044",
    "icon_bg_color": "#131b27",
    "icon_border_color": "#243247",
    "title_color": "#f1f5f9",
    "subtitle_color": "#7d8da3",
    "bar_track_color": "#131b27",
    "bar_fill_start": "#38bdf8",
    "bar_fill_end": "#34d399",
}


class UpdateError(RuntimeError):
    """更新链路可预期错误，附带面向前端翻译的错误码与可选技术详情。"""

    def __init__(self, code: str, message: str, *, detail: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail or message


class UpdateCancelledError(UpdateError):
    """用户主动取消下载或预检。"""

    def __init__(self, message: str = "已取消更新") -> None:
        super().__init__("cancelled", message)


class _RangeUnsupportedError(RuntimeError):
    """远端服务器不支持 HTTP Range 局部下载，需平滑回退完整包下载。"""


@dataclass(frozen=True)
class UpdateFileEntry:
    """增量更新清单中的单个文件摘要（支持直链下载或 ZIP 内字节区间 Range 下载）。"""

    path: str
    sha256: str
    size: int
    url: str | None = None
    zip_offset: int | None = None
    zip_compressed_size: int | None = None
    zip_compress_type: int | None = None

    @property
    def download_size(self) -> int:
        if self.zip_offset is not None and self.zip_compressed_size is not None:
            return self.zip_compressed_size
        return self.size

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
        }
        if self.url:
            out["url"] = self.url
        if self.zip_offset is not None:
            out["zip_offset"] = self.zip_offset
        if self.zip_compressed_size is not None:
            out["zip_compressed_size"] = self.zip_compressed_size
        if self.zip_compress_type is not None:
            out["zip_compress_type"] = self.zip_compress_type
        return out


@dataclass(frozen=True)
class UpdateManifest:
    version: str
    package_type: Literal["zip", "exe", "installer"]
    url: str
    sha256: str
    size: int
    notes: str = ""
    silent_args: tuple[str, ...] = ()
    files_manifest_url: str | None = None
    files_manifest_sha256: str | None = None
    files_manifest_size: int | None = None
    files: tuple[UpdateFileEntry, ...] = ()
    installer_url: str | None = None
    installer_sha256: str | None = None
    installer_size: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "version": self.version,
            "package_type": self.package_type,
            "url": self.url,
            "sha256": self.sha256,
            "size": self.size,
            "notes": self.notes,
            "silent_args": list(self.silent_args),
        }
        if self.files_manifest_url:
            out["files_manifest_url"] = self.files_manifest_url
        if self.files_manifest_sha256:
            out["files_manifest_sha256"] = self.files_manifest_sha256
        if self.files_manifest_size is not None:
            out["files_manifest_size"] = self.files_manifest_size
        if self.files:
            out["files"] = [entry.to_dict() for entry in self.files]
        if self.installer_url:
            out["installer_url"] = self.installer_url
        if self.installer_sha256:
            out["installer_sha256"] = self.installer_sha256
        if self.installer_size is not None:
            out["installer_size"] = self.installer_size
        return out


def _validate_http_url(raw_url: str, *, base_url: str = "", field_name: str = "url") -> str:
    clean = str(raw_url or "").strip()
    if not clean:
        raise UpdateError("manifest_invalid", "更新清单缺少下载地址", detail=f"missing {field_name}")
    resolved = urllib.parse.urljoin(base_url, clean) if base_url else clean
    parsed = urllib.parse.urlparse(resolved)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise UpdateError(
            "manifest_invalid",
            "更新清单下载地址无效",
            detail=f"invalid {field_name}: {resolved!r}",
        )
    return resolved


def _normalize_manifest_relpath(raw_path: Any) -> str:
    if not isinstance(raw_path, str):
        raise UpdateError("manifest_invalid", "增量清单文件路径无效", detail=f"invalid path: {raw_path!r}")
    norm = raw_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/") or norm.endswith("/") or ":" in norm.split("/", 1)[0]:
        raise UpdateError("manifest_invalid", "增量清单包含非法路径", detail=f"unsafe path: {raw_path!r}")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts):
        raise UpdateError("manifest_invalid", "增量清单包含非法路径", detail=f"unsafe path: {raw_path!r}")
    return "/".join(parts)


def parse_files_manifest(
    raw: Any,
    *,
    base_url: str = "",
    default_archive_url: str = "",
) -> tuple[UpdateFileEntry, ...]:
    """解析增量更新文件级清单（兼容顶层 list 或 {\"files\": [...]} 对象）。"""
    items: Any
    if isinstance(raw, dict):
        items = raw.get("files")
    elif isinstance(raw, list):
        items = raw
    else:
        raise UpdateError("manifest_invalid", "增量清单格式无效", detail="files manifest must be list or object")

    if not isinstance(items, list):
        raise UpdateError("manifest_invalid", "增量清单缺少 files 列表", detail="missing files list")

    entries: list[UpdateFileEntry] = []
    seen_paths: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise UpdateError("manifest_invalid", "增量清单条目格式无效", detail=f"invalid entry: {item!r}")
        rel_path = _normalize_manifest_relpath(item.get("path"))
        low_key = rel_path.lower()
        if low_key in seen_paths:
            continue
        seen_paths.add(low_key)

        raw_sha = str(item.get("sha256") or "").strip().lower()
        if not _SHA256_RE.match(raw_sha):
            raise UpdateError("manifest_invalid", "增量清单校验值无效", detail=f"invalid sha256 for {rel_path}")

        raw_size = item.get("size")
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
            raise UpdateError("manifest_invalid", "增量清单文件大小无效", detail=f"invalid size for {rel_path}")

        zip_offset = item.get("zip_offset")
        zip_comp_size = item.get("zip_compressed_size")
        zip_comp_type = item.get("zip_compress_type")
        if zip_offset is not None:
            if isinstance(zip_offset, bool) or not isinstance(zip_offset, int) or zip_offset < 0:
                raise UpdateError("manifest_invalid", "增量清单偏移量无效", detail=f"invalid zip_offset for {rel_path}")
            if isinstance(zip_comp_size, bool) or not isinstance(zip_comp_size, int) or zip_comp_size < 0:
                raise UpdateError(
                    "manifest_invalid",
                    "增量清单压缩长度无效",
                    detail=f"invalid zip_compressed_size for {rel_path}",
                )
            if zip_comp_type is None:
                zip_comp_type = zipfile.ZIP_DEFLATED
            elif isinstance(zip_comp_type, bool) or not isinstance(zip_comp_type, int) or zip_comp_type not in (
                zipfile.ZIP_STORED,
                zipfile.ZIP_DEFLATED,
            ):
                raise UpdateError(
                    "manifest_invalid",
                    "增量清单压缩算法不受支持",
                    detail=f"unsupported zip_compress_type={zip_comp_type!r} for {rel_path}",
                )

        raw_entry_url = str(item.get("url") or "").strip()
        resolved_entry_url: str | None = None
        if raw_entry_url:
            resolved_entry_url = _validate_http_url(raw_entry_url, base_url=base_url, field_name=f"files[{rel_path}].url")
        elif zip_offset is not None and default_archive_url:
            resolved_entry_url = default_archive_url

        entries.append(
            UpdateFileEntry(
                path=rel_path,
                sha256=raw_sha,
                size=raw_size,
                url=resolved_entry_url,
                zip_offset=zip_offset,
                zip_compressed_size=zip_comp_size,
                zip_compress_type=zip_comp_type,
            )
        )
    return tuple(entries)


def parse_manifest(raw: dict[str, Any], *, base_url: str = "") -> UpdateManifest:
    """校验并解析更新清单 ``latest.json``。"""
    if not isinstance(raw, dict):
        raise UpdateError("manifest_invalid", "更新清单格式无效", detail="manifest root must be a JSON object")

    raw_version = raw.get("version")
    try:
        norm_ver = version.normalize_version(raw_version)
    except ValueError as exc:
        raise UpdateError("manifest_invalid", "更新清单版本号无效", detail=str(exc)) from exc
    if not norm_ver:
        raise UpdateError("manifest_invalid", "更新清单缺少版本号", detail="missing version")

    pkg_type = str(raw.get("package_type") or "").strip().lower()
    if pkg_type not in SUPPORTED_PACKAGE_TYPES:
        raise UpdateError(
            "manifest_invalid",
            "更新清单包类型不受支持",
            detail=f"unsupported package_type: {pkg_type!r}",
        )

    raw_url = str(raw.get("url") or "").strip()
    resolved_url = _validate_http_url(raw_url, base_url=base_url, field_name="url")

    raw_sha = str(raw.get("sha256") or "").strip().lower()
    if not _SHA256_RE.match(raw_sha):
        raise UpdateError(
            "manifest_invalid",
            "更新清单校验信息无效",
            detail=f"invalid sha256: {raw.get('sha256')!r}",
        )

    raw_size = raw.get("size")
    if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size <= 0:
        raise UpdateError(
            "manifest_invalid",
            "更新清单文件大小无效",
            detail=f"invalid size: {raw_size!r}",
        )

    raw_notes = raw.get("notes", "")
    notes = str(raw_notes) if raw_notes is not None else ""

    raw_silent = raw.get("silent_args")
    silent_args: tuple[str, ...] = ()
    if raw_silent is not None:
        if not isinstance(raw_silent, list) or not all(isinstance(x, str) for x in raw_silent):
            raise UpdateError(
                "manifest_invalid",
                "更新清单静默安装参数无效",
                detail=f"silent_args must be list[str], got {type(raw_silent).__name__}",
            )
        silent_args = tuple(raw_silent)

    # 可选增量清单字段（保持向后兼容，缺失时静默忽略）
    files_manifest_url: str | None = None
    files_manifest_sha256: str | None = None
    files_manifest_size: int | None = None
    raw_fm_url = str(raw.get("files_manifest_url") or "").strip()
    if raw_fm_url:
        files_manifest_url = _validate_http_url(raw_fm_url, base_url=base_url, field_name="files_manifest_url")
    raw_fm_sha = str(raw.get("files_manifest_sha256") or "").strip().lower()
    if raw_fm_sha:
        if not _SHA256_RE.match(raw_fm_sha):
            raise UpdateError("manifest_invalid", "增量清单校验值无效", detail=f"invalid files_manifest_sha256: {raw_fm_sha!r}")
        files_manifest_sha256 = raw_fm_sha
    raw_fm_size = raw.get("files_manifest_size")
    if raw_fm_size is not None:
        if isinstance(raw_fm_size, bool) or not isinstance(raw_fm_size, int) or raw_fm_size <= 0:
            raise UpdateError("manifest_invalid", "增量清单大小无效", detail=f"invalid files_manifest_size: {raw_fm_size!r}")
        files_manifest_size = raw_fm_size

    inline_files: tuple[UpdateFileEntry, ...] = ()
    if raw.get("files") is not None:
        inline_files = parse_files_manifest(raw["files"], base_url=base_url, default_archive_url=resolved_url)

    installer_url: str | None = None
    installer_sha256: str | None = None
    installer_size: int | None = None
    raw_inst_url = str(raw.get("installer_url") or "").strip()
    if raw_inst_url:
        installer_url = _validate_http_url(raw_inst_url, base_url=base_url, field_name="installer_url")
    raw_inst_sha = str(raw.get("installer_sha256") or "").strip().lower()
    if raw_inst_sha and _SHA256_RE.match(raw_inst_sha):
        installer_sha256 = raw_inst_sha
    raw_inst_size = raw.get("installer_size")
    if isinstance(raw_inst_size, int) and not isinstance(raw_inst_size, bool) and raw_inst_size > 0:
        installer_size = raw_inst_size

    return UpdateManifest(
        version=norm_ver,
        package_type=pkg_type,  # type: ignore[arg-type]
        url=resolved_url,
        sha256=raw_sha,
        size=raw_size,
        notes=notes,
        silent_args=silent_args,
        files_manifest_url=files_manifest_url,
        files_manifest_sha256=files_manifest_sha256,
        files_manifest_size=files_manifest_size,
        files=inline_files,
        installer_url=installer_url,
        installer_sha256=installer_sha256,
        installer_size=installer_size,
    )


def _build_ssl_context() -> ssl.SSLContext:
    """构造适用于源码与 PyInstaller 冻结态的 HTTPS SSLContext（优先使用 certifi CA 证书包）。"""
    try:
        import certifi

        cafile = certifi.where()
        if cafile and Path(cafile).is_file():
            return ssl.create_default_context(cafile=cafile)
    except Exception:
        pass
    return ssl.create_default_context()


def _make_request(url: str, *, extra_headers: dict[str, str] | None = None) -> urllib.request.Request:
    headers = {
        "User-Agent": f"FrameScale/{version.get_current_version()}",
        "Accept": "application/json, application/octet-stream, */*",
        "Cache-Control": "no-cache",
    }
    if extra_headers:
        headers.update(extra_headers)
    return urllib.request.Request(url, headers=headers)


def _urlopen(req: urllib.request.Request, *, timeout: float) -> Any:
    """统一打开 HTTP/HTTPS 请求（自动跟随 302 重定向并注入冻结态可用根证书）。"""
    if req.full_url.lower().startswith("https://"):
        return urllib.request.urlopen(req, timeout=timeout, context=_build_ssl_context())
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_files_manifest(
    url: str,
    *,
    expected_sha256: str | None = None,
    default_archive_url: str = "",
    timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
) -> tuple[UpdateFileEntry, ...]:
    """拉取并校验远端文件级增量清单 JSON。"""
    req = _make_request(url)
    try:
        with _urlopen(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise UpdateError("network_error", f"获取增量清单失败（HTTP {status}）", detail=f"HTTP {status}: {url}")
            final_url = resp.geturl() or url
            raw_bytes = resp.read(16 * 1024 * 1024)
    except UpdateError:
        raise
    except urllib.error.HTTPError as exc:
        raise UpdateError("network_error", f"获取增量清单失败（HTTP {exc.code}）", detail=str(exc)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError("network_error", "无法获取增量更新清单", detail=str(exc)) from exc

    if expected_sha256:
        actual_sha = hashlib.sha256(raw_bytes).hexdigest().lower()
        if actual_sha != expected_sha256.lower():
            raise UpdateError(
                "verify_failed",
                "增量更新清单校验未通过",
                detail=f"files_manifest sha256 mismatch: {actual_sha} != {expected_sha256.lower()}",
            )

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise UpdateError("manifest_invalid", "增量清单 JSON 解析失败", detail=str(exc)) from exc

    return parse_files_manifest(payload, base_url=final_url, default_archive_url=default_archive_url)


def fetch_manifest(url: str, *, timeout_s: float = DEFAULT_CHECK_TIMEOUT_S) -> UpdateManifest:
    """从静态 JSON 地址拉取并解析更新清单（支持重定向与超时）。"""
    clean_url = str(url or "").strip()
    if not clean_url:
        raise UpdateError("unconfigured", "暂未配置更新源")
    req = _make_request(clean_url)
    try:
        with _urlopen(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise UpdateError("network_error", f"获取更新信息失败（HTTP {status}）", detail=f"HTTP {status}: {clean_url}")
            final_url = resp.geturl() or clean_url
            raw_bytes = resp.read(2 * 1024 * 1024)
    except UpdateError:
        raise
    except urllib.error.HTTPError as exc:
        raise UpdateError("network_error", f"获取更新信息失败（HTTP {exc.code}）", detail=str(exc)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError("network_error", "无法连接更新服务器，请检查网络后重试", detail=str(exc)) from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise UpdateError("manifest_invalid", "更新清单解析失败", detail=str(exc)) from exc

    return parse_manifest(payload, base_url=final_url)


def check_for_update(
    *,
    mode: Literal["auto", "manual"] = "manual",
    manifest_url: str | None = None,
    current_version: str | None = None,
    skipped_version: str | None = None,
    timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
) -> dict[str, Any]:
    """检查是否存在可用更新，按 mode 决定是否尊重 ``skipped_version``。"""
    local_ver = version.normalize_version(current_version) if current_version else version.get_current_version()
    assert local_ver is not None
    resolved_url = (manifest_url if manifest_url is not None else version.get_manifest_url()).strip()

    if not resolved_url:
        return {
            "status": "unconfigured",
            "mode": mode,
            "configured": False,
            "has_update": False,
            "should_prompt": False,
            "skipped": False,
            "current_version": local_ver,
            "latest_version": None,
            "manifest": None,
            "error_code": None,
            "error_detail": None,
        }

    try:
        manifest = fetch_manifest(resolved_url, timeout_s=timeout_s)
    except UpdateError as exc:
        return {
            "status": "error",
            "mode": mode,
            "configured": True,
            "has_update": False,
            "should_prompt": False,
            "skipped": False,
            "current_version": local_ver,
            "latest_version": None,
            "manifest": None,
            "error_code": exc.code,
            "error_detail": exc.detail,
        }

    if not version.is_newer_version(manifest.version, local_ver):
        return {
            "status": "up_to_date",
            "mode": mode,
            "configured": True,
            "has_update": False,
            "should_prompt": False,
            "skipped": False,
            "current_version": local_ver,
            "latest_version": manifest.version,
            "manifest": manifest.to_dict(),
            "error_code": None,
            "error_detail": None,
        }

    norm_skipped: str | None = None
    if skipped_version:
        try:
            norm_skipped = version.normalize_version(skipped_version)
        except ValueError:
            norm_skipped = None

    is_skipped = False
    if mode == "auto" and norm_skipped is not None:
        if version.compare_versions(manifest.version, norm_skipped) == 0:
            is_skipped = True

    return {
        "status": "update_available",
        "mode": mode,
        "configured": True,
        "has_update": True,
        "should_prompt": not is_skipped,
        "skipped": is_skipped,
        "current_version": local_ver,
        "latest_version": manifest.version,
        "manifest": manifest.to_dict(),
        "error_code": None,
        "error_detail": None,
    }


def check_install_dir_writable(target_dir: Path) -> tuple[bool, str | None]:
    """预检目标安装目录是否可写（不弹 UAC、不崩溃）。"""
    try:
        target = Path(target_dir).resolve()
        if not target.exists():
            return False, f"目标目录不存在：{target}"
        if not target.is_dir():
            return False, f"目标路径不是目录：{target}"
        probe = target / f".framescale_write_probe_{os.getpid()}_{uuid.uuid4().hex[:8]}.tmp"
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        probe.unlink(missing_ok=True)
        return True, None
    except OSError as exc:
        return False, str(exc)


def resolve_install_target() -> tuple[Path, Path]:
    """解析当前程序的安装目录与主可执行文件路径。"""
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        return exe_path.parent, exe_path
    root = config.resolve_app_root()
    exe_candidate = root / "FrameScale.exe"
    return root, exe_candidate


def _is_preserved_entry(name: str, preserve_lower: set[str] | frozenset[str] | None = None) -> bool:
    clean = name.strip()
    low = clean.lower()
    entries = PRESERVED_USER_ENTRIES if preserve_lower is None else preserve_lower
    if low in entries:
        return True
    return bool(_UNINSTALLER_ENTRY_RE.match(clean))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().lower()


def compute_incremental_plan(
    target_dir: Path,
    entries: tuple[UpdateFileEntry, ...] | list[UpdateFileEntry],
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[list[UpdateFileEntry], list[UpdateFileEntry]]:
    """对比本地已安装目录与远端文件级清单，拆分为 (未变更可复用列表, 需下载变更列表)。"""
    unchanged: list[UpdateFileEntry] = []
    changed: list[UpdateFileEntry] = []
    root = Path(target_dir).resolve()

    for entry in entries:
        if cancel_event is not None and cancel_event.is_set():
            raise UpdateCancelledError()
        top_name = entry.path.split("/", 1)[0]
        if _is_preserved_entry(top_name):
            continue
        local_path = root / Path(entry.path)
        try:
            if local_path.is_file() and local_path.stat().st_size == entry.size:
                if _sha256_file(local_path) == entry.sha256.lower():
                    unchanged.append(entry)
                    continue
        except OSError:
            pass
        changed.append(entry)
    return unchanged, changed


def build_directory_update_archive(
    source_dir: Path,
    zip_path: Path,
    *,
    archive_url: str,
    top_prefix: str = "FrameScale",
    compress_type: int = zipfile.ZIP_DEFLATED,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """将 --onedir 产物目录打包为完整 ZIP 并生成精确的文件级 SHA-256 与 ZIP 字节偏移清单。"""
    src_root = Path(source_dir).resolve()
    if not src_root.is_dir():
        raise FileNotFoundError(f"打包源目录不存在：{src_root}")

    zip_path = Path(zip_path)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = top_prefix.strip("/")

    rel_files: list[tuple[str, Path]] = []
    for file_path in sorted(src_root.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(src_root).as_posix()
        top_name = rel.split("/", 1)[0]
        if _is_preserved_entry(top_name):
            continue
        rel_files.append((rel, file_path))

    # 1. 写入 ZIP 并记录每个文件的 SHA-256 与原始字节数
    meta_by_arcname: dict[str, tuple[str, str, int]] = {}
    with zipfile.ZipFile(zip_path, "w", compression=compress_type) as zf:
        for rel, file_path in rel_files:
            arcname = f"{prefix}/{rel}" if prefix else rel
            sha = _sha256_file(file_path)
            size = file_path.stat().st_size
            zf.write(file_path, arcname=arcname)
            meta_by_arcname[arcname] = (rel, sha, size)

    # 2. 精确读取 ZIP 每个本地文件头，计算压缩载荷起始字节偏移（供 HTTP Range 增量下载）
    entries: list[dict[str, Any]] = []
    with zipfile.ZipFile(zip_path, "r") as zf, open(zip_path, "rb") as raw_fh:
        for info in zf.infolist():
            meta = meta_by_arcname.get(info.filename)
            if meta is None:
                continue
            rel, sha, size = meta
            raw_fh.seek(info.header_offset)
            lfh = raw_fh.read(30)
            if len(lfh) != 30 or lfh[:4] != b"PK\x03\x04":
                raise RuntimeError(f"无效的 ZIP 本地文件头：{info.filename}")
            fname_len, extra_len = struct.unpack("<HH", lfh[26:30])
            data_offset = info.header_offset + 30 + fname_len + extra_len
            entries.append(
                {
                    "path": rel,
                    "sha256": sha,
                    "size": size,
                    "url": archive_url,
                    "zip_offset": data_offset,
                    "zip_compressed_size": info.compress_size,
                    "zip_compress_type": info.compress_type,
                }
            )

    zip_info = {
        "path": str(zip_path),
        "size": zip_path.stat().st_size,
        "sha256": _sha256_file(zip_path),
        "file_count": len(entries),
    }
    return zip_info, entries


def sync_uninstall_display_version(
    new_version: str,
    *,
    reg_subkey: str = version.APP_UNINSTALL_REG_SUBKEY,
    target_dir: Path | None = None,
) -> bool:
    """在 Windows 当前用户卸载注册表中同步更新 DisplayVersion（若已安装）。"""
    if os.name != "nt" or not reg_subkey or not new_version:
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            reg_subkey,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            if target_dir is not None:
                try:
                    inst_loc, _ = winreg.QueryValueEx(key, "InstallLocation")
                    if inst_loc:
                        norm_reg = os.path.normcase(os.path.normpath(str(inst_loc)))
                        norm_tgt = os.path.normcase(os.path.normpath(str(target_dir)))
                        if norm_reg != norm_tgt:
                            return False
                except OSError:
                    pass
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, str(new_version))
            return True
    except OSError:
        return False
    except Exception as exc:
        LOG.debug("同步卸载注册表 DisplayVersion 失败（已忽略）：%s", exc)
        return False


def extract_zip_safe(
    zip_path: Path,
    dest_dir: Path,
    *,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[float, str, int | None, int | None], None] | None = None,
) -> Path:
    """安全解压更新 ZIP（防止 Zip Slip 路径穿越，并自动展开单一顶层目录与上报进度）。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.infolist()
            if not members:
                raise UpdateError("extract_failed", "更新包内容为空", detail="empty zip archive")
            for info in members:
                rel = Path(info.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    raise UpdateError(
                        "extract_failed",
                        "更新包包含非法路径",
                        detail=f"unsafe zip member: {info.filename!r}",
                    )
                target = (dest_resolved / rel).resolve()
                try:
                    target.relative_to(dest_resolved)
                except ValueError as exc:
                    raise UpdateError(
                        "extract_failed",
                        "更新包包含非法路径",
                        detail=f"zip slip detected: {info.filename!r}",
                    ) from exc
            total_members = len(members)
            for idx, info in enumerate(members, 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise UpdateCancelledError()
                zf.extract(info, dest_resolved)
                if on_progress is not None:
                    on_progress((idx / total_members) * 100.0, "extracting", idx, total_members)
    except UpdateError:
        raise
    except (zipfile.BadZipFile, OSError) as exc:
        raise UpdateError("extract_failed", "更新包解压失败", detail=str(exc)) from exc

    top_entries = [p for p in dest_resolved.iterdir() if p.name != "__MACOSX"]
    if len(top_entries) == 1 and top_entries[0].is_dir():
        return top_entries[0]
    return dest_resolved


def locate_staged_executable(extracted_root: Path, expected_name: str = "FrameScale.exe") -> Path:
    """在解压目录中定位主可执行文件。"""
    direct = extracted_root / expected_name
    if direct.is_file():
        return direct
    for item in extracted_root.iterdir():
        if item.is_file() and item.name.lower() == expected_name.lower():
            return item
    exes = sorted(p for p in extracted_root.iterdir() if p.is_file() and p.suffix.lower() == ".exe")
    if len(exes) == 1:
        return exes[0]
    raise UpdateError(
        "selftest_failed",
        "更新包中未找到主程序文件",
        detail=f"expected {expected_name} in {extracted_root}",
    )


def run_staged_self_test(
    exe_path: Path,
    *,
    staging_dir: Path,
    timeout_s: float = DEFAULT_SELF_TEST_TIMEOUT_S,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[float, str, int | None, int | None], None] | None = None,
) -> dict[str, Any]:
    """替换前静默执行新版本 ``--self-test``，支持实时进度上报与即时取消。"""
    exe_path = Path(exe_path).resolve()
    if not exe_path.is_file():
        raise UpdateError("selftest_failed", "待验证的新版本程序不存在", detail=str(exe_path))

    run_uid = uuid.uuid4().hex[:8]
    report_path = staging_dir / f"selftest_{run_uid}.json"
    progress_path = staging_dir / f"selftest_{run_uid}_progress.json"
    env = clean_pyinstaller_env()
    env.pop(version.UPDATE_CURRENT_VERSION_ENV, None)
    env["FRAMESCALE_NO_SPLASH"] = "1"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    # 在子线程执行 Popen，防止 Windows Defender 扫描刚下载 EXE 时阻塞 CreateProcessW 导致进度条停在 2%
    proc_holder: dict[str, Any] = {"proc": None, "error": None}
    spawn_done = threading.Event()

    def _spawn_proc() -> None:
        try:
            proc_holder["proc"] = subprocess.Popen(
                [
                    str(exe_path),
                    "--self-test",
                    "--self-test-report",
                    str(report_path),
                    "--self-test-progress",
                    str(progress_path),
                ],
                cwd=str(exe_path.parent),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except OSError as exc:
            proc_holder["error"] = exc
        finally:
            spawn_done.set()

    threading.Thread(target=_spawn_proc, daemon=True, name="framescale-selftest-spawn").start()

    started_at = time.monotonic()
    deadline = started_at + timeout_s
    last_pct = 4.0
    if on_progress is not None:
        on_progress(last_pct, "unpacking", None, None)

    proc: subprocess.Popen[Any] | None = None
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                if proc is None and spawn_done.is_set():
                    proc = proc_holder["proc"]
                if proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=3.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                raise UpdateCancelledError()

            if proc is None and spawn_done.is_set():
                if proc_holder["error"] is not None:
                    raise UpdateError("selftest_failed", "无法启动新版本进行预检", detail=str(proc_holder["error"]))
                proc = proc_holder["proc"]

            ret = proc.poll() if proc is not None else None
            # 读取子进程写入的真实进度里程碑
            reported = False
            if progress_path.is_file():
                try:
                    pdata = json.loads(progress_path.read_text(encoding="utf-8"))
                    if isinstance(pdata, dict) and isinstance(pdata.get("percent"), (int, float)):
                        rpct = max(last_pct, min(100.0, float(pdata["percent"])))
                        last_pct = rpct
                        reported = True
                        if on_progress is not None:
                            on_progress(
                                rpct,
                                str(pdata.get("step") or "core_modules"),
                                pdata.get("done"),
                                pdata.get("total"),
                            )
                except (OSError, ValueError):
                    pass

            if ret is not None:
                break

            now = time.monotonic()
            if now >= deadline:
                if proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                raise UpdateError("selftest_failed", "新版本启动预检超时", detail=f"timeout after {timeout_s}s")

            # 在 Defender 扫描 / PyInstaller --onefile 自解压期间平滑推进至最多 42%
            if not reported:
                elapsed = max(0.0, now - started_at)
                smooth_pct = 5.0 + 37.0 * (1.0 - math.exp(-elapsed / 10.0))
                if smooth_pct > last_pct:
                    last_pct = min(42.0, smooth_pct)
                    if on_progress is not None:
                        on_progress(last_pct, "unpacking", None, None)

            time.sleep(0.15)
    finally:
        try:
            progress_path.unlink(missing_ok=True)
        except OSError:
            pass

    assert proc is not None

    if not report_path.is_file():
        raise UpdateError(
            "selftest_failed",
            "新版本启动预检未通过",
            detail=f"exit={proc.returncode}, no report generated",
        )

    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise UpdateError("selftest_failed", "新版本预检报告解析失败", detail=str(exc)) from exc

    if proc.returncode != 0 or report.get("ok") is not True or report.get("frozen") is not True:
        raise UpdateError(
            "selftest_failed",
            "新版本启动预检未通过",
            detail=f"exit={proc.returncode}, ok={report.get('ok')}, frozen={report.get('frozen')}, error={report.get('error')}",
        )
    if on_progress is not None:
        on_progress(100.0, "done", None, None)
    return report


def build_installer_command(
    installer_path: Path,
    silent_args: list[str] | tuple[str, ...] = (),
    *,
    install_dir: Path | None = None,
) -> list[str]:
    """为用户级静默安装包拼装参数列表（预留契约，不做实际安装包构建）。"""
    args = [str(installer_path)]
    if silent_args:
        for arg in silent_args:
            if install_dir is not None and "{install_dir}" in arg:
                args.append(arg.replace("{install_dir}", str(install_dir)))
            else:
                args.append(str(arg))
    else:
        args.extend(["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER"])
        if install_dir is not None:
            args.append(f"/DIR={install_dir}")
    return args


def _retry_fs_op(fn: Callable[[], Any], *, attempts: int = 20, delay_s: float = 0.2) -> Any:
    last_exc: OSError | None = None
    for idx in range(attempts):
        try:
            return fn()
        except OSError as exc:
            last_exc = exc
            if idx + 1 < attempts:
                time.sleep(delay_s)
    assert last_exc is not None
    raise last_exc


def apply_update_job(
    job: dict[str, Any],
    *,
    dry_run: bool = False,
    on_stage: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """执行更新替换与失败回滚（支持 exe / zip / installer 契约，含中文与空格路径）。"""
    pkg_type = str(job.get("package_type") or "").strip().lower()
    target_dir = Path(job["target_dir"])
    target_exe = Path(job["target_exe"])
    staged_path = Path(job["staged_path"])
    backup_path = Path(job["backup_path"])
    preserve_lower = {str(x).strip().lower() for x in (job.get("preserve_names") or PRESERVED_USER_ENTRIES)}

    if on_stage:
        on_stage("preparing")

    if pkg_type == "installer":
        cmd = build_installer_command(
            staged_path,
            job.get("silent_args") or (),
            install_dir=target_dir,
        )
        if dry_run:
            return {"ok": True, "dry_run": True, "package_type": "installer", "command": cmd}
        if on_stage:
            on_stage("applying")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(cmd, cwd=str(staged_path.parent), check=False, creationflags=creationflags)
        if proc.returncode != 0:
            raise UpdateError("apply_failed", "安装程序执行失败", detail=f"installer exit={proc.returncode}")
        return {"ok": True, "dry_run": False, "package_type": "installer", "command": cmd}

    if pkg_type == "exe":
        if on_stage:
            on_stage("applying")
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "package_type": "exe",
                "target_exe": str(target_exe),
                "backup_path": str(backup_path),
            }
        if not staged_path.is_file():
            raise UpdateError("apply_failed", "待替换程序文件缺失", detail=str(staged_path))
        backed_up = False
        try:
            if target_exe.exists():
                if backup_path.exists():
                    backup_path.unlink(missing_ok=True)
                _retry_fs_op(lambda: os.replace(target_exe, backup_path))
                backed_up = True
            _retry_fs_op(lambda: os.replace(staged_path, target_exe))
        except Exception as exc:
            # 回滚 .bak
            if backed_up and backup_path.exists():
                try:
                    _retry_fs_op(lambda: os.replace(backup_path, target_exe), attempts=10, delay_s=0.1)
                except Exception as rb_exc:
                    LOG.error("回滚旧版 EXE 失败：%s", rb_exc)
            raise UpdateError("apply_failed", "替换程序文件失败，已尝试恢复旧版本", detail=str(exc)) from exc
        return {
            "ok": True,
            "dry_run": False,
            "package_type": "exe",
            "target_exe": str(target_exe),
            "backup_path": str(backup_path),
        }

    if pkg_type == "zip":
        if on_stage:
            on_stage("applying")
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "package_type": "zip",
                "target_dir": str(target_dir),
                "backup_path": str(backup_path),
            }
        if not staged_path.is_dir():
            raise UpdateError("apply_failed", "待替换程序目录缺失", detail=str(staged_path))

        moved_to_backup: list[tuple[Path, Path]] = []
        placed_new: list[Path] = []
        try:
            if backup_path.exists():
                shutil.rmtree(backup_path, ignore_errors=True)
            backup_path.mkdir(parents=True, exist_ok=True)

            # 1. 备份旧目录中的程序文件/子目录（跳过用户数据、配置与卸载器文件）
            for item in list(target_dir.iterdir()):
                if _is_preserved_entry(item.name, preserve_lower):
                    continue
                if item.resolve() == backup_path.resolve():
                    continue
                dst_bak = backup_path / item.name
                _retry_fs_op(lambda src=item, dst=dst_bak: shutil.move(str(src), str(dst)))
                moved_to_backup.append((item, dst_bak))

            # 2. 移入新版本程序文件/子目录（同样绝不覆盖用户数据、配置与卸载器文件）
            for new_item in list(staged_path.iterdir()):
                if _is_preserved_entry(new_item.name, preserve_lower):
                    continue
                dst_target = target_dir / new_item.name
                _retry_fs_op(lambda src=new_item, dst=dst_target: shutil.move(str(src), str(dst)))
                placed_new.append(dst_target)
        except Exception as exc:
            # 回滚：清理已放入的新项，恢复备份项
            for placed in placed_new:
                try:
                    if placed.is_dir():
                        shutil.rmtree(placed, ignore_errors=True)
                    else:
                        placed.unlink(missing_ok=True)
                except OSError:
                    pass
            for orig_path, bak_item in reversed(moved_to_backup):
                try:
                    if bak_item.exists():
                        _retry_fs_op(lambda src=bak_item, dst=orig_path: shutil.move(str(src), str(dst)), attempts=10, delay_s=0.1)
                except Exception as rb_exc:
                    LOG.error("回滚旧版目录项失败 (%s)：%s", orig_path, rb_exc)
            raise UpdateError("apply_failed", "替换程序目录失败，已尝试恢复旧版本", detail=str(exc)) from exc

        reg_subkey = str(job.get("uninstall_reg_subkey") or "").strip()
        target_ver = str(job.get("target_version") or "").strip()
        if reg_subkey and target_ver:
            sync_uninstall_display_version(target_ver, reg_subkey=reg_subkey, target_dir=target_dir)

        return {
            "ok": True,
            "dry_run": False,
            "package_type": "zip",
            "target_dir": str(target_dir),
            "backup_path": str(backup_path),
        }

    raise UpdateError("apply_failed", f"不支持的更新包类型：{pkg_type}")


def write_cleanup_marker(target_dir: Path, paths: list[Path]) -> Path:
    """记录下次新版本成功启动后可安全清理的备份与临时路径。"""
    marker = target_dir / CLEANUP_MARKER_FILENAME
    payload = {
        "created_at": time.time(),
        "paths": [str(p) for p in paths],
    }
    marker.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return marker


def cleanup_update_artifacts(target_dir: Path | None = None) -> list[str]:
    """新版本成功启动后清理上次更新遗留的 .bak 备份与临时暂存目录。"""
    root = Path(target_dir) if target_dir is not None else resolve_install_target()[0]
    cleaned: list[str] = []
    marker = root / CLEANUP_MARKER_FILENAME
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            raw_paths = data.get("paths") if isinstance(data, dict) else []
            for raw in raw_paths or []:
                p = Path(str(raw))
                if not p.exists():
                    continue
                try:
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink(missing_ok=True)
                    if not p.exists():
                        cleaned.append(str(p))
                except OSError:
                    pass
        except Exception as exc:
            LOG.debug("读取更新清理标记失败：%s", exc)
        finally:
            try:
                marker.unlink(missing_ok=True)
            except OSError:
                pass

    staging_root = root / STAGING_DIR_NAME
    if staging_root.is_dir():
        try:
            shutil.rmtree(staging_root, ignore_errors=True)
            if not staging_root.exists():
                cleaned.append(str(staging_root))
        except OSError:
            pass
    return cleaned


def render_windows_handoff_ps1() -> str:
    """生成 Windows PowerShell 接力替换脚本（含同款极简深色 WinForms 过渡小框）。"""
    # 脚本内容全部从 UTF-8 JSON 任务文件读取路径与多语言文案，绝不将中文/空格路径直接拼进命令行。
    return r'''param(
    [Parameter(Mandatory = $true)]
    [string]$JobFile
)

$ErrorActionPreference = "Stop"

try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
} catch {
    exit 1
}

if (-not (Test-Path -LiteralPath $JobFile)) {
    exit 1
}

$job = Get-Content -LiteralPath $JobFile -Raw -Encoding UTF8 | ConvertFrom-Json

$ui = $job.ui_texts
$theme = $job.theme_colors

$titleText = if ($ui.title) { [string]$ui.title } else { "FrameScale" }
$msgPreparing = if ($ui.preparing) { [string]$ui.preparing } else { "Preparing update..." }
$msgApplying = if ($ui.applying) { [string]$ui.applying } else { "Applying update..." }
$msgLaunching = if ($ui.launching) { [string]$ui.launching } else { "Launching new version..." }
$msgFailedTitle = if ($ui.failed_title) { [string]$ui.failed_title } else { "FrameScale" }
$msgFailedBody = if ($ui.failed_body) { [string]$ui.failed_body } else { "Update failed. Previous version was restored." }

$winW = if ($theme.width) { [int]$theme.width } else { 400 }
$winH = if ($theme.height) { [int]$theme.height } else { 116 }

function Parse-HexColor([string]$hex, [System.Drawing.Color]$fallback) {
    try {
        return [System.Drawing.ColorTranslator]::FromHtml($hex)
    } catch {
        return $fallback
    }
}

$bgColor = Parse-HexColor $theme.bg_color ([System.Drawing.Color]::FromArgb(13, 18, 26))
$borderColor = Parse-HexColor $theme.border_color ([System.Drawing.Color]::FromArgb(34, 48, 68))
$titleColor = Parse-HexColor $theme.title_color ([System.Drawing.Color]::FromArgb(241, 245, 249))
$subColor = Parse-HexColor $theme.subtitle_color ([System.Drawing.Color]::FromArgb(125, 141, 163))
$trackColor = Parse-HexColor $theme.bar_track_color ([System.Drawing.Color]::FromArgb(19, 27, 39))
$fillStart = Parse-HexColor $theme.bar_fill_start ([System.Drawing.Color]::FromArgb(56, 189, 248))
$fillEnd = Parse-HexColor $theme.bar_fill_end ([System.Drawing.Color]::FromArgb(52, 211, 153))

$form = New-Object System.Windows.Forms.Form
$form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::None
$form.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$form.ClientSize = New-Object System.Drawing.Size($winW, $winH)
$form.BackColor = $bgColor
$form.TopMost = $true
$form.ShowInTaskbar = $false

$doubleBufferedProp = $form.GetType().GetProperty("DoubleBuffered", [System.Reflection.BindingFlags]::Instance -bor [System.Reflection.BindingFlags]::NonPublic)
if ($doubleBufferedProp) { $doubleBufferedProp.SetValue($form, $true, $null) }

$script:statusText = $msgPreparing
$script:phaseOffset = 0.0
$script:iconBitmap = $null

if ($job.icon_path -and (Test-Path -LiteralPath ([string]$job.icon_path))) {
    try {
        $bytes = [System.IO.File]::ReadAllBytes([string]$job.icon_path)
        $ms = New-Object System.IO.MemoryStream(,$bytes)
        $script:iconBitmap = [System.Drawing.Image]::FromStream($ms)
    } catch {}
}

$form.Add_Paint({
    param($sender, $e)
    $g = $e.Graphics
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
    $g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::ClearTypeGridFit

    # 1px outer border matching splash.png
    $pen = New-Object System.Drawing.Pen($borderColor, 1)
    $g.DrawRectangle($pen, 0, 0, $winW - 1, $winH - 1)
    $pen.Dispose()

    # Left app icon (44x44 at x=28, y=30)
    if ($script:iconBitmap) {
        $g.DrawImage($script:iconBitmap, 28, 30, 44, 44)
    } else {
        $ibBrush = New-Object System.Drawing.SolidBrush($trackColor)
        $ibPen = New-Object System.Drawing.Pen($borderColor, 1.5)
        $g.FillRectangle($ibBrush, 28, 30, 44, 44)
        $g.DrawRectangle($ibPen, 28, 30, 44, 44)
        $ibBrush.Dispose()
        $ibPen.Dispose()
    }

    # Title + status text aligned with splash.png (left=88)
    $titleFont = New-Object System.Drawing.Font("Segoe UI", 13.5, [System.Drawing.FontStyle]::Bold)
    $subFont = New-Object System.Drawing.Font("Microsoft YaHei UI", 9, [System.Drawing.FontStyle]::Regular)
    $tBrush = New-Object System.Drawing.SolidBrush($titleColor)
    $sBrush = New-Object System.Drawing.SolidBrush($subColor)
    $g.DrawString($titleText, $titleFont, $tBrush, 86, 26)
    $g.DrawString($script:statusText, $subFont, $sBrush, 88, 56)
    $titleFont.Dispose()
    $subFont.Dispose()
    $tBrush.Dispose()
    $sBrush.Dispose()

    # Slim animated cyan-blue progress bar along bottom
    $barX = 28
    $barY = $winH - 18
    $barW = $winW - 56
    $barH = 4
    $trackBrush = New-Object System.Drawing.SolidBrush($trackColor)
    $g.FillRectangle($trackBrush, $barX, $barY, $barW, $barH)
    $trackBrush.Dispose()

    $segW = [int]($barW * 0.34)
    $travel = $barW + $segW
    $pos = ([int]($script:phaseOffset * $travel)) - $segW
    $drawX = [Math]::Max($barX, $barX + $pos)
    $drawRight = [Math]::Min($barX + $barW, $barX + $pos + $segW)
    $drawW = $drawRight - $drawX
    if ($drawW -gt 1) {
        $rect = New-Object System.Drawing.Rectangle($drawX, $barY, $drawW, $barH)
        $grad = New-Object System.Drawing.Drawing2D.LinearGradientBrush(
            $rect,
            $fillStart,
            $fillEnd,
            [System.Drawing.Drawing2D.LinearGradientMode]::Horizontal
        )
        $g.FillRectangle($grad, $rect)
        $grad.Dispose()
    }
})

function Pump-UI([int]$ms = 40) {
    $deadline = [DateTime]::UtcNow.AddMilliseconds($ms)
    while ([DateTime]::UtcNow -lt $deadline) {
        $script:phaseOffset = ($script:phaseOffset + 0.025) % 1.0
        $form.Invalidate()
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 25
    }
}

function Set-Status([string]$text) {
    $script:statusText = $text
    $form.Invalidate()
    [System.Windows.Forms.Application]::DoEvents()
}

function Invoke-WithRetry([scriptblock]$Action, [int]$Attempts = 25, [int]$DelayMs = 200) {
    $lastErr = $null
    for ($i = 0; $i -lt $Attempts; $i++) {
        try {
            & $Action
            return
        } catch {
            $lastErr = $_
            Pump-UI $DelayMs
        }
    }
    throw $lastErr
}

$form.Show()
$form.Refresh()
Pump-UI 120

try {
    # 1. Wait for old process to exit cleanly
    Set-Status $msgPreparing
    $oldPid = [int]$job.old_pid
    $waitDeadline = [DateTime]::UtcNow.AddSeconds(30)
    while ($oldPid -gt 0 -and [DateTime]::UtcNow -lt $waitDeadline) {
        $proc = Get-Process -Id $oldPid -ErrorAction SilentlyContinue
        if (-not $proc) { break }
        Pump-UI 120
    }
    Pump-UI 200

    # 2. Apply replacement with backup & rollback
    Set-Status $msgApplying
    $pkgType = [string]$job.package_type
    $targetDir = [string]$job.target_dir
    $targetExe = [string]$job.target_exe
    $stagedPath = [string]$job.staged_path
    $backupPath = [string]$job.backup_path
    $preserveSet = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($name in $job.preserve_names) {
        [void]$preserveSet.Add([string]$name)
    }

    if ($pkgType -eq "exe") {
        $backedUp = $false
        try {
            if (Test-Path -LiteralPath $targetExe) {
                if (Test-Path -LiteralPath $backupPath) {
                    Remove-Item -LiteralPath $backupPath -Force -ErrorAction SilentlyContinue
                }
                Invoke-WithRetry { Move-Item -LiteralPath $targetExe -Destination $backupPath -Force }
                $backedUp = $true
            }
            Invoke-WithRetry { Move-Item -LiteralPath $stagedPath -Destination $targetExe -Force }
        } catch {
            if ($backedUp -and (Test-Path -LiteralPath $backupPath)) {
                try {
                    Invoke-WithRetry { Move-Item -LiteralPath $backupPath -Destination $targetExe -Force } 10 150
                } catch {}
            }
            throw
        }
    } elseif ($pkgType -eq "zip") {
        $movedList = New-Object System.Collections.ArrayList
        $placedList = New-Object System.Collections.ArrayList
        try {
            if (Test-Path -LiteralPath $backupPath) {
                Remove-Item -LiteralPath $backupPath -Recurse -Force -ErrorAction SilentlyContinue
            }
            New-Item -ItemType Directory -Path $backupPath -Force | Out-Null
            $backupResolved = (Resolve-Path -LiteralPath $backupPath).Path

            $existingItems = Get-ChildItem -LiteralPath $targetDir -Force
            foreach ($item in $existingItems) {
                if ($preserveSet.Contains($item.Name) -or ($item.Name -match '^unins\d+\.(exe|dat|msg)$')) { continue }
                if ($item.FullName -ieq $backupResolved) { continue }
                $dstBak = Join-Path $backupPath $item.Name
                Invoke-WithRetry { Move-Item -LiteralPath $item.FullName -Destination $dstBak -Force }
                [void]$movedList.Add(@{ Orig = $item.FullName; Bak = $dstBak })
            }

            $newItems = Get-ChildItem -LiteralPath $stagedPath -Force
            foreach ($nItem in $newItems) {
                if ($preserveSet.Contains($nItem.Name) -or ($nItem.Name -match '^unins\d+\.(exe|dat|msg)$')) { continue }
                $dstTarget = Join-Path $targetDir $nItem.Name
                Invoke-WithRetry { Move-Item -LiteralPath $nItem.FullName -Destination $dstTarget -Force }
                [void]$placedList.Add($dstTarget)
            }
        } catch {
            foreach ($p in $placedList) {
                try { Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction SilentlyContinue } catch {}
            }
            for ($i = $movedList.Count - 1; $i -ge 0; $i--) {
                $entry = $movedList[$i]
                if (Test-Path -LiteralPath $entry.Bak) {
                    try { Invoke-WithRetry { Move-Item -LiteralPath $entry.Bak -Destination $entry.Orig -Force } 10 150 } catch {}
                }
            }
            throw
        }
    } elseif ($pkgType -eq "installer") {
        $iArgs = @()
        foreach ($a in $job.installer_args) { $iArgs += [string]$a }
        $p = Start-Process -FilePath $stagedPath -ArgumentList $iArgs -PassThru -WindowStyle Hidden
        while (-not $p.HasExited) { Pump-UI 120 }
        if ($p.ExitCode -ne 0) {
            throw "Installer exited with code $($p.ExitCode)"
        }
    }

    # 2.5 Sync HKCU Uninstall DisplayVersion if installed via Inno Setup
    if ($job.uninstall_reg_subkey -and $job.target_version) {
        try {
            $regPath = "HKCU:\" + ([string]$job.uninstall_reg_subkey)
            if (Test-Path -LiteralPath $regPath) {
                $props = Get-ItemProperty -LiteralPath $regPath -ErrorAction SilentlyContinue
                $shouldUpdate = $true
                if ($props -and $props.InstallLocation) {
                    $regLoc = ([string]$props.InstallLocation).TrimEnd('\', '/')
                    $tgtLoc = $targetDir.TrimEnd('\', '/')
                    if ($regLoc -and ($regLoc -ine $tgtLoc)) {
                        $shouldUpdate = $false
                    }
                }
                if ($shouldUpdate) {
                    Set-ItemProperty -LiteralPath $regPath -Name "DisplayVersion" -Value ([string]$job.target_version) -ErrorAction SilentlyContinue
                }
            }
        } catch {}
    }

    # 3. Launch new version (clearing spoofed old version / no-splash / PyInstaller _MEI env vars)
    Set-Status $msgLaunching
    foreach ($envKey in $job.clear_env) {
        if ($envKey) {
            [Environment]::SetEnvironmentVariable([string]$envKey, $null, "Process")
        }
    }
    foreach ($pyiKey in @("FRAMESCALE_NO_SPLASH", "_MEIPASS2", "_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL", "_PYI_SPLASH_IPC")) {
        [Environment]::SetEnvironmentVariable($pyiKey, $null, "Process")
    }
    foreach ($tkKey in @("TCL_LIBRARY", "TK_LIBRARY")) {
        $tkVal = [Environment]::GetEnvironmentVariable($tkKey, "Process")
        if ($tkVal -and $tkVal.ToLower().Contains("_mei")) {
            [Environment]::SetEnvironmentVariable($tkKey, $null, "Process")
        }
    }
    $curPath = [Environment]::GetEnvironmentVariable("PATH", "Process")
    if ($curPath) {
        $cleanParts = $curPath.Split([System.IO.Path]::PathSeparator) | Where-Object { $_ -and -not $_.ToLower().Contains("_mei") }
        [Environment]::SetEnvironmentVariable("PATH", ($cleanParts -join [System.IO.Path]::PathSeparator), "Process")
    }
    if (Test-Path -LiteralPath $targetExe) {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $targetExe
        $psi.WorkingDirectory = $targetDir
        $psi.UseShellExecute = $false
        [void][System.Diagnostics.Process]::Start($psi)
    }

    # Keep transition card visible briefly so new version's pyi_splash takes over smoothly
    Pump-UI 500
    $form.Close()
    $form.Dispose()
    exit 0
} catch {
    $errMsg = $_.Exception.Message
    try {
        $form.TopMost = $false
        $form.Hide()
        [System.Windows.Forms.MessageBox]::Show(
            "$msgFailedBody`r`n`r`n$errMsg",
            $msgFailedTitle,
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
    } catch {}
    try {
        $form.Close()
        $form.Dispose()
    } catch {}
    exit 1
}
'''


def write_handoff_files(
    job: dict[str, Any],
    *,
    helper_dir: Path,
) -> tuple[Path, Path]:
    """写入 UTF-8 JSON 任务文件与 UTF-8 BOM PowerShell 接力脚本。"""
    helper_dir.mkdir(parents=True, exist_ok=True)
    job_path = helper_dir / "update_job.json"
    script_path = helper_dir / "apply_update.ps1"
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # PowerShell 5.1 需要 UTF-8 BOM 才能无损解析中文字符串
    script_path.write_text(render_windows_handoff_ps1(), encoding="utf-8-sig")
    return script_path, job_path


def launch_handoff_helper(script_path: Path, job_path: Path) -> subprocess.Popen[Any]:
    """以隐藏无黑框方式分离启动 Windows PowerShell 过渡更新接力脚本。"""
    if os.name != "nt":
        raise UpdateError("unsupported_platform", "当前平台暂不支持自动替换重启")
    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh") or "powershell.exe"
    cmd = [
        ps_exe,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
        "-JobFile",
        str(job_path),
    ]
    # Windows CreateProcess 禁止同时传入 CREATE_NO_WINDOW 与 DETACHED_PROCESS（否则 PowerShell 会静默空退）
    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    return subprocess.Popen(
        cmd,
        cwd=str(script_path.parent),
        env=clean_pyinstaller_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )


@dataclass
class UpdateProgressSnapshot:
    phase: str = "idle"
    current_version: str = field(default_factory=version.get_current_version)
    target_version: str | None = None
    package_type: str | None = None
    update_mode: str | None = None
    downloaded_bytes: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    speed_bps: float = 0.0
    eta_s: float | None = None
    indeterminate: bool = False
    stage_step: str | None = None
    stage_done: int | None = None
    stage_total: int | None = None
    error_code: str | None = None
    error_detail: str | None = None
    ready_to_apply: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UpdateManager:
    """线程安全的应用内更新状态机：检查、下载、校验、预检与交接重启。"""

    def __init__(
        self,
        *,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        has_active_tasks_fn: Callable[[], bool] | None = None,
        target_resolver: Callable[[], tuple[Path, Path]] = resolve_install_target,
        self_test_runner: Callable[..., dict[str, Any]] = run_staged_self_test,
        handoff_launcher: Callable[[Path, Path], Any] = launch_handoff_helper,
    ) -> None:
        self._lock = threading.RLock()
        self._on_progress = on_progress
        self._has_active_tasks_fn = has_active_tasks_fn
        self._target_resolver = target_resolver
        self._self_test_runner = self_test_runner
        self._handoff_launcher = handoff_launcher

        self._state = UpdateProgressSnapshot()
        self._last_check: dict[str, Any] | None = None
        self._last_manifest: UpdateManifest | None = None
        self._cancel_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._staging_dir: Path | None = None
        self._prepared_job: dict[str, Any] | None = None

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            snap = self._state.to_dict()
            snap["current_version"] = version.get_current_version()
            snap["configured"] = bool(version.get_manifest_url())
            snap["last_check"] = dict(self._last_check) if self._last_check else None
            return snap

    def _emit_locked(self) -> None:
        cb = self._on_progress
        if cb is None:
            return
        payload = self._state.to_dict()
        payload["current_version"] = version.get_current_version()
        try:
            cb(payload)
        except Exception as exc:
            LOG.debug("广播更新进度失败：%s", exc)

    def _cleanup_staging_locked(self) -> None:
        staging = self._staging_dir
        self._staging_dir = None
        self._prepared_job = None
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    def check(
        self,
        *,
        mode: Literal["auto", "manual"] = "manual",
        manifest_url: str | None = None,
        skipped_version: str | None = None,
        timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
    ) -> dict[str, Any]:
        result = check_for_update(
            mode=mode,
            manifest_url=manifest_url,
            skipped_version=skipped_version,
            timeout_s=timeout_s,
        )
        with self._lock:
            self._last_check = result
            if result.get("manifest"):
                try:
                    self._last_manifest = parse_manifest(result["manifest"])
                except UpdateError:
                    self._last_manifest = None
            else:
                self._last_manifest = None
        return result

    def start_download(
        self,
        *,
        manifest_url: str | None = None,
        manifest: UpdateManifest | None = None,
        ui_texts: dict[str, str] | None = None,
        icon_path: Path | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return self.get_status()
            if self._has_active_tasks_fn is not None and self._has_active_tasks_fn():
                raise UpdateError(
                    "active_tasks",
                    "当前有正在进行的帧检查或超分任务，请等待完成或先暂停保存进度后再更新",
                )
            chosen = manifest or self._last_manifest
            if chosen is None:
                res = check_for_update(mode="manual", manifest_url=manifest_url)
                if res.get("status") != "update_available" or not res.get("manifest"):
                    raise UpdateError(
                        res.get("error_code") or "no_update",
                        "未检测到可用更新",
                        detail=res.get("error_detail"),
                    )
                chosen = parse_manifest(res["manifest"])
                self._last_manifest = chosen

            target_dir, target_exe = self._target_resolver()
            writable, write_err = check_install_dir_writable(target_dir)
            if not writable:
                raise UpdateError(
                    "dir_not_writable",
                    "当前程序所在目录没有写入权限，无法应用更新。请将程序移动到当前用户可写目录后再试。",
                    detail=write_err,
                )

            self._cleanup_staging_locked()
            self._cancel_event.clear()
            self._state = UpdateProgressSnapshot(
                phase="downloading",
                current_version=version.get_current_version(),
                target_version=chosen.version,
                package_type=chosen.package_type,
                downloaded_bytes=0,
                total_bytes=chosen.size,
                percent=0.0,
                speed_bps=0.0,
                eta_s=None,
                indeterminate=False,
                error_code=None,
                error_detail=None,
                ready_to_apply=False,
            )
            self._emit_locked()

            worker = threading.Thread(
                target=self._run_download_and_stage,
                args=(chosen, target_dir, target_exe, ui_texts, icon_path),
                daemon=True,
                name="framescale-updater",
            )
            self._worker = worker
            worker.start()
            return self.get_status()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            self._cancel_event.set()
            worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=3.0)
        with self._lock:
            self._cleanup_staging_locked()
            self._state = UpdateProgressSnapshot(
                phase="cancelled",
                current_version=version.get_current_version(),
                target_version=self._state.target_version,
                package_type=self._state.package_type,
            )
            self._emit_locked()
            return self.get_status()

    def _try_incremental_stage(
        self,
        manifest: UpdateManifest,
        target_dir: Path,
        target_exe: Path,
        run_dir: Path,
    ) -> Path | None:
        """尝试文件级增量更新（仅下载变更/新增文件）；条件不满足或服务端不支持 Range 时返回 None 以回退完整 zip。"""
        if manifest.package_type != "zip":
            return None
        if not manifest.files and not manifest.files_manifest_url:
            return None
        if not target_exe.is_file():
            LOG.info("本地缺少基准程序文件，跳过增量模式并回退完整包下载")
            return None

        entries: tuple[UpdateFileEntry, ...]
        if manifest.files:
            entries = manifest.files
        else:
            assert manifest.files_manifest_url is not None
            try:
                entries = fetch_files_manifest(
                    manifest.files_manifest_url,
                    expected_sha256=manifest.files_manifest_sha256,
                    default_archive_url=manifest.url,
                )
            except UpdateCancelledError:
                raise
            except UpdateError as exc:
                LOG.warning("拉取增量清单失败，平滑回退完整包下载：%s (%s)", exc, exc.detail)
                return None

        if not entries:
            return None

        unchanged, changed = compute_incremental_plan(
            target_dir,
            entries,
            cancel_event=self._cancel_event,
        )
        if not unchanged:
            LOG.info("本地目录无匹配基准文件，回退完整包下载")
            return None
        if any(not entry.url for entry in changed):
            LOG.warning("增量清单存在缺少下载地址的变更项，回退完整包下载")
            return None

        total_delta_bytes = sum(entry.download_size for entry in changed)
        if manifest.size > 0 and total_delta_bytes >= int(manifest.size * INCREMENTAL_FALLBACK_RATIO):
            LOG.info(
                "增量变更量 (%d B) 接近完整包 (%d B)，回退完整包下载",
                total_delta_bytes,
                manifest.size,
            )
            return None

        assembled_dir = run_dir / "assembled"
        assembled_dir.mkdir(parents=True, exist_ok=True)
        resolved_assembled = assembled_dir.resolve()

        def _safe_dest(rel_path: str) -> Path:
            dst = (resolved_assembled / Path(rel_path)).resolve()
            try:
                dst.relative_to(resolved_assembled)
            except ValueError as exc:
                raise UpdateError("manifest_invalid", "增量清单包含非法路径", detail=rel_path) from exc
            dst.parent.mkdir(parents=True, exist_ok=True)
            return dst

        # 1. 本地复用未变更文件（零网络开销；同卷优先硬链接避免复制数百 MB DLL 触发杀软重扫，失败回退 copy2）
        for entry in unchanged:
            if self._cancel_event.is_set():
                raise UpdateCancelledError()
            src = target_dir / Path(entry.path)
            dst = _safe_dest(entry.path)
            try:
                if dst.exists():
                    dst.unlink()
                os.link(src, dst)
            except OSError:
                shutil.copy2(src, dst)

        # 2. 按变更字节总数流式下载差异文件（支持直链 GET 与 ZIP 字节区间合并 Range GET）
        downloaded = 0
        total = total_delta_bytes
        started_at = time.monotonic()
        last_emit_at = 0.0
        last_sample_at = started_at
        last_sample_bytes = 0
        speed_bps = 0.0

        with self._lock:
            self._state.phase = "downloading"
            self._state.update_mode = "incremental"
            self._state.downloaded_bytes = 0
            self._state.total_bytes = total
            self._state.percent = 100.0 if total == 0 else 0.0
            self._state.speed_bps = 0.0
            self._state.eta_s = None
            self._state.indeterminate = False
            self._emit_locked()

        def _record_bytes(delta_len: int, *, force_emit: bool = False) -> None:
            nonlocal downloaded, last_emit_at, last_sample_at, last_sample_bytes, speed_bps
            downloaded += delta_len
            now = time.monotonic()
            dt = now - last_sample_at
            if dt >= 0.15:
                inst_speed = (downloaded - last_sample_bytes) / max(dt, 1e-6)
                speed_bps = inst_speed if speed_bps <= 0 else (0.65 * speed_bps + 0.35 * inst_speed)
                last_sample_at = now
                last_sample_bytes = downloaded
            if force_emit or (now - last_emit_at >= 0.12) or (total > 0 and downloaded >= total):
                last_emit_at = now
                pct = min(100.0, (downloaded / total) * 100.0) if total > 0 else 100.0
                remaining = max(0, total - downloaded)
                eta_s = (remaining / speed_bps) if speed_bps > 1.0 else None
                with self._lock:
                    self._state.phase = "downloading"
                    self._state.update_mode = "incremental"
                    self._state.downloaded_bytes = downloaded
                    self._state.total_bytes = total
                    self._state.percent = round(pct, 1)
                    self._state.speed_bps = round(speed_bps, 1)
                    self._state.eta_s = round(eta_s, 1) if eta_s is not None else None
                    self._state.indeterminate = False
                    self._emit_locked()

        direct_entries = [e for e in changed if e.zip_offset is None]
        range_entries = [e for e in changed if e.zip_offset is not None]

        try:
            # 2a. 直链逐文件下载
            for entry in direct_entries:
                if self._cancel_event.is_set():
                    raise UpdateCancelledError()
                assert entry.url is not None
                dst = _safe_dest(entry.path)
                hasher = hashlib.sha256()
                file_bytes = 0
                req = _make_request(entry.url)
                with _urlopen(req, timeout=DEFAULT_DOWNLOAD_TIMEOUT_S) as resp:
                    status = getattr(resp, "status", 200)
                    if status != 200:
                        raise UpdateError(
                            "download_failed",
                            f"下载增量文件失败（HTTP {status}）",
                            detail=f"HTTP {status}: {entry.path}",
                        )
                    with open(dst, "wb") as fh:
                        while True:
                            if self._cancel_event.is_set():
                                raise UpdateCancelledError()
                            chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                            if not chunk:
                                break
                            fh.write(chunk)
                            hasher.update(chunk)
                            file_bytes += len(chunk)
                            _record_bytes(len(chunk))
                if file_bytes != entry.size or hasher.hexdigest().lower() != entry.sha256.lower():
                    raise UpdateError(
                        "verify_failed",
                        "增量文件校验未通过，已取消应用更新",
                        detail=f"mismatch for {entry.path}: size={file_bytes}/{entry.size}",
                    )

            # 2b. ZIP 内字节区间 Range 合并下载（兼容 GitHub Releases 302 重定向与 CDN Range）
            by_url: dict[str, list[UpdateFileEntry]] = {}
            for entry in range_entries:
                assert entry.url is not None
                by_url.setdefault(entry.url, []).append(entry)

            for archive_url, group in by_url.items():
                group.sort(key=lambda e: int(e.zip_offset or 0))
                batches: list[list[UpdateFileEntry]] = []
                cur_batch: list[UpdateFileEntry] = []
                batch_start = 0
                batch_end = 0
                for entry in group:
                    assert entry.zip_offset is not None and entry.zip_compressed_size is not None
                    if entry.zip_compressed_size == 0:
                        # 空文件（0 字节）无需发起网络 Range 请求
                        dst = _safe_dest(entry.path)
                        dst.write_bytes(b"")
                        if entry.size != 0 or hashlib.sha256(b"").hexdigest().lower() != entry.sha256.lower():
                            raise UpdateError("verify_failed", "增量文件校验未通过", detail=f"empty entry mismatch: {entry.path}")
                        continue
                    e_start = entry.zip_offset
                    e_end = e_start + entry.zip_compressed_size
                    if not cur_batch:
                        cur_batch = [entry]
                        batch_start = e_start
                        batch_end = e_end
                    else:
                        gap = e_start - batch_end
                        merged_span = max(batch_end, e_end) - batch_start
                        if gap <= INCREMENTAL_RANGE_MERGE_GAP_BYTES and merged_span <= INCREMENTAL_RANGE_MAX_BATCH_BYTES:
                            cur_batch.append(entry)
                            batch_end = max(batch_end, e_end)
                        else:
                            batches.append(cur_batch)
                            cur_batch = [entry]
                            batch_start = e_start
                            batch_end = e_end
                if cur_batch:
                    batches.append(cur_batch)

                for batch in batches:
                    if self._cancel_event.is_set():
                        raise UpdateCancelledError()
                    b_start = int(batch[0].zip_offset or 0)
                    b_end = max(int(e.zip_offset or 0) + int(e.zip_compressed_size or 0) for e in batch)
                    expected_len = b_end - b_start
                    req = _make_request(
                        archive_url,
                        extra_headers={"Range": f"bytes={b_start}-{b_end - 1}"},
                    )
                    buf = bytearray()
                    with _urlopen(req, timeout=DEFAULT_DOWNLOAD_TIMEOUT_S) as resp:
                        status = getattr(resp, "status", 200)
                        if status != 206:
                            raise _RangeUnsupportedError(f"Expected HTTP 206 Partial Content, got HTTP {status}")
                        while True:
                            if self._cancel_event.is_set():
                                raise UpdateCancelledError()
                            chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                            if not chunk:
                                break
                            buf.extend(chunk)
                            _record_bytes(len(chunk))
                    if len(buf) < expected_len:
                        raise UpdateError(
                            "download_failed",
                            "增量数据包下载不完整，请检查网络后重试",
                            detail=f"range short read: {len(buf)} < {expected_len}",
                        )
                    for entry in batch:
                        assert entry.zip_offset is not None and entry.zip_compressed_size is not None
                        rel_off = entry.zip_offset - b_start
                        raw_comp = bytes(buf[rel_off : rel_off + entry.zip_compressed_size])
                        if entry.zip_compress_type == zipfile.ZIP_DEFLATED:
                            try:
                                raw_data = zlib.decompress(raw_comp, -15)
                            except zlib.error as exc:
                                raise UpdateError(
                                    "verify_failed",
                                    "增量文件解压校验失败",
                                    detail=f"deflate error for {entry.path}: {exc}",
                                ) from exc
                        else:
                            raw_data = raw_comp
                        if len(raw_data) != entry.size or hashlib.sha256(raw_data).hexdigest().lower() != entry.sha256.lower():
                            raise UpdateError(
                                "verify_failed",
                                "增量文件校验未通过，已取消应用更新",
                                detail=f"sha256/size mismatch for {entry.path}",
                            )
                        dst = _safe_dest(entry.path)
                        dst.write_bytes(raw_data)

            _record_bytes(0, force_emit=True)
            LOG.info(
                "增量下载完成：复用 %d 个未变更文件，下载 %d 个变更文件（%d B）",
                len(unchanged),
                len(changed),
                downloaded,
            )
            return assembled_dir
        except _RangeUnsupportedError as exc:
            LOG.warning("远端不支持 Range 增量拉取，平滑回退完整包下载：%s", exc)
            shutil.rmtree(assembled_dir, ignore_errors=True)
            return None
        except UpdateError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpdateError("download_failed", "下载增量更新中断，请检查网络后重试", detail=str(exc)) from exc

    def _run_download_and_stage(
        self,
        manifest: UpdateManifest,
        target_dir: Path,
        target_exe: Path,
        ui_texts: dict[str, str] | None,
        icon_path: Path | None,
    ) -> None:
        staging_root = target_dir / STAGING_DIR_NAME
        run_dir = staging_root / f"run_{uuid.uuid4().hex[:10]}"
        try:
            run_dir.mkdir(parents=True, exist_ok=True)
            with self._lock:
                self._staging_dir = run_dir

            # 0. 若为 zip 包且具备文件级增量清单与本地基准，优先执行增量下载
            incremental_dir: Path | None = self._try_incremental_stage(
                manifest,
                target_dir,
                target_exe,
                run_dir,
            )

            download_file: Path | None = None
            if incremental_dir is None:
                ext = ".zip" if manifest.package_type == "zip" else ".exe"
                download_file = run_dir / f"payload_{manifest.version}{ext}"

                # 1. Streaming download + incremental SHA-256
                hasher = hashlib.sha256()
                downloaded = 0
                total = manifest.size
                started_at = time.monotonic()
                last_emit_at = 0.0
                last_sample_at = started_at
                last_sample_bytes = 0
                speed_bps = 0.0

                with self._lock:
                    self._state.update_mode = "full"
                    self._state.downloaded_bytes = 0
                    self._state.total_bytes = total
                    self._state.percent = 0.0
                    self._emit_locked()

                req = _make_request(manifest.url)
                try:
                    with _urlopen(req, timeout=DEFAULT_DOWNLOAD_TIMEOUT_S) as resp:
                        status = getattr(resp, "status", 200)
                        if status != 200:
                            raise UpdateError("download_failed", f"下载更新失败（HTTP {status}）", detail=f"HTTP {status}")
                        raw_cl = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
                        if total <= 0 and raw_cl and str(raw_cl).isdigit():
                            total = int(raw_cl)
                        with open(download_file, "wb") as fh:
                            while True:
                                if self._cancel_event.is_set():
                                    raise UpdateCancelledError()
                                chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                                if not chunk:
                                    break
                                fh.write(chunk)
                                hasher.update(chunk)
                                downloaded += len(chunk)

                                now = time.monotonic()
                                dt = now - last_sample_at
                                if dt >= 0.15:
                                    inst_speed = (downloaded - last_sample_bytes) / max(dt, 1e-6)
                                    speed_bps = inst_speed if speed_bps <= 0 else (0.65 * speed_bps + 0.35 * inst_speed)
                                    last_sample_at = now
                                    last_sample_bytes = downloaded
                                if now - last_emit_at >= 0.12 or downloaded >= total:
                                    last_emit_at = now
                                    pct = min(100.0, (downloaded / total) * 100.0) if total > 0 else 0.0
                                    remaining = max(0, total - downloaded)
                                    eta_s = (remaining / speed_bps) if speed_bps > 1.0 else None
                                    with self._lock:
                                        self._state.phase = "downloading"
                                        self._state.update_mode = "full"
                                        self._state.downloaded_bytes = downloaded
                                        self._state.total_bytes = total
                                        self._state.percent = round(pct, 1)
                                        self._state.speed_bps = round(speed_bps, 1)
                                        self._state.eta_s = round(eta_s, 1) if eta_s is not None else None
                                        self._state.indeterminate = False
                                        self._emit_locked()
                except UpdateError:
                    raise
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    raise UpdateError("download_failed", "下载更新中断，请检查网络后重试", detail=str(exc)) from exc

                if self._cancel_event.is_set():
                    raise UpdateCancelledError()

                # 2. Verify size & SHA-256
                with self._lock:
                    self._state.phase = "verifying"
                    self._state.downloaded_bytes = downloaded
                    self._state.percent = 100.0
                    self._state.indeterminate = True
                    self._emit_locked()

                actual_size = download_file.stat().st_size
                actual_sha = hasher.hexdigest().lower()
                if actual_size != manifest.size:
                    raise UpdateError(
                        "verify_failed",
                        "更新文件不完整，已取消应用更新",
                        detail=f"size mismatch: actual={actual_size} != expected={manifest.size}",
                    )
                if actual_sha != manifest.sha256.lower():
                    raise UpdateError(
                        "verify_failed",
                        "更新文件校验未通过，已取消应用更新",
                        detail=f"sha256 mismatch: actual={actual_sha} != expected={manifest.sha256.lower()}",
                    )
            else:
                with self._lock:
                    self._state.phase = "verifying"
                    self._state.percent = 100.0
                    self._state.indeterminate = True
                    self._emit_locked()

            if self._cancel_event.is_set():
                raise UpdateCancelledError()

            # 3. Extract (if full zip) & run silent --self-test (for exe / zip) with determinate progress
            def _emit_staging_progress(
                pct: float,
                step: str,
                done: int | None = None,
                total: int | None = None,
            ) -> None:
                with self._lock:
                    self._state.phase = "staging"
                    self._state.percent = round(max(0.0, min(100.0, float(pct))), 1)
                    self._state.indeterminate = False
                    self._state.stage_step = step
                    self._state.stage_done = done
                    self._state.stage_total = total
                    self._emit_locked()

            _emit_staging_progress(
                2.0,
                "extracting" if (manifest.package_type == "zip" and incremental_dir is None) else "unpacking",
            )

            def _run_selftest_with_progress(exe: Path, *, offset: float = 0.0, span: float = 100.0) -> None:
                if self._self_test_runner is run_staged_self_test:
                    self._self_test_runner(
                        exe,
                        staging_dir=run_dir,
                        cancel_event=self._cancel_event,
                        on_progress=lambda p, step, d, t: _emit_staging_progress(
                            offset + (p / 100.0) * span, step, d, t
                        ),
                    )
                else:
                    self._self_test_runner(exe, staging_dir=run_dir)
                    _emit_staging_progress(offset + span, "done")

            staged_payload_path: Path
            installer_args: list[str] = []
            if manifest.package_type == "exe":
                assert download_file is not None
                staged_payload_path = download_file
                _run_selftest_with_progress(staged_payload_path, offset=0.0, span=100.0)
            elif manifest.package_type == "zip":
                if incremental_dir is not None:
                    staged_exe = locate_staged_executable(incremental_dir, expected_name=target_exe.name or "FrameScale.exe")
                    _run_selftest_with_progress(staged_exe, offset=0.0, span=100.0)
                    staged_payload_path = incremental_dir
                else:
                    assert download_file is not None
                    extracted_root = extract_zip_safe(
                        download_file,
                        run_dir / "extracted",
                        cancel_event=self._cancel_event,
                        on_progress=lambda p, step, d, t: _emit_staging_progress((p / 100.0) * 30.0, step, d, t),
                    )
                    staged_exe = locate_staged_executable(extracted_root, expected_name=target_exe.name or "FrameScale.exe")
                    _run_selftest_with_progress(staged_exe, offset=30.0, span=70.0)
                    staged_payload_path = extracted_root
            else:
                assert download_file is not None
                staged_payload_path = download_file
                installer_args = build_installer_command(
                    staged_payload_path,
                    manifest.silent_args,
                    install_dir=target_dir,
                )[1:]
                _emit_staging_progress(100.0, "done")

            if self._cancel_event.is_set():
                raise UpdateCancelledError()

            # 生成清晰的 RGBA PNG 图标供 WinForms 过渡窗口绘制（避免 .NET Icon.ToBitmap 解析 PNG-ICO 花屏）
            staged_icon = prepare_transition_icon_png(icon_path, run_dir)

            backup_path = (
                target_exe.with_name(f"{target_exe.name}.bak")
                if manifest.package_type == "exe"
                else target_dir / f".framescale_update_bak_{uuid.uuid4().hex[:8]}"
            )
            job = {
                "old_pid": os.getpid(),
                "package_type": manifest.package_type,
                "target_version": manifest.version,
                "target_dir": str(target_dir),
                "target_exe": str(target_exe),
                "staged_path": str(staged_payload_path),
                "staging_root": str(staging_root),
                "backup_path": str(backup_path),
                "preserve_names": sorted(PRESERVED_USER_ENTRIES),
                "uninstall_reg_subkey": version.APP_UNINSTALL_REG_SUBKEY,
                "installer_args": installer_args,
                "clear_env": [version.UPDATE_CURRENT_VERSION_ENV],
                "icon_path": staged_icon,
                "ui_texts": dict(ui_texts or {}),
                "theme_colors": dict(TRANSITION_UI_THEME),
            }

            with self._lock:
                self._prepared_job = job
                self._state.phase = "ready_to_restart"
                self._state.indeterminate = True
                self._state.ready_to_apply = True
                self._emit_locked()

        except UpdateCancelledError:
            with self._lock:
                self._cleanup_staging_locked()
                self._state.phase = "cancelled"
                self._state.indeterminate = False
                self._state.ready_to_apply = False
                self._emit_locked()
        except UpdateError as exc:
            LOG.warning("更新失败 [%s]: %s (%s)", exc.code, exc, exc.detail)
            with self._lock:
                self._cleanup_staging_locked()
                self._state.phase = "error"
                self._state.indeterminate = False
                self._state.ready_to_apply = False
                self._state.error_code = exc.code
                self._state.error_detail = exc.detail
                self._emit_locked()
        except Exception as exc:
            LOG.exception("更新过程发生未预期异常：%s", exc)
            with self._lock:
                self._cleanup_staging_locked()
                self._state.phase = "error"
                self._state.indeterminate = False
                self._state.ready_to_apply = False
                self._state.error_code = "unknown_error"
                self._state.error_detail = str(exc)
                self._emit_locked()

    def launch_prepared_apply(self) -> dict[str, Any]:
        """在确认无活动任务后，写入接力任务与清理标记并拉起过渡替换脚本。"""
        with self._lock:
            if self._has_active_tasks_fn is not None and self._has_active_tasks_fn():
                raise UpdateError(
                    "active_tasks",
                    "当前有正在进行的帧检查或超分任务，请等待完成或先暂停保存进度后再重启更新",
                )
            if self._prepared_job is None or self._staging_dir is None:
                raise UpdateError("not_ready", "更新文件尚未准备完成")
            job = dict(self._prepared_job)
            job["old_pid"] = os.getpid()
            target_dir = Path(job["target_dir"])
            backup_path = Path(job["backup_path"])
            staging_root = Path(job["staging_root"])

            # 将接力脚本与任务 JSON 放在系统临时目录，避免占用目标安装目录或暂存目录句柄
            helper_dir = Path(tempfile.mkdtemp(prefix="framescale_update_helper_"))
            script_path, job_path = write_handoff_files(job, helper_dir=helper_dir)
            write_cleanup_marker(target_dir, [backup_path, staging_root, helper_dir])

            self._state.phase = "applying"
            self._state.indeterminate = True
            self._emit_locked()

        self._handoff_launcher(script_path, job_path)
        return {
            "ok": True,
            "launching": True,
            "script_path": str(script_path),
            "job_path": str(job_path),
            "target_version": job.get("target_version"),
        }
