from __future__ import annotations

import queue
import threading
import time
from fractions import Fraction
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from framescale import checkpoint
from framescale import config
from framescale import desktop
from framescale import media
from framescale import reuse
from framescale import service as service_mod
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import command, identity
from framescale.service import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    FrameScaleService,
    _SleepInhibitor,
    perform_system_power_action,
    set_thread_execution_state,
)
from framescale.storage import build_analysis_spec


def _create_tiny_video(path: Path, cfg: config.AppConfig, *, frames: int = 8) -> Path:
    duration = frames / 24.0
    command(
        [
            *media.ffmpeg_base(cfg),
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s=160x120:r=24:d={duration:.3f}",
            "-frames:v",
            str(frames),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-bf",
            "0",
            str(path),
        ]
    )
    return path


def _drain_events(q: queue.Queue[dict]) -> list[dict]:
    items: list[dict] = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            return items


def _wait_for_status(svc: FrameScaleService, vid: str, target: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = svc.get_video(vid)
        if item["status"] == target:
            return item
        if item["status"] == "failed":
            raise AssertionError(f"任务意外失败：{item}")
        time.sleep(0.05)
    raise AssertionError(f"等待任务状态 {target} 超时，当前：{svc.get_video(vid)['status']}")


def test_settings_config_persistence_and_validation(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
    )
    assert cfg.prevent_sleep is False
    assert cfg.after_complete_action == "none"
    assert cfg.language == "zh-CN"

    svc = FrameScaleService(cfg=cfg, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    try:
        client = TestClient(create_app(svc))
        r0 = client.get("/api/config")
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["prevent_sleep"] is False
        assert d0["after_complete_action"] == "none"
        assert d0["language"] == "zh-CN"

        r1 = client.patch(
            "/api/config",
            json={
                "prevent_sleep": True,
                "after_complete_action": "sleep",
                "language": "zh-CN",
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["prevent_sleep"] is True
        assert d1["after_complete_action"] == "sleep"
        assert d1["language"] == "zh-CN"

        reloaded = config.load_app_config(cfg_path)
        assert reloaded.prevent_sleep is True
        assert reloaded.after_complete_action == "sleep"
        assert reloaded.language == "zh-CN"

        # 非法值被拒绝
        assert client.patch("/api/config", json={"after_complete_action": "hibernate"}).status_code == 422
        assert client.patch("/api/config", json={"language": "en-US"}).status_code == 400
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_settings_do_not_pollute_analysis_spec_or_run_keys(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    cfg_a = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    cfg_b = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        prevent_sleep=True,
        after_complete_action="shutdown",
        language="zh-CN",
    )
    reuse_spec = reuse.ReuseConfig(strategy="reuse", strictness=30, slow_ratio=0.5).spec_dict()
    enc = media.Encoding(codec="libx264", crf=18, cq=20, preset="slow", refs=4, b_frames=0, gop_seconds=2)
    backend_spec = {"backend": "mock", "version": "1", "model": cfg_a.model, "noise": cfg_a.noise, "syncgap": cfg_a.syncgap}

    spec_a = build_analysis_spec(
        source_sha256="a" * 64,
        source_format={"width": 160, "height": 120, "fps": "24"},
        frames=24,
        reuse_spec=reuse_spec,
        mapping_sha256="b" * 64,
    )
    assert "prevent_sleep" not in spec_a
    assert "after_complete_action" not in spec_a
    assert "language" not in spec_a

    run_key_a = checkpoint.compute_run_key(
        analysis_id=identity(spec_a), scale=2, encoding=enc, backend_spec=backend_spec
    )
    run_key_b = checkpoint.compute_run_key(
        analysis_id=identity(spec_a),
        scale=2,
        encoding=enc,
        backend_spec={**backend_spec, "prevent_sleep": True, "after_complete_action": "exit", "language": "zh-CN"},
    )
    assert run_key_a == run_key_b

    dkey_a = checkpoint.compute_direct_run_key(
        source_sha256="a" * 64, reuse_spec=reuse_spec, scale=2, encoding=enc, backend_spec=backend_spec
    )
    dkey_b = checkpoint.compute_direct_run_key(
        source_sha256="a" * 64,
        reuse_spec=reuse_spec,
        scale=2,
        encoding=enc,
        backend_spec={**backend_spec, "prevent_sleep": True, "after_complete_action": "sleep"},
    )
    assert dkey_a == dkey_b

    # 确认更新 3 个全局设置不会修改现有任务的配置/analysis_id
    svc = FrameScaleService(cfg=cfg_a, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    try:
        src = _create_tiny_video(tmp_path / "tiny.mp4", cfg_a)
        res = svc.add_videos([str(src)])
        vid = res["added"][0]["video_id"]
        before = svc.get_video(vid)
        svc.update_config(
            {
                "prevent_sleep": cfg_b.prevent_sleep,
                "after_complete_action": cfg_b.after_complete_action,
                "language": cfg_b.language,
            }
        )
        after = svc.get_video(vid)
        assert before["config"] == after["config"]
        assert before["revision"] == after["revision"]
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_set_thread_execution_state_platform_and_mock():
    mock_k32 = MagicMock()
    mock_k32.SetThreadExecutionState.return_value = ES_CONTINUOUS
    fake_windll = MagicMock(kernel32=mock_k32)

    with patch.object(service_mod.os, "name", "nt"), patch.object(service_mod.ctypes, "windll", fake_windll, create=True):
        assert set_thread_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) is True
        mock_k32.SetThreadExecutionState.assert_called_once_with(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

    mock_k32.reset_mock()
    with patch.object(service_mod.os, "name", "posix"):
        assert set_thread_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) is False
        mock_k32.SetThreadExecutionState.assert_not_called()


def test_sleep_inhibitor_uses_single_thread():
    calls: list[tuple[int, int]] = []

    def fake_setter(flags: int) -> bool:
        calls.append((threading.get_ident(), flags))
        return True

    inh = _SleepInhibitor(setter=fake_setter)
    assert inh.set_active(True) is True
    assert inh.set_active(True) is True  # 幂等，不重复调用
    assert inh.set_active(False) is False
    inh.close()

    assert len(calls) == 2
    assert calls[0][1] == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    assert calls[1][1] == ES_CONTINUOUS
    assert calls[0][0] == calls[1][0]  # 同一 OS 线程获取与释放


def test_prevent_sleep_lifecycle_with_mock(tmp_path: Path):
    calls: list[int] = []

    def fake_setter(flags: int) -> bool:
        calls.append(flags)
        return True

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        prevent_sleep=False,
    )
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    svc._sleep_inhibitor = _SleepInhibitor(setter=fake_setter)
    try:
        # 1. 默认关闭，即使有 running 任务也不置位
        svc._entries["v1"] = {"video_id": "v1", "name": "v1.mp4", "status": "running", "source_path": "", "meta": {}}
        svc._sync_sleep_inhibition()
        assert calls == []

        # 2. 打开 prevent_sleep -> 立即置位 ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        svc.update_config({"prevent_sleep": True})
        assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

        # 3. 切换为 paused -> 立即释放 ES_CONTINUOUS
        svc._entries["v1"]["status"] = "paused"
        svc._sync_sleep_inhibition()
        assert calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]

        # 4. 恢复为 analyzing -> 重新置位
        svc._entries["v1"]["status"] = "analyzing"
        svc._sync_sleep_inhibition()
        assert calls == [
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
            ES_CONTINUOUS,
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
        ]

        # 5. 用户取消勾选 prevent_sleep -> 立即释放
        svc.update_config({"prevent_sleep": False})
        assert calls[-1] == ES_CONTINUOUS

        # 6. 重新开启并在 running 状态下 shutdown -> 释放
        svc._entries["v1"]["status"] = "running"
        svc.update_config({"prevent_sleep": True})
        assert calls[-1] == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        svc.shutdown(mode="pause", timeout=2.0)
        assert calls[-1] == ES_CONTINUOUS
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_after_complete_triggers_only_on_natural_full_completion(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        workflow_mode="direct_3stage",
        strategy="off",
        after_complete_action="sleep",
        prevent_sleep=True,
    )
    calls: list[int] = []
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    svc._sleep_inhibitor = _SleepInhibitor(setter=lambda f: (calls.append(f), True)[1])
    sub_q = svc.subscribe()
    try:
        src = _create_tiny_video(tmp_path / "done_test.mp4", cfg, frames=6)
        added = svc.add_videos([str(src)])["added"]
        vid = added[0]["video_id"]

        # 空队列/未启动不触发
        with svc._lock:
            assert svc._check_after_complete_locked() is None

        # 自然启动 -> 运行 -> 全部完成，应触发 60 秒倒计时并释放防休眠
        svc.start_queue()
        _wait_for_status(svc, vid, "completed", timeout=20.0)

        events = _drain_events(sub_q)
        ac_events = [e for e in events if e["event"] == "after_complete_countdown"]
        assert len(ac_events) == 1
        data = ac_events[0]["data"]
        assert data["action"] == "sleep"
        assert data["countdown_s"] == 60
        assert isinstance(data["token"], int)
        # 完成时已释放防休眠锁
        if calls:
            assert calls[-1] == ES_CONTINUOUS

        # 倒计时期间新增任务 -> 自动取消倒计时
        src2 = _create_tiny_video(tmp_path / "new_task.mp4", cfg, frames=6)
        svc.add_videos([str(src2)])
        cancel_events = [e for e in _drain_events(sub_q) if e["event"] == "after_complete_cancelled"]
        assert len(cancel_events) == 1
        assert cancel_events[0]["data"]["reason"] == "new_task_added"
    finally:
        svc.unsubscribe(sub_q)
        svc.shutdown(mode="pause", timeout=2.0)


def test_after_complete_does_not_trigger_on_manual_cancel_or_pause(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        after_complete_action="shutdown",
    )
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    sub_q = svc.subscribe()
    try:
        # 场景 1：已有 v1 completed，用户手动取消排队的 v2 -> 即使只剩 completed，也不触发
        svc._entries["v1"] = {
            "video_id": "v1",
            "name": "v1.mp4",
            "status": "completed",
            "source_path": str(tmp_path / "v1.mp4"),
            "meta": {"width": 160, "height": 120, "frames": 10, "fps": "24"},
            "overrides": {},
        }
        svc._entries["v2"] = {
            "video_id": "v2",
            "name": "v2.mp4",
            "status": "queued_exec",
            "source_path": str(tmp_path / "v2.mp4"),
            "meta": {"width": 160, "height": 120, "frames": 10, "fps": "24"},
            "overrides": {},
        }
        svc._had_active_exec = True
        svc.cancel_video("v2")
        events = _drain_events(sub_q)
        assert not any(e["event"] == "after_complete_countdown" for e in events)
        assert svc._had_active_exec is False

        # 场景 2：手动 pause_queue 也不触发
        svc._entries["v3"] = {
            "video_id": "v3",
            "name": "v3.mp4",
            "status": "queued_exec",
            "source_path": str(tmp_path / "v3.mp4"),
            "meta": {"width": 160, "height": 120, "frames": 10, "fps": "24"},
            "overrides": {},
        }
        svc._had_active_exec = True
        svc.pause_queue()
        events = _drain_events(sub_q)
        assert not any(e["event"] == "after_complete_countdown" for e in events)
        assert svc._had_active_exec is False

        # 场景 3：手动 cancel_queue 也不触发
        svc._entries["v3"]["status"] = "queued_exec"
        svc._had_active_exec = True
        svc.cancel_queue()
        events = _drain_events(sub_q)
        assert not any(e["event"] == "after_complete_countdown" for e in events)
    finally:
        svc.unsubscribe(sub_q)
        svc.shutdown(mode="pause", timeout=2.0)


def test_after_complete_execute_and_cancel_api_and_bridge(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        after_complete_action="sleep",
    )
    order: list[str] = []
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    svc._sleep_inhibitor = _SleepInhibitor(setter=lambda f: (order.append(f"es:{f}"), True)[1])
    try:
        client = TestClient(create_app(svc))
        # 先置位防休眠
        svc._sleep_inhibitor.set_active(True)
        order.clear()

        # 模拟触发倒计时后用户取消
        svc._pending_after_complete = {"action": "sleep", "countdown_s": 60, "token": 7}
        rc = client.post("/api/system/after-complete/cancel")
        assert rc.status_code == 200
        assert rc.json()["cancelled"] is True
        # 已取消的 token 不可执行
        re_stale = client.post("/api/system/after-complete/execute", json={"action": "sleep", "token": 7})
        assert re_stale.status_code == 200
        assert re_stale.json()["executed"] is False

        # 正常执行 sleep：先释放防休眠，再调用 SetSuspendState(0, 0, 0)
        svc._pending_after_complete = {"action": "sleep", "countdown_s": 60, "token": 8}

        def fake_power(action: str) -> dict:
            order.append(f"power:{action}")
            return {"ok": True, "action": action, "executed": True}

        with patch.object(service_mod, "perform_system_power_action", side_effect=fake_power):
            res = client.post("/api/system/after-complete/execute", json={"action": "sleep", "token": 8})
            assert res.status_code == 200
            assert res.json()["ok"] is True
            assert res.json()["executed"] is True
        assert order == [f"es:{ES_CONTINUOUS}", "power:sleep"]

        # 桌面桥接 exit 动作
        svc._pending_after_complete = {"action": "exit", "countdown_s": 60, "token": 9}
        bridge = desktop.DesktopBridge(svc)
        with patch.object(bridge, "confirm_exit", return_value=True) as mock_exit:
            res_exit = bridge.execute_after_complete_action("exit", token=9)
            assert res_exit["ok"] is True
            assert res_exit["executed"] is True
            mock_exit.assert_called_once_with("pause")

        # 更改 config 中的 after_complete_action 会自动取消旧倒计时
        svc._pending_after_complete = {"action": "shutdown", "countdown_s": 60, "token": 10}
        svc.update_config({"after_complete_action": "none"})
        assert svc._pending_after_complete is None
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_perform_system_power_action_sleep_and_shutdown_mock():
    mock_powrprof = MagicMock()
    mock_powrprof.SetSuspendState.return_value = 1
    fake_windll = MagicMock(powrprof=mock_powrprof)

    with patch.object(service_mod.os, "name", "nt"), patch.object(service_mod.ctypes, "windll", fake_windll, create=True):
        res_sleep = perform_system_power_action("sleep")
        assert res_sleep == {"ok": True, "action": "sleep", "executed": True}
        mock_powrprof.SetSuspendState.assert_called_once_with(0, 0, 0)

    with patch.object(service_mod.os, "name", "nt"), patch.object(service_mod.subprocess, "Popen") as mock_popen:
        res_shut = perform_system_power_action("shutdown")
        assert res_shut == {"ok": True, "action": "shutdown", "executed": True}
        mock_popen.assert_called_once_with(["shutdown", "/s", "/t", "0"])

    with patch.object(service_mod.os, "name", "posix"):
        assert perform_system_power_action("sleep")["executed"] is False
        assert perform_system_power_action("shutdown")["executed"] is False


def test_frontend_settings_drawer_and_countdown_markup(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "output"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    html = client.get("/").text
    for marker in (
        'id="btnSettings"',
        'id="settingsDrawer"',
        'id="btnCloseSettingsDrawer"',
        'id="settingPreventSleep"',
        'id="settingAfterComplete"',
        'id="settingAfterCompleteHint"',
        'id="settingLanguage"',
        'id="afterCompleteModal"',
        'id="afterCompleteSeconds"',
        'id="btnCancelAfterComplete"',
        "全部完成后将弹出 60 秒倒计时，可随时取消",
    ):
        assert marker in html, marker

    settings_section = html.split('id="settingsDrawer"', 1)[1].split("</aside>", 1)[0]
    assert 'id="settingDeviceLabel" data-i18n="settings.device">处理显卡</span>' in settings_section
    assert 'id="settingAfterCompleteLabel" data-i18n="settings.after_complete">完成后行为</span>' in settings_section
    assert 'id="settingLanguageLabel" data-i18n="settings.language">语言</span>' in settings_section
    for select_id in ("settingDevice", "settingAfterComplete", "settingLanguage"):
        assert f'for="{select_id}"' not in settings_section
        assert f'aria-labelledby="{select_id}Label"' in settings_section
    # 复选框保留 <label for="..."> 整行可点击语义
    assert 'for="settingPreventSleep"' in settings_section

    app_js = client.get("/static/js/app.js").text
    assert "DRAWER_SWITCH_MS" in app_js
    assert "clearDrawerSwitchTimer" in app_js
    assert "after_complete_countdown" in app_js
    assert "after_complete_cancelled" in app_js
    assert "THEME_STORAGE_KEY" in app_js
    assert "initThemeController" in app_js

    api_js = client.get("/static/js/api.js").text
    assert "after_complete_countdown" in api_js
    assert "after_complete_cancelled" in api_js
    assert "executeAfterCompleteAction" in api_js
    assert "setWindowTheme" in api_js
