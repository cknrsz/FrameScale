"""FrameScale 一键发版产物构建脚本。

串联执行：
  1. 构建 PyInstaller --onedir 桌面端产物并运行 --self-test 自检；
  2. 调用 Inno Setup (ISCC.exe) 编译单文件用户级安装程序（FrameScale-<ver>-Setup.exe）；
  3. 打包 --onedir 目录为完整更新包（FrameScale-<ver>-win64.zip）并生成精确的文件级
     SHA-256 与 ZIP 字节偏移清单（FrameScale-<ver>-files.json），供增量更新与回退复用；
  4. 自动计算所有产物 SHA-256 与字节大小，生成可直接上传至 GitHub Release 的 latest.json。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from framescale import config
from framescale import updater
from framescale import version

DIST_APP_DIR = REPO_ROOT / "dist" / "FrameScale"
DEFAULT_RELEASE_DIR = REPO_ROOT / "dist" / "release"
ISS_SCRIPT_PATH = REPO_ROOT / "installer" / "framescale.iss"
BUILD_DESKTOP_SCRIPT = REPO_ROOT / "scripts" / "build_desktop.py"
DEFAULT_RELEASE_BASE_URL = (
    "https://github.com/cknrsz/FrameScale/releases/download/v{version}/"
)
DEFAULT_RELEASE_NOTES = (
    "• 正式发布 FrameScale v{version}（用户级免提权单文件安装程序）\n"
    "• 切换为目录版形态并支持文件级增量更新与平滑完整包回退\n"
    "• 保留用户配置、任务数据、输出视频与卸载程序入口"
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().lower()


def find_iscc_executable(explicit: Path | None = None) -> Path | None:
    """按优先级定位 Inno Setup 编译器 ISCC.exe。"""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit.expanduser())
    env_path = os.environ.get("FRAMESCALE_ISCC_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    which_iscc = shutil.which("ISCC.exe") or shutil.which("iscc")
    if which_iscc:
        candidates.append(Path(which_iscc))
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Inno Setup 6" / "ISCC.exe")
    candidates.extend(
        [
            Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
            Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
        ]
    )
    for cand in candidates:
        try:
            if cand.is_file():
                return cand.resolve()
        except OSError:
            continue
    return None


# 裁剪 Video2X Qt6 GUI 与卸载程序相关文件（FrameScale 仅调用 video2x.exe CLI）
_VIDEO2X_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        "generic",
        "iconengines",
        "imageformats",
        "networkinformation",
        "platforms",
        "styles",
        "tls",
        "translations",
    }
)
_VIDEO2X_EXCLUDED_FILES: frozenset[str] = frozenset(
    {
        "video2x-qt6.exe",
        "opengl32sw.dll",
        "dxcompiler.dll",
        "d3dcompiler_47.dll",
    }
)
_FFMPEG_SHARED_DLL_PREFIXES: tuple[str, ...] = (
    "avcodec",
    "avdevice",
    "avfilter",
    "avformat",
    "avutil",
    "postproc",
    "swresample",
    "swscale",
)
# MSVC v14x 运行库 DLL 前缀（用于 app-local 分发，免除干净 Windows 系统缺少 VC++ 运行库弹窗）
_VC_RUNTIME_DLL_PREFIXES: tuple[str, ...] = (
    "msvcp140",
    "vcruntime140",
    "vcomp140",
    "concrt140",
)
_PE_MACHINE_AMD64 = 0x8664


def _parse_pe_imports(path: Path) -> tuple[int | None, list[str]]:
    """读取 PE 文件的架构标识及导入/延迟导入 DLL 列表（非 PE 文件安全返回 (None, [])）。"""
    try:
        data = path.read_bytes()
    except OSError:
        return None, []
    if len(data) < 0x40 or data[:2] != b"MZ":
        return None, []
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return None, []
    coff = pe_off + 4
    machine, nsec = struct.unpack_from("<HH", data, coff)
    opt_size = struct.unpack_from("<H", data, coff + 16)[0]
    opt = coff + 20
    if opt + opt_size > len(data) or opt_size < 2:
        return machine, []
    magic = struct.unpack_from("<H", data, opt)[0]
    if magic == 0x20B:
        dd_off = opt + 112
    elif magic == 0x10B:
        dd_off = opt + 96
    else:
        return machine, []
    if dd_off + 14 * 8 > opt + opt_size:
        return machine, []

    imp_rva, _imp_size = struct.unpack_from("<II", data, dd_off + 8)
    dimp_rva, _dimp_size = struct.unpack_from("<II", data, dd_off + 13 * 8)

    sec_off = opt + opt_size
    if sec_off + nsec * 40 > len(data):
        return machine, []
    secs: list[tuple[int, int, int]] = []
    for i in range(nsec):
        s = sec_off + i * 40
        vsize, vaddr, rsize, raddr = struct.unpack_from("<IIII", data, s + 8)
        secs.append((vaddr, max(vsize, rsize), raddr))

    def _rva_to_off(rva: int) -> int | None:
        for va, sz, ra in secs:
            if va <= rva < va + sz:
                off = ra + (rva - va)
                if 0 <= off < len(data):
                    return off
        return None

    def _read_cstr(off: int) -> str | None:
        end = data.find(b"\x00", off)
        if end < 0:
            return None
        return data[off:end].decode("ascii", errors="replace").lower()

    imports: list[str] = []
    if imp_rva:
        cur = _rva_to_off(imp_rva)
        while cur is not None and cur + 20 <= len(data):
            ilt, ts, fc, name_rva, iat = struct.unpack_from("<IIIII", data, cur)
            if not (ilt or ts or fc or name_rva or iat):
                break
            noff = _rva_to_off(name_rva)
            if noff is not None:
                name = _read_cstr(noff)
                if name:
                    imports.append(name)
            cur += 20
    if dimp_rva:
        cur = _rva_to_off(dimp_rva)
        while cur is not None and cur + 32 <= len(data):
            attrs, name_rva, _hmod, iat, _int, _biat, _uiat, _ts = struct.unpack_from("<IIIIIIII", data, cur)
            if not (attrs or name_rva or iat):
                break
            noff = _rva_to_off(name_rva)
            if noff is not None:
                name = _read_cstr(noff)
                if name:
                    imports.append(name)
            cur += 32
    return machine, imports


def _is_vc_runtime_dll_name(name: str) -> bool:
    low = name.lower()
    return low.endswith(".dll") and low.startswith(_VC_RUNTIME_DLL_PREFIXES)


def _collect_required_vc_runtime_dlls(target_dir: Path) -> list[str]:
    """扫描目录内 .exe/.dll 的导入表，收集缺失的 MSVC v14x 运行库 DLL 名称。"""
    existing = {p.name.lower() for p in target_dir.iterdir() if p.is_file()}
    needed: set[str] = set()
    queue: list[Path] = [
        p for p in sorted(target_dir.iterdir())
        if p.is_file() and p.suffix.lower() in {".exe", ".dll"}
    ]
    scanned: set[Path] = set()
    while queue:
        item = queue.pop(0)
        if item in scanned:
            continue
        scanned.add(item)
        _machine, imports = _parse_pe_imports(item)
        for imp in imports:
            if _is_vc_runtime_dll_name(imp) and imp not in existing:
                needed.add(imp)
    return sorted(needed)


def _find_system_vc_runtime_dll(dll_name: str, *, search_dirs: list[Path] | None = None) -> Path | None:
    """定位 64 位 MSVC 运行库 DLL；优先使用系统 System32（通常为最新兼容版）。"""
    candidates: list[Path] = []
    if search_dirs is not None:
        candidates.extend(search_dirs)
    else:
        sys_root = os.environ.get("SystemRoot", "").strip() or r"C:\Windows"
        candidates.append(Path(sys_root) / "System32")

    low_name = dll_name.lower()
    for directory in candidates:
        if not directory.is_dir():
            continue
        direct = directory / low_name
        matched = direct if direct.is_file() else None
        if matched is None:
            for entry in directory.iterdir():
                if entry.is_file() and entry.name.lower() == low_name:
                    matched = entry
                    break
        if matched is None:
            continue
        machine, _ = _parse_pe_imports(matched)
        if machine is not None and machine != _PE_MACHINE_AMD64:
            continue
        return matched
    return None


def _bundle_vc_runtime_dlls(
    target_dir: Path,
    *,
    search_dirs: list[Path] | None = None,
) -> tuple[list[str], int]:
    """按 PE 导入表补齐缺失的 VC++ 运行库 DLL（含其自身间的相互依赖），实现 app-local 分发。"""
    copied: list[str] = []
    copied_bytes = 0
    existing = {p.name.lower() for p in target_dir.iterdir() if p.is_file()}
    while True:
        missing = _collect_required_vc_runtime_dlls(target_dir)
        new_missing = [name for name in missing if name not in existing]
        if not new_missing:
            break
        for dll_name in new_missing:
            src = _find_system_vc_runtime_dll(dll_name, search_dirs=search_dirs)
            if src is None:
                raise FileNotFoundError(
                    f"构建机缺少 {target_dir.name} 所需的 64 位 VC++ 运行库 DLL：{dll_name}。"
                    "请先安装最新版 Microsoft Visual C++ 2015–2022 Redistributable (x64) 后重试。"
                )
            dst = target_dir / dll_name
            shutil.copy2(src, dst)
            existing.add(dll_name)
            copied.append(dll_name)
            copied_bytes += dst.stat().st_size
    return sorted(copied), copied_bytes


def _is_excluded_video2x_file(name: str) -> bool:
    low = name.lower()
    if low in _VIDEO2X_EXCLUDED_FILES:
        return True
    if low.startswith("qt6") and low.endswith(".dll"):
        return True
    if low.startswith("unins") and low.endswith((".exe", ".dat", ".msg")):
        return True
    return False


def resolve_ffmpeg_source_dir(explicit: Path | None = None) -> Path:
    """定位包含 ffmpeg.exe 与 ffprobe.exe 的源目录。"""
    candidates: list[Path] = []
    if explicit is not None:
        exp = explicit.expanduser()
        candidates.extend([exp, exp / "bin"])
    else:
        discovered = config.discover_ffmpeg()
        if discovered and Path(discovered).is_file():
            candidates.append(Path(discovered).resolve().parent)
        which_ffmpeg = shutil.which("ffmpeg")
        if which_ffmpeg:
            candidates.append(Path(which_ffmpeg).resolve().parent)
    for cand in candidates:
        if (cand / "ffmpeg.exe").is_file() and (cand / "ffprobe.exe").is_file():
            return cand.resolve()
    raise FileNotFoundError(
        "未找到可用的 ffmpeg.exe / ffprobe.exe。请安装 FFmpeg 到 PATH 或通过 --ffmpeg-dir 指定目录。"
    )


def resolve_video2x_source_dir(explicit: Path | None = None) -> Path:
    """定位包含 video2x.exe 与 models/ 的源目录。"""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit.expanduser())
    else:
        discovered = config.discover_video2x()
        if discovered is not None and discovered.is_file():
            candidates.append(discovered.resolve().parent)
    for cand in candidates:
        if (cand / "video2x.exe").is_file() and (cand / "models").is_dir():
            return cand.resolve()
    raise FileNotFoundError(
        "未找到可用的 video2x.exe 与 models/ 目录。请安装 Video2X 或通过 --video2x-dir 指定目录。"
    )


def _stage_bundled_tools(
    staging_dir: Path,
    *,
    ffmpeg_dir: Path | None = None,
    video2x_dir: Path | None = None,
    vc_runtime_dirs: list[Path] | None = None,
    smoke_test: bool = True,
) -> dict[str, Any]:
    """采集并裁剪 FFmpeg 与 Video2X CLI 到临时目录，供 Inno Setup 打包进 {app}\\tools\\。"""
    src_ffmpeg = resolve_ffmpeg_source_dir(ffmpeg_dir)
    src_video2x = resolve_video2x_source_dir(video2x_dir)

    dst_ffmpeg = staging_dir / "ffmpeg"
    dst_video2x = staging_dir / "video2x"
    dst_ffmpeg.mkdir(parents=True, exist_ok=True)
    dst_video2x.mkdir(parents=True, exist_ok=True)

    # 1. 复制 ffmpeg.exe、ffprobe.exe 及（如为动态库版）关联 FFmpeg DLL
    ffmpeg_files = 0
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        shutil.copy2(src_ffmpeg / name, dst_ffmpeg / name)
        ffmpeg_files += 1
    for entry in src_ffmpeg.iterdir():
        if entry.is_file() and entry.suffix.lower() == ".dll":
            if entry.name.lower().startswith(_FFMPEG_SHARED_DLL_PREFIXES):
                shutil.copy2(entry, dst_ffmpeg / entry.name)
                ffmpeg_files += 1

    # 2. 复制 Video2X CLI 运行时与 models/，剔除 Qt6 GUI 与卸载程序
    video2x_files = 0
    for entry in src_video2x.iterdir():
        low_name = entry.name.lower()
        if entry.is_dir():
            if low_name in _VIDEO2X_EXCLUDED_DIRS:
                continue
            shutil.copytree(entry, dst_video2x / entry.name, dirs_exist_ok=True)
            video2x_files += sum(1 for p in (dst_video2x / entry.name).rglob("*") if p.is_file())
        elif entry.is_file():
            if _is_excluded_video2x_file(entry.name):
                continue
            shutil.copy2(entry, dst_video2x / entry.name)
            video2x_files += 1

    # 3. 按 PE 导入表补齐 VC++ 运行库 DLL（app-local 分发，兼容干净 Windows 系统且免管理员提权）
    ffmpeg_vc_dlls, ffmpeg_vc_bytes = _bundle_vc_runtime_dlls(dst_ffmpeg, search_dirs=vc_runtime_dirs)
    video2x_vc_dlls, video2x_vc_bytes = _bundle_vc_runtime_dlls(dst_video2x, search_dirs=vc_runtime_dirs)
    ffmpeg_files += len(ffmpeg_vc_dlls)
    video2x_files += len(video2x_vc_dlls)

    if smoke_test:
        for label, cmd in (
            ("ffmpeg", [str(dst_ffmpeg / "ffmpeg.exe"), "-version"]),
            ("ffprobe", [str(dst_ffmpeg / "ffprobe.exe"), "-version"]),
            ("video2x", [str(dst_video2x / "video2x.exe"), "--version"]),
        ):
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            if proc.returncode != 0:
                err_out = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
                raise RuntimeError(
                    f"内置工具冒烟校验失败 ({label}, exit={proc.returncode})：{err_out[:300]}"
                )

    total_bytes = sum(p.stat().st_size for p in staging_dir.rglob("*") if p.is_file())
    return {
        "ffmpeg_src": str(src_ffmpeg),
        "video2x_src": str(src_video2x),
        "ffmpeg_files": ffmpeg_files,
        "video2x_files": video2x_files,
        "vc_runtime_dlls": sorted(set(ffmpeg_vc_dlls + video2x_vc_dlls)),
        "vc_runtime_bytes": ffmpeg_vc_bytes + video2x_vc_bytes,
        "total_bytes": total_bytes,
    }


def _ensure_isl_utf8_bom() -> None:
    """确保内置 Inno Setup 语言文件以 UTF-8 BOM 编码保存，供 Inno Setup 6 正确识别中文。"""
    lang_dir = REPO_ROOT / "installer" / "languages"
    if not lang_dir.is_dir():
        return
    for isl_path in lang_dir.glob("*.isl"):
        raw = isl_path.read_bytes()
        if not raw.startswith(b"\xef\xbb\xbf"):
            text = raw.decode("utf-8")
            isl_path.write_text(text, encoding="utf-8-sig")


def build_release_artifacts(
    *,
    release_dir: Path = DEFAULT_RELEASE_DIR,
    dist_app_dir: Path = DIST_APP_DIR,
    app_version: str | None = None,
    base_url: str | None = None,
    notes: str | None = None,
    iscc_path: Path | None = None,
    skip_desktop_build: bool = False,
    skip_installer: bool = False,
    no_clean: bool = False,
    bundle_tools: bool = True,
    ffmpeg_dir: Path | None = None,
    video2x_dir: Path | None = None,
) -> dict[str, Any]:
    ver = version.normalize_version(app_version) if app_version else version.APP_VERSION
    assert ver is not None
    release_dir = Path(release_dir).resolve()
    release_dir.mkdir(parents=True, exist_ok=True)
    dist_app_dir = Path(dist_app_dir).resolve()

    started = time.monotonic()

    # 1. 构建 --onedir 桌面端并运行 --self-test
    if not skip_desktop_build:
        cmd = [sys.executable, str(BUILD_DESKTOP_SCRIPT)]
        if no_clean:
            cmd.append("--no-clean")
        print(f"[build_release] 步骤 1/4：构建桌面端 --onedir 并自检 (v{ver})...")
        proc = subprocess.run(cmd, cwd=REPO_ROOT, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"桌面端构建失败（exit={proc.returncode}）")

    if not (dist_app_dir / "FrameScale.exe").is_file():
        raise FileNotFoundError(f"未找到 --onedir 主程序：{dist_app_dir / 'FrameScale.exe'}")

    # 2. 编译 Inno Setup 单文件用户级安装程序
    setup_name = f"FrameScale-{ver}-Setup.exe"
    setup_path = release_dir / setup_name
    bundled_tools_summary: dict[str, Any] | None = None
    if not skip_installer:
        iscc = find_iscc_executable(iscc_path)
        if iscc is None:
            raise FileNotFoundError(
                "未找到 Inno Setup 编译器 (ISCC.exe)。"
                "请安装 Inno Setup 6 或通过 --iscc / FRAMESCALE_ISCC_PATH 指定路径。"
            )
        if not ISS_SCRIPT_PATH.is_file():
            raise FileNotFoundError(f"未找到 Inno Setup 脚本：{ISS_SCRIPT_PATH}")
        _ensure_isl_utf8_bom()
        print(f"[build_release] 步骤 2/4：编译单文件用户级安装程序 ({setup_name})...")
        import contextlib as _contextlib
        import tempfile as _tempfile

        build_tmp_root = REPO_ROOT / "build"
        build_tmp_root.mkdir(parents=True, exist_ok=True)
        with _contextlib.ExitStack() as stack:
            tools_staging_dir: Path | None = None
            if bundle_tools:
                tools_staging_dir = Path(
                    stack.enter_context(
                        _tempfile.TemporaryDirectory(prefix="framescale_tools_", dir=build_tmp_root)
                    )
                )
                print("[build_release] 正在采集并校验内置 FFmpeg 与 Video2X CLI...")
                bundled_tools_summary = _stage_bundled_tools(
                    tools_staging_dir,
                    ffmpeg_dir=ffmpeg_dir,
                    video2x_dir=video2x_dir,
                    smoke_test=True,
                )
                print(
                    f"[build_release] 已采集内置工具："
                    f"FFmpeg ({bundled_tools_summary['ffmpeg_files']} 文件) + "
                    f"Video2X ({bundled_tools_summary['video2x_files']} 文件)，"
                    f"未压缩总计 {bundled_tools_summary['total_bytes'] / (1024 * 1024):.1f} MB"
                )
                vc_dlls = bundled_tools_summary.get("vc_runtime_dlls") or []
                if vc_dlls:
                    vc_mb = bundled_tools_summary.get("vc_runtime_bytes", 0) / (1024 * 1024)
                    print(
                        f"[build_release] 已补齐 VC++ 运行库（app-local）："
                        f"{', '.join(vc_dlls)}（{vc_mb:.2f} MB）"
                    )

            last_rc = 1
            for attempt in range(1, 4):
                with _tempfile.TemporaryDirectory(prefix="framescale_iscc_", dir=build_tmp_root) as iscc_out_tmp:
                    tmp_out_dir = Path(iscc_out_tmp)
                    iscc_cmd = [
                        str(iscc),
                        f"/DMyAppVersion={ver}",
                        f"/DDistDir={dist_app_dir}",
                        f"/DOutputDir={tmp_out_dir}",
                    ]
                    if tools_staging_dir is not None:
                        iscc_cmd.append(f"/DBundledToolsDir={tools_staging_dir}")
                    iscc_cmd.append(str(ISS_SCRIPT_PATH))
                    proc = subprocess.run(iscc_cmd, cwd=REPO_ROOT, check=False)
                    last_rc = proc.returncode
                    built_tmp = tmp_out_dir / setup_name
                    if proc.returncode == 0 and built_tmp.is_file():
                        os.replace(built_tmp, setup_path)
                        break
                if attempt < 3:
                    print(f"[build_release] Inno Setup 第 {attempt} 次编译未成功（可能受杀毒扫描瞬时占用），2 秒后重试...")
                    time.sleep(2.0)
            if not setup_path.is_file() or last_rc != 0:
                raise RuntimeError(f"Inno Setup 编译失败（exit={last_rc}）")

    # 3. 打包完整目录 ZIP 与文件级增量哈希/偏移清单
    zip_name = f"FrameScale-{ver}-win64.zip"
    zip_path = release_dir / zip_name
    files_manifest_name = f"FrameScale-{ver}-files.json"
    files_manifest_path = release_dir / files_manifest_name

    resolved_base_url = (
        base_url.strip()
        if base_url is not None
        else DEFAULT_RELEASE_BASE_URL.format(version=ver)
    )
    if resolved_base_url and not resolved_base_url.endswith("/"):
        resolved_base_url += "/"

    zip_url = f"{resolved_base_url}{zip_name}" if resolved_base_url else zip_name
    files_url = f"{resolved_base_url}{files_manifest_name}" if resolved_base_url else files_manifest_name
    setup_url = f"{resolved_base_url}{setup_name}" if resolved_base_url else setup_name

    print(f"[build_release] 步骤 3/4：生成目录更新包 ({zip_name}) 与增量文件清单 ({files_manifest_name})...")
    zip_info, entries = updater.build_directory_update_archive(
        dist_app_dir,
        zip_path,
        archive_url=zip_url,
        top_prefix="FrameScale",
    )
    files_payload = {
        "version": ver,
        "archive": zip_name,
        "archive_url": zip_url,
        "archive_sha256": zip_info["sha256"],
        "archive_size": zip_info["size"],
        "file_count": len(entries),
        "files": entries,
    }
    files_manifest_path.write_text(
        json.dumps(files_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    files_manifest_sha256 = sha256_file(files_manifest_path)
    files_manifest_size = files_manifest_path.stat().st_size

    # 4. 生成 latest.json 发版清单（与 updater.parse_manifest 契约严格一致）
    print("[build_release] 步骤 4/4：生成 latest.json 发版清单...")
    release_notes = notes if notes is not None else DEFAULT_RELEASE_NOTES.format(version=ver)
    manifest: dict[str, Any] = {
        "version": ver,
        "package_type": "zip",
        "url": zip_url,
        "sha256": zip_info["sha256"],
        "size": zip_info["size"],
        "notes": release_notes,
        "silent_args": [],
        "files_manifest_url": files_url,
        "files_manifest_sha256": files_manifest_sha256,
        "files_manifest_size": files_manifest_size,
    }
    if setup_path.is_file():
        manifest["installer_url"] = setup_url
        manifest["installer_sha256"] = sha256_file(setup_path)
        manifest["installer_size"] = setup_path.stat().st_size

    # 立即通过 updater.parse_manifest 自校验清单合法性
    updater.parse_manifest(manifest)

    latest_path = release_dir / "latest.json"
    latest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    elapsed = time.monotonic() - started
    summary = {
        "ok": True,
        "version": ver,
        "release_dir": str(release_dir),
        "elapsed_s": round(elapsed, 1),
        "bundled_tools": bundled_tools_summary,
        "artifacts": {
            "setup_exe": {
                "path": str(setup_path),
                "size": setup_path.stat().st_size,
                "sha256": manifest.get("installer_sha256"),
            }
            if setup_path.is_file()
            else None,
            "update_zip": {
                "path": str(zip_path),
                "size": zip_info["size"],
                "sha256": zip_info["sha256"],
                "file_count": zip_info["file_count"],
            },
            "files_manifest": {
                "path": str(files_manifest_path),
                "size": files_manifest_size,
                "sha256": files_manifest_sha256,
            },
            "latest_json": {
                "path": str(latest_path),
                "size": latest_path.stat().st_size,
                "sha256": sha256_file(latest_path),
            },
        },
    }
    return summary


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建 FrameScale 正式发版安装程序与增量更新清单")
    parser.add_argument("--release-dir", type=Path, default=DEFAULT_RELEASE_DIR, help="发版产物输出目录")
    parser.add_argument("--dist-app-dir", type=Path, default=DIST_APP_DIR, help="PyInstaller --onedir 目录路径")
    parser.add_argument("--version", dest="app_version", default=None, help="覆写版本号（默认读取 version.APP_VERSION）")
    parser.add_argument("--base-url", default=None, help="下载基础 URL 前缀（默认指向 GitHub Release v<ver>）")
    parser.add_argument("--notes", default=None, help="自定义更新说明")
    parser.add_argument("--iscc", type=Path, default=None, help="显式指定 ISCC.exe 路径")
    parser.add_argument("--skip-desktop-build", action="store_true", help="跳过重新运行 build_desktop.py，复用现有 dist/FrameScale")
    parser.add_argument("--skip-installer", action="store_true", help="跳过编译 Setup.exe（仅生成 zip 与清单）")
    parser.add_argument("--no-clean", action="store_true", help="传递给 build_desktop.py 跳过 PyInstaller --clean")
    parser.add_argument(
        "--bundle-tools",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="是否在 Setup.exe 中一并打包 FFmpeg 与 Video2X CLI（默认开启）",
    )
    parser.add_argument("--ffmpeg-dir", type=Path, default=None, help="显式指定包含 ffmpeg.exe/ffprobe.exe 的目录")
    parser.add_argument("--video2x-dir", type=Path, default=None, help="显式指定包含 video2x.exe/models/ 的目录")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        summary = build_release_artifacts(
            release_dir=args.release_dir,
            dist_app_dir=args.dist_app_dir,
            app_version=args.app_version,
            base_url=args.base_url,
            notes=args.notes,
            iscc_path=args.iscc,
            skip_desktop_build=args.skip_desktop_build,
            skip_installer=args.skip_installer,
            no_clean=args.no_clean,
            bundle_tools=args.bundle_tools,
            ffmpeg_dir=args.ffmpeg_dir,
            video2x_dir=args.video2x_dir,
        )
    except Exception as exc:
        print(f"[build_release] 构建失败：{exc}", file=sys.stderr)
        return 1

    print("\n[build_release] 发版产物构建完成：")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
