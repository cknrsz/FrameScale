"""内置 FFmpeg / Video2X 工具发现、更新保留与发版裁剪打包单元测试。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from framescale import config
from framescale import updater

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
import build_release  # noqa: E402


def _exe(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def test_discover_ffmpeg_and_ffprobe_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FFMPEG_BIN", raising=False)
    monkeypatch.delenv("FFPROBE_BIN", raising=False)

    # 无内置工具时回退到默认命令名
    assert config.discover_ffmpeg(repo_root=tmp_path) == "ffmpeg"
    assert config.discover_ffprobe(repo_root=tmp_path) == "ffprobe"

    # 存在内置 tools/ffmpeg 时自动优先使用
    bundled_dir = tmp_path / "tools" / "ffmpeg"
    bundled_dir.mkdir(parents=True)
    bundled_ffmpeg = bundled_dir / _exe("ffmpeg")
    bundled_ffprobe = bundled_dir / _exe("ffprobe")
    bundled_ffmpeg.write_bytes(b"fake-ffmpeg")
    bundled_ffprobe.write_bytes(b"fake-ffprobe")

    assert config.discover_ffmpeg(repo_root=tmp_path) == str(bundled_ffmpeg)
    assert config.discover_ffmpeg("ffmpeg", repo_root=tmp_path) == str(bundled_ffmpeg)
    assert config.discover_ffprobe(repo_root=tmp_path) == str(bundled_ffprobe)

    # 显式自定义路径优先于内置工具
    assert config.discover_ffmpeg("/custom/ffmpeg", repo_root=tmp_path) == "/custom/ffmpeg"
    assert config.discover_ffprobe("/custom/ffprobe", repo_root=tmp_path) == "/custom/ffprobe"

    # 环境变量优先级最高
    monkeypatch.setenv("FFMPEG_BIN", "/env/ffmpeg")
    monkeypatch.setenv("FFPROBE_BIN", "/env/ffprobe")
    assert config.discover_ffmpeg("/custom/ffmpeg", repo_root=tmp_path) == "/env/ffmpeg"
    assert config.discover_ffprobe("/custom/ffprobe", repo_root=tmp_path) == "/env/ffprobe"


def test_discover_video2x_prefers_bundled_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIDEO2X_BIN", raising=False)

    bundled_v2x = tmp_path / "tools" / "video2x" / _exe("video2x")
    bundled_v2x.parent.mkdir(parents=True)
    bundled_v2x.write_bytes(b"fake-v2x")

    system_v2x = tmp_path / "system" / _exe("video2x")
    system_v2x.parent.mkdir(parents=True)
    system_v2x.write_bytes(b"system-v2x")
    monkeypatch.setattr(config.shutil, "which", lambda _cmd: str(system_v2x))

    # 默认优先内置 tools/video2x
    assert config.discover_video2x(repo_root=tmp_path) == bundled_v2x

    # 环境变量与显式参数仍可覆盖
    monkeypatch.setenv("VIDEO2X_BIN", str(system_v2x))
    assert config.discover_video2x(repo_root=tmp_path) == system_v2x
    assert config.discover_video2x(explicit=bundled_v2x, repo_root=tmp_path) == bundled_v2x


def test_updater_preserves_tools_directory() -> None:
    assert "tools" in updater.PRESERVED_USER_ENTRIES


def test_stage_bundled_tools_trims_qt6_and_ffplay(tmp_path: Path) -> None:
    src_ffmpeg = tmp_path / "src_ffmpeg"
    src_ffmpeg.mkdir()
    (src_ffmpeg / "ffmpeg.exe").write_bytes(b"ffmpeg")
    (src_ffmpeg / "ffprobe.exe").write_bytes(b"ffprobe")
    (src_ffmpeg / "ffplay.exe").write_bytes(b"ffplay")
    (src_ffmpeg / "VSFilterMod64.dll").write_bytes(b"unrelated")
    (src_ffmpeg / "avcodec-61.dll").write_bytes(b"shared-dll")

    src_v2x = tmp_path / "src_v2x"
    (src_v2x / "models" / "realcugan" / "models-se").mkdir(parents=True)
    (src_v2x / "models" / "realcugan" / "models-se" / "up2x-conservative.bin").write_bytes(b"weights")
    (src_v2x / "platforms").mkdir()
    (src_v2x / "platforms" / "qwindows.dll").write_bytes(b"qt-platform")
    (src_v2x / "translations").mkdir()
    (src_v2x / "translations" / "qt_zh_CN.qm").write_bytes(b"qt-i18n")
    (src_v2x / "video2x.exe").write_bytes(b"v2x-cli")
    (src_v2x / "libvideo2x.dll").write_bytes(b"v2x-lib")
    (src_v2x / "video2x-qt6.exe").write_bytes(b"v2x-gui")
    (src_v2x / "Qt6Core.dll").write_bytes(b"qt6")
    (src_v2x / "opengl32sw.dll").write_bytes(b"mesa")
    (src_v2x / "dxcompiler.dll").write_bytes(b"dxc")
    (src_v2x / "D3Dcompiler_47.dll").write_bytes(b"d3d")
    (src_v2x / "unins000.exe").write_bytes(b"unins")
    (src_v2x / "unins000.dat").write_bytes(b"unins-dat")

    staging = tmp_path / "staging"
    summary = build_release._stage_bundled_tools(
        staging,
        ffmpeg_dir=src_ffmpeg,
        video2x_dir=src_v2x,
        smoke_test=False,
    )

    assert summary["ffmpeg_files"] == 3
    assert (staging / "ffmpeg" / "ffmpeg.exe").is_file()
    assert (staging / "ffmpeg" / "ffprobe.exe").is_file()
    assert (staging / "ffmpeg" / "avcodec-61.dll").is_file()
    assert not (staging / "ffmpeg" / "ffplay.exe").exists()
    assert not (staging / "ffmpeg" / "VSFilterMod64.dll").exists()

    assert (staging / "video2x" / "video2x.exe").is_file()
    assert (staging / "video2x" / "libvideo2x.dll").is_file()
    assert (staging / "video2x" / "models" / "realcugan" / "models-se" / "up2x-conservative.bin").is_file()
    assert not (staging / "video2x" / "video2x-qt6.exe").exists()
    assert not (staging / "video2x" / "Qt6Core.dll").exists()
    assert not (staging / "video2x" / "opengl32sw.dll").exists()
    assert not (staging / "video2x" / "dxcompiler.dll").exists()
    assert not (staging / "video2x" / "D3Dcompiler_47.dll").exists()
    assert not (staging / "video2x" / "unins000.exe").exists()
    assert not (staging / "video2x" / "platforms").exists()
    assert not (staging / "video2x" / "translations").exists()


def _make_minimal_pe64(imports: list[str], *, machine: int = 0x8664) -> bytes:
    """构造最小有效 PE64/PE32+ 测试文件，仅包含指定导入 DLL 名称。"""
    import struct

    buf = bytearray(0x400)
    buf[0:2] = b"MZ"
    pe_off = 0x80
    struct.pack_into("<I", buf, 0x3C, pe_off)
    buf[pe_off : pe_off + 4] = b"PE\x00\x00"
    coff = pe_off + 4
    opt_size = 0xF0
    struct.pack_into("<HH", buf, coff, machine, 1)  # machine, nsec=1
    struct.pack_into("<H", buf, coff + 16, opt_size)
    opt = coff + 20
    struct.pack_into("<H", buf, opt, 0x20B)  # PE32+
    imp_rva = 0x200
    struct.pack_into("<II", buf, opt + 112 + 8, imp_rva, 0x100)
    sec_off = opt + opt_size
    struct.pack_into("<IIII", buf, sec_off + 8, 0x200, 0x200, 0x200, 0x200)

    desc_off = 0x200
    str_off = 0x200 + (len(imports) + 1) * 20
    for idx, dll in enumerate(imports):
        name_rva = str_off
        encoded = dll.encode("ascii") + b"\x00"
        buf[str_off : str_off + len(encoded)] = encoded
        str_off += len(encoded)
        struct.pack_into("<IIIII", buf, desc_off + idx * 20, 0, 0, 0, name_rva, 0)
    return bytes(buf)


def test_bundle_vc_runtime_dlls_collects_transitive_x64_only(tmp_path: Path) -> None:
    target = tmp_path / "video2x"
    target.mkdir()
    (target / "video2x.exe").write_bytes(_make_minimal_pe64(["KERNEL32.dll", "MSVCP140.dll", "VCOMP140.dll"]))

    x86_dir = tmp_path / "syswow64"
    x86_dir.mkdir()
    (x86_dir / "msvcp140.dll").write_bytes(_make_minimal_pe64(["KERNEL32.dll"], machine=0x014C))

    x64_dir = tmp_path / "system32"
    x64_dir.mkdir()
    (x64_dir / "msvcp140.dll").write_bytes(_make_minimal_pe64(["VCRUNTIME140.dll", "VCRUNTIME140_1.dll"]))
    (x64_dir / "vcruntime140.dll").write_bytes(_make_minimal_pe64(["KERNEL32.dll"]))
    (x64_dir / "vcruntime140_1.dll").write_bytes(_make_minimal_pe64(["VCRUNTIME140.dll"]))
    (x64_dir / "vcomp140.dll").write_bytes(_make_minimal_pe64(["KERNEL32.dll"]))

    copied, copied_bytes = build_release._bundle_vc_runtime_dlls(target, search_dirs=[x86_dir, x64_dir])
    assert copied == ["msvcp140.dll", "vcomp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"]
    assert copied_bytes > 0
    for dll in copied:
        assert (target / dll).is_file()
        assert build_release._parse_pe_imports(target / dll)[0] == 0x8664


def test_bundle_vc_runtime_dlls_raises_when_missing(tmp_path: Path) -> None:
    target = tmp_path / "video2x"
    target.mkdir()
    (target / "video2x.exe").write_bytes(_make_minimal_pe64(["MSVCP140.dll"]))
    empty_dir = tmp_path / "empty_sys"
    empty_dir.mkdir()

    with pytest.raises(FileNotFoundError, match="msvcp140.dll"):
        build_release._bundle_vc_runtime_dlls(target, search_dirs=[empty_dir])


def test_installer_script_has_uninstall_cleanup_and_all_language_prompts() -> None:
    iss_text = (REPO_ROOT / "installer" / "framescale.iss").read_text(encoding="utf-8-sig")
    assert "function InitializeUninstall(): Boolean;" in iss_text
    assert "function ShowUninstallConfirmDialog(" in iss_text
    assert "DataCheck.Checked := False;" in iss_text
    assert "OutputCheck.Checked := False;" in iss_text
    assert "procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);" in iss_text
    assert "CleanupUpdateLeftovers(AppDir);" in iss_text
    assert "{param:REMOVEUSERDATA|0}" in iss_text
    assert "{param:REMOVEOUTPUTDIR|0}" in iss_text
    assert "{localappdata}\\FrameScale" in iss_text
    for lang in (
        "english",
        "chinesesimplified",
        "chinesetraditional",
        "japanese",
        "korean",
        "russian",
        "spanish",
        "german",
        "french",
    ):
        assert f"{lang}.UninstallConfirmText=" in iss_text
        assert f"{lang}.UninstallRemoveDataCheck=" in iss_text
        assert f"{lang}.UninstallRemoveOutputCheck=" in iss_text
        assert f"{lang}.UninstallBtnText=" in iss_text
