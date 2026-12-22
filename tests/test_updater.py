"""应用内更新链路全量单元测试与 API/桥接契约测试。"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from framescale import checkpoint
from framescale import config
from framescale import desktop
from framescale import media
from framescale import reuse
from framescale import updater
from framescale import version
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import identity
from scripts import generate_splash, simulate_update
from framescale.service import FrameScaleService
from framescale.storage import build_analysis_spec


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wait_manager_phase(mgr: updater.UpdateManager, targets: set[str], timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = mgr.get_status()
        if st["phase"] in targets:
            return st
        time.sleep(0.03)
    raise AssertionError(f"等待更新阶段 {targets} 超时，当前：{mgr.get_status()}")


def test_semver_comparison_and_no_downgrade(monkeypatch):
    assert version.compare_versions("0.10.0", "0.2.0") == 1
    assert version.is_newer_version("0.10.0", "0.2.0") is True
    assert version.is_newer_version("0.2.0", "0.10.0") is False
    assert version.is_newer_version("1.0.0", "1.0.0") is False
    assert version.is_newer_version("1.0.0", "1.0.0-rc.1") is True
    assert version.is_newer_version("1.0.0-beta.10", "1.0.0-beta.2") is True
    assert version.normalize_version("v0.2.0+build.5") == "0.2.0"
    assert version.normalize_version("") is None
    assert version.normalize_version(None) is None

    with pytest.raises(ValueError):
        version.parse_semver("0.2")
    with pytest.raises(ValueError):
        version.parse_semver("not-a-version")

    # 环境变量覆盖当前版本
    monkeypatch.setenv(version.UPDATE_CURRENT_VERSION_ENV, "0.9.5")
    assert version.get_current_version() == "0.9.5"
    monkeypatch.setenv(version.UPDATE_CURRENT_VERSION_ENV, "invalid")
    assert version.get_current_version() == version.APP_VERSION


def test_manifest_validation_and_unconfigured_silent_degrade(monkeypatch):
    # 默认版本真源为 1.0.0，默认更新源指向正式 GitHub Release latest.json
    assert version.APP_VERSION == "1.0.0"
    assert (
        version.DEFAULT_UPDATE_MANIFEST_URL
        == "https://github.com/cknrsz/FrameScale/releases/latest/download/latest.json"
    )
    monkeypatch.delenv(version.UPDATE_MANIFEST_URL_ENV, raising=False)
    assert version.get_manifest_url() == version.DEFAULT_UPDATE_MANIFEST_URL

    # 环境变量覆盖优先生效
    monkeypatch.setenv(version.UPDATE_MANIFEST_URL_ENV, "http://127.0.0.1:8765/latest.json")
    assert version.get_manifest_url() == "http://127.0.0.1:8765/latest.json"

    # 当更新源为空时仍安全静默降级为 unconfigured
    monkeypatch.delenv(version.UPDATE_MANIFEST_URL_ENV, raising=False)
    monkeypatch.setattr(version, "DEFAULT_UPDATE_MANIFEST_URL", "")
    res = updater.check_for_update(mode="auto")
    assert res["status"] == "unconfigured"
    assert res["configured"] is False
    assert res["has_update"] is False
    assert res["should_prompt"] is False

    # 非法清单校验
    with pytest.raises(updater.UpdateError):
        updater.parse_manifest({"version": "bad", "package_type": "exe", "url": "http://127.0.0.1/a.exe", "sha256": "a" * 64, "size": 10})
    with pytest.raises(updater.UpdateError):
        updater.parse_manifest({"version": "0.2.0", "package_type": "dmg", "url": "http://127.0.0.1/a.dmg", "sha256": "a" * 64, "size": 10})
    with pytest.raises(updater.UpdateError):
        updater.parse_manifest({"version": "0.2.0", "package_type": "exe", "url": "file:///etc/passwd", "sha256": "a" * 64, "size": 10})
    with pytest.raises(updater.UpdateError):
        updater.parse_manifest({"version": "0.2.0", "package_type": "exe", "url": "http://127.0.0.1/a.exe", "sha256": "short", "size": 10})
    with pytest.raises(updater.UpdateError):
        updater.parse_manifest({"version": "0.2.0", "package_type": "exe", "url": "http://127.0.0.1/a.exe", "sha256": "a" * 64, "size": 0})


def test_check_modes_skip_version_and_higher_semver_breakthrough(tmp_path: Path):
    srv_dir = tmp_path / "srv"
    srv_dir.mkdir()
    payload = srv_dir / "FrameScale.exe"
    payload.write_bytes(b"fake-exe-payload")
    manifest_file = srv_dir / "latest.json"

    def _write_manifest(ver: str) -> None:
        manifest_file.write_text(
            json.dumps(
                {
                    "version": ver,
                    "package_type": "exe",
                    "url": "FrameScale.exe",
                    "sha256": _sha256(payload.read_bytes()),
                    "size": payload.stat().st_size,
                    "notes": f"Release {ver}",
                }
            ),
            encoding="utf-8",
        )

    httpd, _th, base_url = simulate_update.start_local_update_server(srv_dir)
    manifest_url = f"{base_url}/latest.json"
    try:
        # 1. 同版本 / 本地更高版本 -> up_to_date，不降级
        _write_manifest("0.2.0")
        r_same = updater.check_for_update(mode="auto", manifest_url=manifest_url, current_version="0.2.0")
        assert r_same["status"] == "up_to_date" and r_same["has_update"] is False
        r_higher_local = updater.check_for_update(mode="auto", manifest_url=manifest_url, current_version="0.10.0")
        assert r_higher_local["status"] == "up_to_date" and r_higher_local["has_update"] is False

        # 2. 自动检查遇到已跳过版本 0.2.0 -> skipped=True, should_prompt=False
        r_auto_skip = updater.check_for_update(
            mode="auto",
            manifest_url=manifest_url,
            current_version="0.1.0",
            skipped_version="0.2.0",
        )
        assert r_auto_skip["status"] == "update_available"
        assert r_auto_skip["has_update"] is True
        assert r_auto_skip["skipped"] is True
        assert r_auto_skip["should_prompt"] is False

        # 3. 手动检查忽略已跳过版本 0.2.0 -> should_prompt=True
        r_manual = updater.check_for_update(
            mode="manual",
            manifest_url=manifest_url,
            current_version="0.1.0",
            skipped_version="0.2.0",
        )
        assert r_manual["status"] == "update_available"
        assert r_manual["skipped"] is False
        assert r_manual["should_prompt"] is True

        # 4. 远端升版至 0.10.0 (> 0.2.0 SemVer 边界) -> 自动检查打破跳过
        _write_manifest("0.10.0")
        r_auto_new = updater.check_for_update(
            mode="auto",
            manifest_url=manifest_url,
            current_version="0.1.0",
            skipped_version="0.2.0",
        )
        assert r_auto_new["status"] == "update_available"
        assert r_auto_new["skipped"] is False
        assert r_auto_new["should_prompt"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_skipped_update_version_persistence_and_no_run_key_pollution(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    try:
        client = TestClient(create_app(svc))
        assert client.get("/api/config").json()["skipped_update_version"] is None

        r1 = client.patch("/api/config", json={"skipped_update_version": "0.2.0"})
        assert r1.status_code == 200
        assert r1.json()["skipped_update_version"] == "0.2.0"
        assert config.load_app_config(cfg_path).skipped_update_version == "0.2.0"

        # 清空 skipped_update_version
        r2 = client.patch("/api/config", json={"skipped_update_version": None})
        assert r2.status_code == 200
        assert r2.json()["skipped_update_version"] is None
        assert config.load_app_config(cfg_path).skipped_update_version is None

        # 非法版本号被拒绝
        assert client.patch("/api/config", json={"skipped_update_version": "bad-ver"}).status_code == 422

        # 验证 skipped_update_version 不污染 analysis_spec / analysis_id / run_key / direct_run_key
        reuse_spec = reuse.ReuseConfig(strategy="reuse", strictness=30, slow_ratio=0.5).spec_dict()
        enc = media.Encoding(codec="libx264", crf=18, cq=20, preset="slow", refs=4, b_frames=0, gop_seconds=2)
        backend_spec = {"backend": "mock", "version": "1", "model": cfg.model, "noise": cfg.noise, "syncgap": cfg.syncgap}
        spec = build_analysis_spec(
            source_sha256="a" * 64,
            source_format={"width": 160, "height": 120, "fps": "24"},
            frames=24,
            reuse_spec=reuse_spec,
            mapping_sha256="b" * 64,
        )
        assert "skipped_update_version" not in spec
        rk1 = checkpoint.compute_run_key(analysis_id=identity(spec), scale=2, encoding=enc, backend_spec=backend_spec)
        rk2 = checkpoint.compute_run_key(
            analysis_id=identity(spec),
            scale=2,
            encoding=enc,
            backend_spec={**backend_spec, "skipped_update_version": "0.2.0"},
        )
        assert rk1 == rk2

        dk1 = checkpoint.compute_direct_run_key(
            source_sha256="a" * 64, reuse_spec=reuse_spec, scale=2, encoding=enc, backend_spec=backend_spec
        )
        dk2 = checkpoint.compute_direct_run_key(
            source_sha256="a" * 64,
            reuse_spec=reuse_spec,
            scale=2,
            encoding=enc,
            backend_spec={**backend_spec, "skipped_update_version": "0.2.0"},
        )
        assert dk1 == dk2
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_download_hash_mismatch_abort_and_cancel_cleanup(tmp_path: Path):
    install_dir = tmp_path / "中文 路径 应用"
    install_dir.mkdir()
    old_exe = install_dir / "FrameScale.exe"
    old_exe.write_bytes(b"OLD_EXE_BYTES")

    srv_dir = tmp_path / "srv"
    srv_dir.mkdir()
    payload_bytes = b"A" * (512 * 1024)
    (srv_dir / "new.exe").write_bytes(payload_bytes)
    bad_sha = "0" * 64
    (srv_dir / "bad_hash.json").write_text(
        json.dumps(
            {
                "version": "0.2.0",
                "package_type": "exe",
                "url": "new.exe",
                "sha256": bad_sha,
                "size": len(payload_bytes),
                "notes": "corrupt test",
            }
        ),
        encoding="utf-8",
    )
    (srv_dir / "good.json").write_text(
        json.dumps(
            {
                "version": "0.2.0",
                "package_type": "exe",
                "url": "new.exe",
                "sha256": _sha256(payload_bytes),
                "size": len(payload_bytes),
                "notes": "good test",
            }
        ),
        encoding="utf-8",
    )

    # 1. SHA-256 不匹配拒绝替换且清理暂存目录、不破坏旧版
    httpd, _th, base_url = simulate_update.start_local_update_server(srv_dir)
    try:
        mgr = updater.UpdateManager(
            target_resolver=lambda: (install_dir, old_exe),
            self_test_runner=lambda exe, staging_dir: {"ok": True, "frozen": True},
        )
        mgr.check(mode="manual", manifest_url=f"{base_url}/bad_hash.json")
        mgr.start_download()
        st = _wait_manager_phase(mgr, {"error", "ready_to_restart"})
        assert st["phase"] == "error"
        assert st["error_code"] == "verify_failed"
        assert old_exe.read_bytes() == b"OLD_EXE_BYTES"
        staging_root = install_dir / updater.STAGING_DIR_NAME
        assert not staging_root.exists() or not any(staging_root.iterdir())
    finally:
        httpd.shutdown()
        httpd.server_close()

    # 2. 传输中断清理暂存目录
    httpd_abort, _th2, base_url_abort = simulate_update.start_local_update_server(srv_dir, abort_after_kb=64)
    try:
        mgr2 = updater.UpdateManager(
            target_resolver=lambda: (install_dir, old_exe),
            self_test_runner=lambda exe, staging_dir: {"ok": True, "frozen": True},
        )
        mgr2.check(mode="manual", manifest_url=f"{base_url_abort}/good.json")
        mgr2.start_download()
        st2 = _wait_manager_phase(mgr2, {"error", "ready_to_restart"})
        assert st2["phase"] == "error"
        assert st2["error_code"] in {"download_failed", "verify_failed"}
        assert old_exe.read_bytes() == b"OLD_EXE_BYTES"
        staging_root = install_dir / updater.STAGING_DIR_NAME
        assert not staging_root.exists() or not any(staging_root.iterdir())
    finally:
        httpd_abort.shutdown()
        httpd_abort.server_close()

    # 3. 限速下载中途取消，立即清理暂存目录
    httpd_slow, _th3, base_url_slow = simulate_update.start_local_update_server(srv_dir, throttle_kbps=64)
    try:
        mgr3 = updater.UpdateManager(
            target_resolver=lambda: (install_dir, old_exe),
            self_test_runner=lambda exe, staging_dir: {"ok": True, "frozen": True},
        )
        mgr3.check(mode="manual", manifest_url=f"{base_url_slow}/good.json")
        mgr3.start_download()
        time.sleep(0.15)
        st3 = mgr3.cancel()
        assert st3["phase"] == "cancelled"
        assert old_exe.read_bytes() == b"OLD_EXE_BYTES"
        staging_root = install_dir / updater.STAGING_DIR_NAME
        assert not staging_root.exists() or not any(staging_root.iterdir())
    finally:
        httpd_slow.shutdown()
        httpd_slow.server_close()


def test_writability_and_active_tasks_gates(tmp_path: Path):
    install_dir = tmp_path / "app"
    install_dir.mkdir()
    exe_path = install_dir / "FrameScale.exe"
    exe_path.write_bytes(b"exe")
    manifest = updater.UpdateManifest(
        version="0.2.0",
        package_type="exe",
        url="http://127.0.0.1:9999/FrameScale.exe",
        sha256="a" * 64,
        size=1024,
    )

    # 1. 活跃任务拦截
    mgr_busy = updater.UpdateManager(
        has_active_tasks_fn=lambda: True,
        target_resolver=lambda: (install_dir, exe_path),
    )
    with pytest.raises(updater.UpdateError) as exc_info:
        mgr_busy.start_download(manifest=manifest)
    assert exc_info.value.code == "active_tasks"

    # 2. 目标目录不可写拦截
    mgr_ro = updater.UpdateManager(
        has_active_tasks_fn=lambda: False,
        target_resolver=lambda: (install_dir, exe_path),
    )
    with patch.object(updater, "check_install_dir_writable", return_value=(False, "Access is denied")):
        with pytest.raises(updater.UpdateError) as exc_info2:
            mgr_ro.start_download(manifest=manifest)
        assert exc_info2.value.code == "dir_not_writable"


def test_exe_and_zip_replace_rollback_and_preserve_user_data_chinese_path(tmp_path: Path):
    # --- A. EXE 替换与失败回滚（含中文与空格路径）---
    exe_dir = tmp_path / "中文 路径 EXE"
    exe_dir.mkdir()
    target_exe = exe_dir / "FrameScale.exe"
    target_exe.write_bytes(b"OLD_EXE_V1")
    user_cfg = exe_dir / config.DEFAULT_CONFIG_FILENAME
    user_cfg.write_text('{"strictness": 42}\n', encoding="utf-8")
    staged_exe = exe_dir / "staged_new.exe"
    staged_exe.write_bytes(b"NEW_EXE_V2")
    bak_exe = exe_dir / "FrameScale.exe.bak"

    # 成功替换
    res_exe = updater.apply_update_job(
        {
            "package_type": "exe",
            "target_dir": str(exe_dir),
            "target_exe": str(target_exe),
            "staged_path": str(staged_exe),
            "backup_path": str(bak_exe),
        }
    )
    assert res_exe["ok"] is True
    assert target_exe.read_bytes() == b"NEW_EXE_V2"
    assert bak_exe.read_bytes() == b"OLD_EXE_V1"
    assert user_cfg.read_text(encoding="utf-8") == '{"strictness": 42}\n'

    # 失败回滚：模拟第二次替换时 staged_path 移动抛 OSError
    bad_staged = exe_dir / "staged_fail.exe"
    bad_staged.write_bytes(b"BROKEN_V3")
    orig_replace = os.replace
    call_count = {"n": 0}

    def _flaky_replace(src, dst):
        call_count["n"] += 1
        if Path(src) == bad_staged:
            raise PermissionError("Simulated AV lock")
        return orig_replace(src, dst)

    with patch.object(updater.os, "replace", side_effect=_flaky_replace):
        with pytest.raises(updater.UpdateError) as exc_rb:
            updater.apply_update_job(
                {
                    "package_type": "exe",
                    "target_dir": str(exe_dir),
                    "target_exe": str(target_exe),
                    "staged_path": str(bad_staged),
                    "backup_path": str(bak_exe),
                }
            )
        assert exc_rb.value.code == "apply_failed"
    # 回滚后应恢复为 V2
    assert target_exe.read_bytes() == b"NEW_EXE_V2"

    # --- B. ZIP 目录替换、Zip Slip 防护与保留用户数据 ---
    zip_root = tmp_path / "中文 路径 ZIP"
    zip_root.mkdir()
    (zip_root / "FrameScale.exe").write_bytes(b"OLD_ZIP_EXE")
    (zip_root / "old_dll.dll").write_bytes(b"OLD_DLL")
    (zip_root / config.DEFAULT_CONFIG_FILENAME).write_text('{"language": "en"}\n', encoding="utf-8")
    (zip_root / "data").mkdir()
    (zip_root / "data" / "queue.json").write_text('{"items": ["keep"]}\n', encoding="utf-8")
    (zip_root / "output").mkdir()
    (zip_root / "output" / "movie_2x.mp4").write_bytes(b"VIDEO_BYTES")

    # Zip Slip 拦截
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "bad")
    with pytest.raises(updater.UpdateError) as exc_slip:
        updater.extract_zip_safe(evil_zip, tmp_path / "evil_out")
    assert exc_slip.value.code == "extract_failed"

    # 合法 ZIP（带单层顶目录，且故意混入同名 framescale.config.json 验证不被覆盖）
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("FrameScale/FrameScale.exe", b"NEW_ZIP_EXE")
        zf.writestr("FrameScale/new_dll.dll", b"NEW_DLL")
        zf.writestr("FrameScale/framescale.config.json", '{"language": "BAD_OVERWRITE"}')

    extracted = updater.extract_zip_safe(good_zip, tmp_path / "good_out")
    assert extracted.name == "FrameScale"
    assert updater.locate_staged_executable(extracted).name == "FrameScale.exe"

    bak_dir = zip_root / ".framescale_update_bak_test"
    res_zip = updater.apply_update_job(
        {
            "package_type": "zip",
            "target_dir": str(zip_root),
            "target_exe": str(zip_root / "FrameScale.exe"),
            "staged_path": str(extracted),
            "backup_path": str(bak_dir),
            "preserve_names": sorted(updater.PRESERVED_USER_ENTRIES),
        }
    )
    assert res_zip["ok"] is True
    assert (zip_root / "FrameScale.exe").read_bytes() == b"NEW_ZIP_EXE"
    assert (zip_root / "new_dll.dll").read_bytes() == b"NEW_DLL"
    assert not (zip_root / "old_dll.dll").exists()
    # 用户数据与配置完好无损
    assert (zip_root / config.DEFAULT_CONFIG_FILENAME).read_text(encoding="utf-8") == '{"language": "en"}\n'
    assert (zip_root / "data" / "queue.json").read_text(encoding="utf-8") == '{"items": ["keep"]}\n'
    assert (zip_root / "output" / "movie_2x.mp4").read_bytes() == b"VIDEO_BYTES"


def test_installer_reserved_contract_and_dry_run(tmp_path: Path):
    installer_exe = tmp_path / "FrameScale-Setup-0.2.0.exe"
    installer_exe.write_bytes(b"INSTALLER_BINARY")
    target_dir = tmp_path / "App Dir"
    target_dir.mkdir()

    # 默认用户级静默参数
    default_cmd = updater.build_installer_command(installer_exe, (), install_dir=target_dir)
    assert default_cmd[0] == str(installer_exe)
    assert "/VERYSILENT" in default_cmd
    assert "/CURRENTUSER" in default_cmd
    assert f"/DIR={target_dir}" in default_cmd

    # 自定义清单静默参数（支持 {install_dir} 占位符）
    custom_cmd = updater.build_installer_command(
        installer_exe,
        ["/S", "/D={install_dir}"],
        install_dir=target_dir,
    )
    assert custom_cmd == [str(installer_exe), "/S", f"/D={target_dir}"]

    # dry-run 契约
    dry_res = updater.apply_update_job(
        {
            "package_type": "installer",
            "target_dir": str(target_dir),
            "target_exe": str(target_dir / "FrameScale.exe"),
            "staged_path": str(installer_exe),
            "backup_path": str(target_dir / "bak"),
            "silent_args": ["/S", "/D={install_dir}"],
        },
        dry_run=True,
    )
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["package_type"] == "installer"
    assert dry_res["command"] == custom_cmd


def test_handoff_files_encoding_and_splash_visual_alignment(tmp_path: Path):
    # 验证过渡小框视觉常量与 scripts/generate_splash.py 严格一致
    assert updater.TRANSITION_UI_THEME["width"] == generate_splash.WIDTH
    assert updater.TRANSITION_UI_THEME["height"] == generate_splash.HEIGHT
    assert updater.TRANSITION_UI_THEME["bg_color"] == generate_splash.BG_COLOR
    assert updater.TRANSITION_UI_THEME["border_color"] == generate_splash.BORDER_COLOR
    assert updater.TRANSITION_UI_THEME["title_color"] == generate_splash.TITLE_COLOR

    helper_dir = tmp_path / "更新 接力 目录"
    job = {
        "old_pid": 12345,
        "package_type": "exe",
        "target_dir": str(tmp_path / "目标 目录"),
        "target_exe": str(tmp_path / "目标 目录" / "FrameScale.exe"),
        "staged_path": str(tmp_path / "暂存 目录" / "new.exe"),
        "backup_path": str(tmp_path / "目标 目录" / "FrameScale.exe.bak"),
        "preserve_names": sorted(updater.PRESERVED_USER_ENTRIES),
        "ui_texts": desktop.build_update_transition_texts("zh-CN"),
        "theme_colors": dict(updater.TRANSITION_UI_THEME),
    }
    script_path, job_path = updater.write_handoff_files(job, helper_dir=helper_dir)
    assert script_path.is_file()
    assert job_path.is_file()
    # PowerShell 脚本必须带 UTF-8 BOM
    assert script_path.read_bytes().startswith(b"\xef\xbb\xbf")
    parsed_job = json.loads(job_path.read_text(encoding="utf-8"))
    assert parsed_job["target_dir"] == job["target_dir"]
    assert parsed_job["ui_texts"]["preparing"] == "正在准备更新…"

    # 验证 PyInstaller _MEI 环境变量清洗与 PNG 过渡图标转换
    dirty_env = {
        "PATH": r"C:\Users\u\AppData\Local\Temp\_MEI12345;C:\Windows\System32",
        "_MEIPASS2": r"C:\Users\u\AppData\Local\Temp\_MEI12345",
        "_PYI_APPLICATION_HOME_DIR": r"C:\Users\u\AppData\Local\Temp\_MEI12345",
        "_PYI_PARENT_PROCESS_LEVEL": "1",
        "TCL_LIBRARY": r"C:\Users\u\AppData\Local\Temp\_MEI12345\_tcl_data",
        "KEEP_ME": "1",
    }
    cleaned_env = updater.clean_pyinstaller_env(dirty_env)
    assert "_MEIPASS2" not in cleaned_env
    assert "_PYI_APPLICATION_HOME_DIR" not in cleaned_env
    assert "_PYI_PARENT_PROCESS_LEVEL" not in cleaned_env
    assert "TCL_LIBRARY" not in cleaned_env
    assert "_MEI12345" not in cleaned_env["PATH"]
    assert r"C:\Windows\System32" in cleaned_env["PATH"]
    assert cleaned_env["KEEP_ME"] == "1"

    ico_path = desktop.resolve_app_icon_path()
    if ico_path is not None and ico_path.is_file():
        png_str = updater.prepare_transition_icon_png(ico_path, helper_dir)
        assert png_str is not None
        png_path = Path(png_str)
        assert png_path.is_file() and png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    # 在 Windows 下真实调用 launch_handoff_helper（无重启 exe 目标）验证 PowerShell 不会被 creationflags 吞掉
    if os.name == "nt":
        real_dir = tmp_path / "真实 接力 目录"
        real_dir.mkdir()
        target_exe = real_dir / "FrameScale.exe"
        staged_exe = real_dir / "staged.exe"
        target_exe.write_bytes(b"OLD_REAL_PS1")
        staged_exe.write_bytes(b"NEW_REAL_PS1")
        ps_job = {
            "old_pid": 0,
            "package_type": "exe",
            "target_dir": str(real_dir),
            "target_exe": str(target_exe),
            "staged_path": str(staged_exe),
            "backup_path": str(real_dir / "FrameScale.exe.bak"),
            "preserve_names": sorted(updater.PRESERVED_USER_ENTRIES),
            "clear_env": [version.UPDATE_CURRENT_VERSION_ENV],
            "ui_texts": desktop.build_update_transition_texts("zh-CN"),
            "theme_colors": dict(updater.TRANSITION_UI_THEME),
        }
        ps_helper_dir = tmp_path / "ps_helper_real"
        sp, jp = updater.write_handoff_files(ps_job, helper_dir=ps_helper_dir)
        # 避免对假二进制执行 Process::Start 导致弹窗阻塞，仅替换最后启动行为为无害退出
        ps_src = sp.read_text(encoding="utf-8-sig")
        ps_src = ps_src.replace(
            "[void][System.Diagnostics.Process]::Start($psi)",
            "$null = $psi",
        )
        sp.write_text(ps_src, encoding="utf-8-sig")
        proc = updater.launch_handoff_helper(sp, jp)
        rc = proc.wait(timeout=15)
        assert rc == 0
        assert target_exe.read_bytes() == b"NEW_REAL_PS1"
        assert (real_dir / "FrameScale.exe.bak").read_bytes() == b"OLD_REAL_PS1"


def test_update_api_bridge_and_frontend_markup(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "framescale.config.json"
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    try:
        client = TestClient(create_app(svc))

        # 1. /api/system/check 与 /api/system/update/status 返回统一版本号
        sc = client.get("/api/system/check").json()
        assert sc["app_version"] == version.get_current_version()

        st = client.get("/api/system/update/status").json()
        assert st["current_version"] == version.get_current_version()
        assert st["phase"] == "idle"

        # 2. 未配置更新源时检查返回 unconfigured
        monkeypatch.delenv(version.UPDATE_MANIFEST_URL_ENV, raising=False)
        monkeypatch.setattr(version, "DEFAULT_UPDATE_MANIFEST_URL", "")
        chk = client.post("/api/system/update/check", json={"mode": "manual"}).json()
        assert chk["status"] == "unconfigured"

        # 3. 桌面端桥接契约
        bridge = desktop.DesktopBridge(svc)
        assert bridge.get_app_version() == version.get_current_version()
        # 未准备完成时调用 apply_update_and_restart 返回清晰错误而非崩溃
        apply_res = bridge.apply_update_and_restart()
        assert apply_res["ok"] is False
        assert apply_res["code"] == "not_ready"

        # 4. --self-test 报告包含单一版本真源并写入进度文件
        progress_file = tmp_path / "selftest_progress.json"
        report = desktop.run_self_test(progress_path=progress_file)
        assert report["ok"] is True
        assert report["version"] == version.get_current_version()
        assert progress_file.is_file()
        prog_data = json.loads(progress_file.read_text(encoding="utf-8"))
        assert prog_data["percent"] == 100.0
        assert prog_data["step"] == "done"

        # 5. 前端设置抽屉与更新确认/进度弹窗标记检查
        html = client.get("/").text
        for marker in (
            'id="settingAppVersion"',
            'id="btnCheckUpdate"',
            'id="updateModal"',
            'id="updateConfirmSection"',
            'id="updateProgressSection"',
            'id="btnUpdateSkip"',
            'id="btnUpdateLater"',
            'id="btnUpdateNow"',
            'id="btnUpdateCancel"',
            'id="updateProgressFill"',
        ):
            assert marker in html, f"missing {marker}"

        api_js = client.get("/static/js/api.js").text
        for fn in ("getUpdateStatus", "checkUpdate", "startUpdate", "cancelUpdate", "applyUpdateAndRestart", "update_progress"):
            assert fn in api_js, f"missing {fn}"
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_incremental_update_zip_range_only_downloads_changed_files_and_preserves_uninstaller(tmp_path: Path):
    import random

    rng = random.Random(42)
    big_unchanged = rng.randbytes(384 * 1024)
    old_exe_bytes = b"EXE_V100_" + rng.randbytes(4096)
    new_exe_bytes = b"EXE_V101_" + rng.randbytes(4096)

    # 1. 构造本地 1.0.0 安装目录（含卸载器与用户数据）
    install_dir = tmp_path / "FrameScale 本地安装"
    (install_dir / "_internal").mkdir(parents=True)
    (install_dir / "FrameScale.exe").write_bytes(old_exe_bytes)
    (install_dir / "_internal" / "heavy_unchanged.dll").write_bytes(big_unchanged)
    (install_dir / "_internal" / "obsolete_old.dll").write_bytes(b"REMOVE_ME")
    (install_dir / "unins000.exe").write_bytes(b"KEEP_UNINS_EXE")
    (install_dir / "unins000.dat").write_bytes(b"KEEP_UNINS_DAT")
    (install_dir / config.DEFAULT_CONFIG_FILENAME).write_text('{"strictness": 25}\n', encoding="utf-8")
    (install_dir / "data").mkdir()
    (install_dir / "data" / "queue.json").write_text('{"keep": true}\n', encoding="utf-8")
    (install_dir / "output").mkdir()
    (install_dir / "output" / "done.mp4").write_bytes(b"KEEP_VIDEO")

    # 2. 构造远端 1.0.1 目录并打包 ZIP + files.json（仅 exe 变更 + 新增 1 个小文件 + 删除 obsolete_old.dll）
    v101_dir = tmp_path / "v101_src"
    (v101_dir / "_internal").mkdir(parents=True)
    (v101_dir / "FrameScale.exe").write_bytes(new_exe_bytes)
    (v101_dir / "_internal" / "heavy_unchanged.dll").write_bytes(big_unchanged)
    (v101_dir / "_internal" / "new_feature.json").write_text('{"ver": "1.0.1"}\n', encoding="utf-8")

    srv_dir = tmp_path / "release_srv"
    srv_dir.mkdir()
    zip_name = "FrameScale-1.0.1-win64.zip"
    zip_path = srv_dir / zip_name
    zip_info, entries = updater.build_directory_update_archive(
        v101_dir,
        zip_path,
        archive_url=zip_name,
        top_prefix="FrameScale",
    )
    files_name = "FrameScale-1.0.1-files.json"
    files_path = srv_dir / files_name
    files_path.write_text(json.dumps({"version": "1.0.1", "files": entries}), encoding="utf-8")
    (srv_dir / "latest.json").write_text(
        json.dumps(
            {
                "version": "1.0.1",
                "package_type": "zip",
                "url": zip_name,
                "sha256": zip_info["sha256"],
                "size": zip_info["size"],
                "files_manifest_url": files_name,
                "files_manifest_sha256": _sha256(files_path.read_bytes()),
                "files_manifest_size": files_path.stat().st_size,
                "notes": "Incremental 1.0.1",
            }
        ),
        encoding="utf-8",
    )

    httpd, _th, base_url = simulate_update.start_local_update_server(srv_dir, support_range=True)
    try:
        mgr = updater.UpdateManager(
            target_resolver=lambda: (install_dir, install_dir / "FrameScale.exe"),
            self_test_runner=lambda exe, staging_dir: {"ok": True, "frozen": True},
        )
        chk = mgr.check(mode="manual", manifest_url=f"{base_url}/latest.json")
        assert chk["status"] == "update_available"
        mgr.start_download()
        st = _wait_manager_phase(mgr, {"ready_to_restart", "error"})
        assert st["phase"] == "ready_to_restart", st
        assert st["update_mode"] == "incremental"
        # 仅下载变更的 exe + new_feature.json，下载字节远小于完整包（< 10%）
        assert 0 < st["downloaded_bytes"] < zip_info["size"] * 0.1

        job = mgr._prepared_job
        assert job is not None
        assert job["uninstall_reg_subkey"] == version.APP_UNINSTALL_REG_SUBKEY
        res = updater.apply_update_job(job)
        assert res["ok"] is True

        # 变更生效 & 旧冗余文件已清理
        assert (install_dir / "FrameScale.exe").read_bytes() == new_exe_bytes
        assert (install_dir / "_internal" / "heavy_unchanged.dll").read_bytes() == big_unchanged
        assert (install_dir / "_internal" / "new_feature.json").is_file()
        assert not (install_dir / "_internal" / "obsolete_old.dll").exists()

        # 卸载器与用户数据完好无损
        assert (install_dir / "unins000.exe").read_bytes() == b"KEEP_UNINS_EXE"
        assert (install_dir / "unins000.dat").read_bytes() == b"KEEP_UNINS_DAT"
        assert (install_dir / config.DEFAULT_CONFIG_FILENAME).read_text(encoding="utf-8") == '{"strictness": 25}\n'
        assert (install_dir / "data" / "queue.json").read_text(encoding="utf-8") == '{"keep": true}\n'
        assert (install_dir / "output" / "done.mp4").read_bytes() == b"KEEP_VIDEO"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_incremental_fallback_to_full_zip_when_manifest_missing_or_range_unsupported(tmp_path: Path):
    import random

    rng = random.Random(7)
    shared = rng.randbytes(128 * 1024)

    install_dir = tmp_path / "app"
    install_dir.mkdir()
    (install_dir / "FrameScale.exe").write_bytes(b"OLD_EXE")
    (install_dir / "shared.bin").write_bytes(shared)

    v2_dir = tmp_path / "v2"
    v2_dir.mkdir()
    (v2_dir / "FrameScale.exe").write_bytes(b"NEW_EXE")
    (v2_dir / "shared.bin").write_bytes(shared)

    srv_dir = tmp_path / "srv"
    srv_dir.mkdir()
    zip_name = "FrameScale-1.0.2-win64.zip"
    zip_info, entries = updater.build_directory_update_archive(
        v2_dir,
        srv_dir / zip_name,
        archive_url=zip_name,
        top_prefix="FrameScale",
    )
    files_name = "FrameScale-1.0.2-files.json"
    files_path = srv_dir / files_name
    files_path.write_text(json.dumps({"version": "1.0.2", "files": entries}), encoding="utf-8")

    # A. 无增量清单 -> 回退完整包
    (srv_dir / "no_delta.json").write_text(
        json.dumps(
            {
                "version": "1.0.2",
                "package_type": "zip",
                "url": zip_name,
                "sha256": zip_info["sha256"],
                "size": zip_info["size"],
            }
        ),
        encoding="utf-8",
    )
    # B. 有增量清单但服务端不支持 Range（返回 200）-> 自动平滑回退完整包
    (srv_dir / "with_delta.json").write_text(
        json.dumps(
            {
                "version": "1.0.2",
                "package_type": "zip",
                "url": zip_name,
                "sha256": zip_info["sha256"],
                "size": zip_info["size"],
                "files_manifest_url": files_name,
                "files_manifest_sha256": _sha256(files_path.read_bytes()),
            }
        ),
        encoding="utf-8",
    )

    httpd, _th, base_url = simulate_update.start_local_update_server(srv_dir, support_range=False)
    try:
        for manifest_name in ("no_delta.json", "with_delta.json"):
            mgr = updater.UpdateManager(
                target_resolver=lambda: (install_dir, install_dir / "FrameScale.exe"),
                self_test_runner=lambda exe, staging_dir: {"ok": True, "frozen": True},
            )
            mgr.check(mode="manual", manifest_url=f"{base_url}/{manifest_name}")
            mgr.start_download()
            st = _wait_manager_phase(mgr, {"ready_to_restart", "error"})
            assert st["phase"] == "ready_to_restart", (manifest_name, st)
            assert st["update_mode"] == "full"
            assert st["downloaded_bytes"] == zip_info["size"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_preserved_uninstaller_patterns_ssl_and_display_version_sync(tmp_path: Path, monkeypatch):
    import ssl
    import sys as _sys
    import types

    assert updater._is_preserved_entry("unins000.exe") is True
    assert updater._is_preserved_entry("unins000.dat") is True
    assert updater._is_preserved_entry("UNINS001.EXE") is True
    assert updater._is_preserved_entry("unins002.msg") is True
    assert updater._is_preserved_entry("framescale.config.json") is True
    assert updater._is_preserved_entry("FrameScale.exe") is False

    ctx = updater._build_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)

    # 使用内存隔离假 winreg 测试 DisplayVersion 同步与 InstallLocation 匹配保护
    install_loc = tmp_path / "AppInstall"
    other_loc = tmp_path / "OtherInstall"
    install_loc.mkdir()
    other_loc.mkdir()

    fake_store: dict[str, dict[str, str]] = {
        version.APP_UNINSTALL_REG_SUBKEY: {
            "DisplayVersion": "1.0.0",
            "InstallLocation": str(install_loc) + "\\",
        }
    }

    class _FakeRegKey:
        def __init__(self, subkey: str) -> None:
            self.subkey = subkey

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    fake_winreg = types.SimpleNamespace(
        HKEY_CURRENT_USER=object(),
        KEY_READ=1,
        KEY_SET_VALUE=2,
        REG_SZ=1,
        OpenKey=lambda _root, subkey, _res=0, _acc=0: (
            _FakeRegKey(subkey)
            if subkey in fake_store
            else (_ for _ in ()).throw(FileNotFoundError(subkey))
        ),
        QueryValueEx=lambda key, name: (
            (fake_store[key.subkey][name], 1)
            if name in fake_store[key.subkey]
            else (_ for _ in ()).throw(FileNotFoundError(name))
        ),
        SetValueEx=lambda key, name, _res, _type, val: fake_store[key.subkey].__setitem__(name, str(val)),
    )
    monkeypatch.setattr(updater.os, "name", "nt")
    monkeypatch.setitem(_sys.modules, "winreg", fake_winreg)

    # 目录不匹配时不误改其他安装副本
    assert updater.sync_uninstall_display_version("1.0.1", target_dir=other_loc) is False
    assert fake_store[version.APP_UNINSTALL_REG_SUBKEY]["DisplayVersion"] == "1.0.0"

    # 目录匹配时同步更新 DisplayVersion
    assert updater.sync_uninstall_display_version("1.0.1", target_dir=install_loc) is True
    assert fake_store[version.APP_UNINSTALL_REG_SUBKEY]["DisplayVersion"] == "1.0.1"

    # 注册表键不存在时安全返回 False
    assert updater.sync_uninstall_display_version("1.0.2", reg_subkey=r"Software\NonExistent") is False


def test_build_release_script_generates_valid_manifest_and_files_index(tmp_path: Path):
    from scripts import build_release

    fake_dist = tmp_path / "dist_app"
    (fake_dist / "_internal").mkdir(parents=True)
    (fake_dist / "FrameScale.exe").write_bytes(b"FAKE_EXE_100")
    (fake_dist / "_internal" / "mod.pyd").write_bytes(b"FAKE_PYD_100")

    out_dir = tmp_path / "release_out"
    summary = build_release.build_release_artifacts(
        release_dir=out_dir,
        dist_app_dir=fake_dist,
        app_version="1.0.0",
        skip_desktop_build=True,
        skip_installer=True,
    )
    assert summary["ok"] is True
    latest_path = out_dir / "latest.json"
    files_path = out_dir / "FrameScale-1.0.0-files.json"
    zip_path = out_dir / "FrameScale-1.0.0-win64.zip"
    assert latest_path.is_file() and files_path.is_file() and zip_path.is_file()

    manifest = updater.parse_manifest(json.loads(latest_path.read_text(encoding="utf-8")))
    assert manifest.version == "1.0.0"
    assert manifest.package_type == "zip"
    assert manifest.url.endswith("/v1.0.0/FrameScale-1.0.0-win64.zip")
    assert manifest.files_manifest_url is not None
    assert manifest.files_manifest_url.endswith("/v1.0.0/FrameScale-1.0.0-files.json")

    parsed_files = updater.parse_files_manifest(
        json.loads(files_path.read_text(encoding="utf-8")),
        default_archive_url=manifest.url,
    )
    assert {e.path for e in parsed_files} == {"FrameScale.exe", "_internal/mod.pyd"}
    assert all(e.zip_offset is not None and e.zip_compressed_size is not None for e in parsed_files)


def test_inno_setup_language_dialog_defaults_to_english_and_covers_all_supported_languages():
    import re as _re

    repo_root = Path(__file__).resolve().parent.parent
    iss_path = repo_root / "installer" / "framescale.iss"
    iss_text = iss_path.read_text(encoding="utf-8")

    # 始终弹出语言选择框且默认选英语
    assert "ShowLanguageDialog=yes" in iss_text
    assert "LanguageDetectionMethod=none" in iss_text

    # [Languages] 覆盖全部 9 种软件支持语言且首项为 english
    lang_block = iss_text.split("[Languages]", 1)[1].split("[Tasks]", 1)[0]
    inno_langs = _re.findall(r'Name:\s*"([^"]+)"', lang_block)
    assert inno_langs[0] == "english"
    assert len(inno_langs) == len(config.SUPPORTED_LANGUAGES)

    # 所有自定义 .isl 文件存在
    for rel_isl in _re.findall(r'MessagesFile:\s*"(languages\\[^"]+)"', lang_block):
        assert (repo_root / "installer" / rel_isl.replace("\\", "/")).is_file()

    # [Code] 映射覆盖软件支持的全部语言并写入 framescale.config.json
    code_block = iss_text.split("[Code]", 1)[1]
    for code in config.SUPPORTED_LANGUAGES:
        assert f"'{code}'" in code_block, f"missing language mapping for {code}"
    assert "framescale.config.json" in code_block
    assert "CurStepChanged" in code_block
