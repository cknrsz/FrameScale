from __future__ import annotations

import threading
import time
from fractions import Fraction
from pathlib import Path

from fastapi.testclient import TestClient

from framescale import analyzer
from framescale import backend
from framescale import config
from framescale import desktop
from framescale import direct_pipeline
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import command
from framescale.service import FrameScaleService


def _make_video(
    path: Path,
    cfg: config.AppConfig,
    segments: list[tuple[tuple[int, int, int], int]],
    *,
    size: tuple[int, int] = (160, 120),
    fps: int = 24,
) -> Path:
    w, h = size
    cw, ch = w // 2, h // 2
    y_bytes = w * h
    uv_bytes = cw * ch
    raw_frames = b"".join(
        (bytes([y]) * y_bytes + bytes([u]) * uv_bytes + bytes([v]) * uv_bytes) * count
        for (y, u, v), count in segments
    )
    with media.media_pipe(
        [
            *media.ffmpeg_base(cfg),
            *media.raw_args(size, Fraction(fps)),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "0",
            "-preset",
            "ultrafast",
            "-bf",
            "0",
            "-y",
            path,
        ],
        write=True,
    ) as pipe:
        pipe.write(raw_frames)
    return path


def test_static_frontend_served_and_offline_clean(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    r_idx = client.get("/")
    assert r_idx.status_code == 200
    assert "FrameScale" in r_idx.text
    assert 'id="btnThemeToggle"' in r_idx.text
    assert 'id="btnRvThemeToggle"' in r_idx.text
    assert 'document.documentElement.dataset.theme' in r_idx.text
    assert "http://" not in r_idx.text
    assert "https://" not in r_idx.text
    assert "演示控制" not in r_idx.text

    for asset in (
        "/static/styles.css",
        "/static/js/app.js",
        "/static/js/api.js",
        "/static/js/utils.js",
        "/static/js/review.js",
    ):
        r = client.get(asset)
        assert r.status_code == 200, asset
        if asset != "/static/js/app.js":
            assert "localStorage" not in r.text
        assert "演示控制" not in r.text
        assert "cdn." not in r.text.lower()
        assert "fonts.googleapis" not in r.text.lower()

    styles_css = client.get("/static/styles.css").text
    assert ':root[data-theme="light"]' in styles_css
    assert ".toggle-flat" in styles_css
    assert "border-color 0.44s cubic-bezier(0.22, 1, 0.36, 1);" in styles_css
    assert "transition-delay: 0s !important;" in styles_css
    assert "outline-color !important;" in styles_css
    assert "prefers-reduced-motion" in styles_css

    review_js = client.get("/static/js/review.js").text
    assert "getTimelinePalette" in review_js
    assert "framescale:themechange" in review_js


def test_discover_realcugan_models_layout(tmp_path: Path):
    rc_dir = tmp_path / "realcugan"
    se = rc_dir / "models-se"
    pro = rc_dir / "models-pro"
    nose = rc_dir / "models-nose"
    for d in (se, pro, nose):
        d.mkdir(parents=True)
    for stem in ("up2x-conservative", "up2x-no-denoise", "up2x-denoise1x", "up4x-conservative"):
        (se / f"{stem}.param").write_bytes(b"p")
        (se / f"{stem}.bin").write_bytes(b"b")
    # Missing .bin should be ignored
    (se / "up3x-no-denoise.param").write_bytes(b"p")
    (pro / "up2x-no-denoise.param").write_bytes(b"p")
    (pro / "up2x-no-denoise.bin").write_bytes(b"b")
    (nose / "up2x-no-denoise.param").write_bytes(b"p")
    (nose / "up2x-no-denoise.bin").write_bytes(b"b")

    found = backend.discover_realcugan_models(tmp_path)
    assert found["models-se"]["scales"] == [2, 4]
    assert found["models-se"]["noise_by_scale"]["2"] == [-1, 0, 1]
    assert found["models-se"]["noise_by_scale"]["4"] == [-1]
    assert found["models-pro"]["scales"] == [2]
    assert found["models-nose"]["noise_by_scale"]["2"] == [0]


def test_add_videos_with_overrides_and_config_persistence(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    src = _make_video(tmp_path / "ov.mp4", cfg, [((40, 128, 128), 24)])
    bad_ext = tmp_path / "note.txt"
    bad_ext.write_text("not video", encoding="utf-8")

    svc = FrameScaleService(cfg=cfg, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    # Before saving config file
    sc0 = client.get("/api/system/check").json()
    assert sc0["config_exists"] is False
    assert isinstance(sc0["models"], dict)

    # Invalid overrides rejected without polluting queue
    bad_r = client.post(
        "/api/videos",
        json={"paths": [str(src)], "overrides": {"model": "unknown-model"}},
    )
    assert bad_r.status_code in (400, 422)
    assert client.get("/api/videos").json() == []

    # Valid overrides applied atomically, bad file returned in skipped
    r = client.post(
        "/api/videos",
        json={
            "paths": [str(src), str(bad_ext)],
            "overrides": {
                "workflow_mode": "direct_3stage",
                "strategy": "adjacent",
                "strictness": 35,
                "model": "models-pro",
                "noise": 0,
                "scale_mode": "2",
                "encoder_codec": "libx264",
                "crf": 21,
                "preset": "veryfast",
            },
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["added"]) == 1
    assert len(body["skipped"]) == 1
    item = body["added"][0]
    assert item["workflow_mode"] == "direct_3stage"
    # Legacy 'adjacent' auto-migrates to 'reuse'
    assert item["strategy"] == "reuse"
    assert item["strictness"] == 35
    assert item["config"]["model"] == "models-pro"
    assert item["config"]["noise"] == 0
    assert item["effective_scale"] == 2
    assert item["config"]["crf"] == 21
    assert item["config"]["preset"] == "veryfast"

    # PATCH /api/config persists to disk
    pr = client.patch("/api/config", json={"strictness": 30, "model": "models-pro", "workflow_mode": "direct_3stage"})
    assert pr.status_code == 200
    assert cfg_path.is_file()
    reloaded = config.load_app_config(cfg_path)
    assert reloaded.strictness == 30
    assert reloaded.model == "models-pro"
    assert reloaded.workflow_mode == "direct_3stage"
    assert client.get("/api/system/check").json()["config_exists"] is True


def test_two_stage_off_auto_starts_without_deadlock(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src = _make_video(tmp_path / "off_auto.mp4", cfg, [((50, 128, 128), 24)])
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    added = client.post(
        "/api/videos",
        json={"paths": [str(src)], "overrides": {"workflow_mode": "two_stage", "strategy": "off"}},
    ).json()["added"]
    vid = added[0]["video_id"]

    rs = client.post("/api/queue/start")
    assert rs.status_code == 200
    assert rs.json()["started_exec_ids"] == [vid]
    assert rs.json()["started_analyze_ids"] == []

    deadline = time.monotonic() + 30
    st = {}
    while time.monotonic() < deadline:
        st = client.get(f"/api/videos/{vid}/status").json()
        if st["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert st["status"] == "completed", st
    assert Path(st["output_path"]).is_file()


def test_global_pause_cancel_clear_completed_and_reconfigure(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src_done = _make_video(tmp_path / "done.mp4", cfg, [((30, 128, 128), 24)])
    src_q1 = _make_video(tmp_path / "q1.mp4", cfg, [((80, 128, 128), 24), ((180, 90, 180), 24)])
    src_q2 = _make_video(tmp_path / "q2.mp4", cfg, [((120, 128, 128), 24)])

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    # 1. Run done video to completion via direct_3stage
    r1 = client.post(
        "/api/videos",
        json={"paths": [str(src_done)], "overrides": {"workflow_mode": "direct_3stage", "strategy": "off"}},
    ).json()["added"]
    vid_done = r1[0]["video_id"]
    assert client.post(f"/api/videos/{vid_done}/start").status_code == 200
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if client.get(f"/api/videos/{vid_done}/status").json()["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    done_status = client.get(f"/api/videos/{vid_done}/status").json()
    assert done_status["status"] == "completed"
    out_file = Path(done_status["output_path"])
    assert out_file.is_file()

    # 2. Add two queued videos
    added = client.post("/api/videos", json={"paths": [str(src_q1), str(src_q2)]}).json()["added"]
    vid_q1, vid_q2 = added[0]["video_id"], added[1]["video_id"]

    # 3. Single cancel on completed task rejected
    assert client.post(f"/api/videos/{vid_done}/cancel").status_code == 409

    # 4. Global cancel never touches completed task; removes unfinished tasks & cleans task dirs
    rc = client.post("/api/queue/cancel")
    assert rc.status_code == 200
    body = rc.json()
    assert vid_done in body["skipped_completed_ids"]
    assert vid_q1 in body["cancelled_ids"]
    assert vid_q2 in body["cancelled_ids"]
    assert client.get(f"/api/videos/{vid_done}/status").json()["status"] == "completed"
    assert client.get(f"/api/videos/{vid_q1}/status").status_code == 404
    assert client.get(f"/api/videos/{vid_q2}/status").status_code == 404
    assert not svc.storage.task_dir(vid_q1).exists()
    assert not svc.storage.task_dir(vid_q2).exists()

    # 5. Reconfigure completed video resets to queued without deleting source or output
    rp = client.patch(f"/api/videos/{vid_done}/config", json={"strictness": 25})
    assert rp.status_code == 200
    assert rp.json()["status"] == "queued"
    assert rp.json()["output_path"] is None
    assert src_done.is_file()
    assert out_file.is_file()

    # 6. Clear completed removes only completed items and keeps source/output
    assert client.post(f"/api/videos/{vid_done}/start").status_code == 200
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if client.get(f"/api/videos/{vid_done}/status").json()["status"] == "completed":
            break
        time.sleep(0.05)
    out_file_2 = Path(client.get(f"/api/videos/{vid_done}/status").json()["output_path"])
    assert out_file_2.is_file()
    r_clr = client.post("/api/queue/clear-completed")
    assert r_clr.status_code == 200
    assert r_clr.json()["cleared_ids"] == [vid_done]
    remaining_ids = [v["video_id"] for v in client.get("/api/videos").json()]
    assert vid_done not in remaining_ids
    assert vid_q1 not in remaining_ids
    assert vid_q2 not in remaining_ids
    assert src_done.is_file()
    assert out_file.is_file()
    assert out_file_2.is_file()


def test_global_pause_endpoint_pauses_active_analyze(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    src = _make_video(tmp_path / "p.mp4", cfg, [((30, 128, 128), 30), ((180, 90, 180), 30)])
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    vid = client.post("/api/videos", json={"paths": [str(src)]}).json()["added"][0]["video_id"]
    entered = threading.Event()
    release = threading.Event()
    orig_analyze = analyzer.analyze_video

    def _slow(**kwargs):
        kwargs["checkpoint_interval_frames"] = 5
        orig_cb = kwargs.get("on_progress")

        def _cb(done: int, total: int) -> None:
            if orig_cb:
                orig_cb(done, total)
            if done >= 10:
                entered.set()
                release.wait(timeout=5.0)

        kwargs["on_progress"] = _cb
        return orig_analyze(**kwargs)

    monkeypatch.setattr(analyzer, "analyze_video", _slow)
    assert client.post("/api/queue/analyze").status_code == 200
    assert entered.wait(timeout=10.0)
    assert svc.has_active_tasks() is True

    rp = client.post("/api/queue/pause")
    assert rp.status_code == 200
    assert vid in rp.json()["paused_analyze_ids"]
    release.set()

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        st = client.get(f"/api/videos/{vid}/status").json()
        if st["status"] == "paused_analyze":
            break
        time.sleep(0.05)
    assert st["status"] == "paused_analyze"
    assert st["paused_stage"] == "analyze"
    assert st["analysis_resumable"] is True
    assert svc.has_active_tasks() is False


def test_progress_fields_emitted_in_pipelines(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src = _make_video(tmp_path / "prog.mp4", cfg, [((30, 128, 128), 24), ((160, 80, 190), 24)])
    backend_mock = MockUpscaleBackend(cfg)

    direct_events: list[dict] = []
    direct_pipeline.execute_direct(
        src,
        backend_mock,
        video_id="dp",
        reuse_cfg=reuse.ReuseConfig(strategy="reuse", strictness=20),
        scale_override=2,
        cfg=cfg,
        on_progress=direct_events.append,
    )
    assert direct_events
    sample = direct_events[-1]
    for key in ("total_frames", "encode_done", "detect_fps", "infer_fps", "encode_fps", "reuse_rate", "eta_s"):
        assert key in sample, f"direct missing {key}"
    assert any(ev.get("stage") == "muxing" for ev in direct_events)
    assert any(ev.get("stage") == "validating" for ev in direct_events)
    assert any(ev.get("stage") == "publishing" for ev in direct_events)
    for event in direct_events:
        assert event.get("stage") not in {None, "", "probing"}
        assert event.get("phase") not in {None, "", "probing"}
    for stage in ("direct_running", "muxing", "validating", "publishing", "completed"):
        assert any(ev.get("stage") == stage and ev.get("phase") == stage for ev in direct_events)

    # Also verify two_stage progress fields
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    vid = svc.add_videos([str(src)])["added"][0]["video_id"]
    sub_q = svc.subscribe()
    svc.analyze(vid, background=False)
    analyze_events = []
    while not sub_q.empty():
        ev = sub_q.get_nowait()
        if ev["event"] == "analysis_progress":
            analyze_events.append(ev["data"])
    assert analyze_events
    for key in ("done", "total", "decode_fps", "mae_fps", "eta_s"):
        assert key in analyze_events[-1], f"analyze missing {key}"
    for event in analyze_events:
        assert event.get("stage") == "analyzing"
        assert event.get("phase") == "analyzing"

    svc.confirm_video(vid)
    plan = svc.get_plan(vid)
    two_stage_events: list[dict] = []
    pipeline.execute_plan(
        plan,
        backend_mock,
        cfg=cfg,
        on_progress=two_stage_events.append,
    )
    assert two_stage_events
    last_ts = two_stage_events[-1]
    for key in ("total_frames", "encode_done", "infer_done", "infer_total", "infer_fps", "encode_fps", "eta_s"):
        assert key in last_ts, f"two_stage missing {key}"
    for event in two_stage_events:
        assert event.get("stage") not in {None, "", "probing"}
        assert event.get("phase") not in {None, "", "probing"}
    for stage in ("upscaling_encoding", "muxing", "validating", "publishing", "completed"):
        assert any(ev.get("stage") == stage and ev.get("phase") == stage for ev in two_stage_events)


def test_desktop_helpers_and_bridge_close_guard(tmp_path: Path):
    assert desktop.find_free_port() > 0
    file_types = desktop.build_video_file_types()
    assert "*.mp4" in file_types[0]
    assert desktop.extract_dropped_paths(
        {
            "dataTransfer": {
                "files": [
                    {"pywebviewFullPath": r"D:\a.mp4"},
                    {"pywebviewFullPath": r"D:\a.mp4"},
                    {"path": r"D:\b.mkv"},
                    {"name": "no_full_path.mp4"},
                ]
            }
        }
    ) == [r"D:\a.mp4", r"D:\b.mkv"]

    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    shutdown_called = []
    bridge = desktop.DesktopBridge(svc, on_shutdown_request=lambda: shutdown_called.append(True))

    class _FakeWindow:
        def __init__(self):
            self.js_calls = []
            self.destroyed = False

        def evaluate_js(self, code):
            self.js_calls.append(code)

        def destroy(self):
            self.destroyed = True

    win = _FakeWindow()
    bridge.attach_window(win)

    # Simulate active task: closing returns False and invokes in-app prompt
    svc._entries["v1"] = {"video_id": "v1", "status": "running"}
    assert bridge.handle_window_closing() is False
    assert any("__promptExitWithActiveTasks" in c for c in win.js_calls)
    assert not win.destroyed

    # Confirm exit pauses/shuts down cleanly and destroys window
    svc._entries.clear()
    assert bridge.confirm_exit("pause") is True
    assert win.destroyed is True
    assert shutdown_called == [True]


def test_desktop_bridge_window_controls_and_close_guard(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    shutdown_called = []
    bridge = desktop.DesktopBridge(svc, on_shutdown_request=lambda: shutdown_called.append(True))

    class _FakeControlWindow:
        def __init__(self):
            self.js_calls = []
            self.destroyed = False
            self.minimized = 0
            self.maximized = 0
            self.restored = 0

        def evaluate_js(self, code):
            self.js_calls.append(code)

        def minimize(self):
            self.minimized += 1

        def maximize(self):
            self.maximized += 1

        def restore(self):
            self.restored += 1

        def destroy(self):
            self.destroyed = True

    win = _FakeControlWindow()
    bridge.attach_window(win)

    # DWM constants & safe fallback when hwnd is absent
    assert desktop.DWMWA_WINDOW_CORNER_PREFERENCE == 33
    assert desktop.DWMWA_BORDER_COLOR == 34
    assert desktop.DWMWA_BORDER_COLOR_DARK == 0x003B291E
    assert desktop.DWMWA_BORDER_COLOR_LIGHT == 0x00E1D5CB
    assert desktop.apply_win11_dwm_style(None) is False
    assert desktop.apply_win11_dwm_style(None, theme="light") is False
    assert bridge.set_window_theme("light") is True
    assert bridge._theme == "light"
    assert bridge._current_border_color == desktop.DWMWA_BORDER_COLOR_LIGHT
    assert bridge.set_window_theme("dark") is True
    assert bridge._theme == "dark"
    assert bridge._current_border_color == desktop.DWMWA_BORDER_COLOR_DARK
    assert desktop.apply_win11_dwm_border_color(None, desktop.DWMWA_BORDER_COLOR_LIGHT) is False
    # Verify DWM border interpolation matches CSS cubic-bezier(0.22, 1, 0.36, 1)
    assert desktop._cubic_bezier_sample(0.0) == 0.0
    assert desktop._cubic_bezier_sample(1.0) == 1.0
    assert 0.60 < desktop._cubic_bezier_sample(80.0 / 440.0) < 0.70
    assert desktop._interpolate_colorref(desktop.DWMWA_BORDER_COLOR_DARK, desktop.DWMWA_BORDER_COLOR_LIGHT, 0.0) == desktop.DWMWA_BORDER_COLOR_DARK
    assert desktop._interpolate_colorref(desktop.DWMWA_BORDER_COLOR_DARK, desktop.DWMWA_BORDER_COLOR_LIGHT, 1.0) == desktop.DWMWA_BORDER_COLOR_LIGHT
    mid_c = desktop._interpolate_colorref(desktop.DWMWA_BORDER_COLOR_DARK, desktop.DWMWA_BORDER_COLOR_LIGHT, 0.5)
    assert (mid_c & 0xFF) == round(((desktop.DWMWA_BORDER_COLOR_DARK & 0xFF) + (desktop.DWMWA_BORDER_COLOR_LIGHT & 0xFF)) / 2)
    # Private WinDLL instances must not be the shared ctypes.windll singletons
    import ctypes, os
    if os.name == "nt":
        assert desktop._get_private_user32() is not ctypes.windll.user32
        assert desktop._get_private_dwmapi() is not ctypes.windll.dwmapi

    # Minimize / maximize / restore toggle + JS state sync
    assert bridge.is_maximized() is False
    assert bridge.minimize_window() is True
    assert win.minimized == 1

    assert bridge.toggle_maximize_window() is True
    assert win.maximized == 1
    assert bridge.is_maximized() is True
    assert any("__setWindowMaximized(true)" in c for c in win.js_calls)

    assert bridge.toggle_maximize_window() is False
    assert win.restored == 1
    assert bridge.is_maximized() is False
    assert any("__setWindowMaximized(false)" in c for c in win.js_calls)

    # close_window() MUST reuse handle_window_closing() protection when tasks are active
    svc._entries["v1"] = {"video_id": "v1", "status": "running"}
    assert bridge.close_window() is False
    assert any("__promptExitWithActiveTasks" in c for c in win.js_calls)
    assert win.destroyed is False
    assert shutdown_called == []

    # close_window() shuts down and destroys window when no active tasks remain
    svc._entries.clear()
    assert bridge.close_window() is True
    assert win.destroyed is True
    assert shutdown_called == [True]


def test_frameless_topbar_markup_and_log_copy(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    r_idx = client.get("/?desktop=1")
    assert r_idx.status_code == 200
    html = r_idx.text
    for token in (
        'params.get("desktop") === "1"',
        'id="winControls"',
        'id="btnWinMin" tabindex="-1"',
        'id="btnWinMax" tabindex="-1"',
        'id="btnWinClose" tabindex="-1"',
        "pywebview-drag-region",
        'data-window-drag="true"',
        "活动日志",
        "查看日志",
        "清空日志",
    ):
        assert token in html, f"missing {token}"
    assert "活动记录" not in html
    assert "仅记录关键操作与报错 · 完整日志已自动保存" in html

    css = client.get("/static/styles.css").text
    assert "--topbar-h: 50px;" in css
    assert "--bottombar-h: 60px;" in css
    assert "body.is-desktop .win-controls" in css
    assert ".win-btn:focus," in css
    assert ".win-btn:focus-visible {" in css
    assert ".win-btn .win-icon-restore { display: none; }" in css
    assert "body.is-maximized .win-btn .win-icon-max { display: none; }" in css
    assert "body.is-maximized .win-btn .win-icon-restore { display: block; }" in css
    assert "body.is-desktop .activity-drawer" in css
    assert "body.is-desktop::after" in css
    assert "body.is-desktop.window-inactive" in css
    assert "记录" not in css

    app_js = client.get("/static/js/app.js").text
    assert "__setWindowMaximized" in app_js
    assert "pywebviewready" in app_js
    assert "window-inactive" in app_js
    assert "stopInitialAutoFocusGuard" in app_js
    assert "记录" not in app_js

    api_js = client.get("/static/js/api.js").text
    for fn in ("minimizeWindow", "toggleMaximizeWindow", "isMaximized", "closeWindow", "startWindowDrag"):
        assert fn in api_js, f"missing {fn}"

    assert "startWindowDrag" in app_js
    assert 'window.addEventListener("blur", cleanup, true)' not in app_js
    assert 'window.addEventListener("blur", cleanup);' in app_js
    assert 'window.removeEventListener("blur", cleanup);' in app_js


def test_frozen_path_resolution(tmp_path: Path, monkeypatch):
    import sys

    # Source mode
    monkeypatch.delenv("FRAMESCALE_APP_ROOT", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    expected_repo = Path(config.__file__).resolve().parents[2]
    assert config.resolve_bundle_root() == expected_repo
    assert config.resolve_app_root() == expected_repo

    # Frozen under <repo>/dist/<app>/FrameScale.exe
    fake_repo = tmp_path / "repo"
    fake_pkg = fake_repo / "src" / "framescale"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "desktop.py").write_text("", encoding="utf-8")
    (fake_pkg / "config.py").write_text("", encoding="utf-8")
    fake_dist_app = fake_repo / "dist" / "FrameScale"
    fake_dist_app.mkdir(parents=True)
    fake_meipass = fake_dist_app / "_internal"
    fake_meipass.mkdir()

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_dist_app / "FrameScale.exe"))
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)
    assert config.resolve_bundle_root() == fake_meipass.resolve()
    assert config.resolve_app_root() == fake_repo.resolve()

    # Frozen portable directory (no repo markers next to parent of dist)
    portable_dir = tmp_path / "portable" / "FrameScale"
    portable_dir.mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(portable_dir / "FrameScale.exe"))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert config.resolve_bundle_root() == portable_dir.resolve()
    assert config.resolve_app_root() == portable_dir.resolve()

    # Explicit FRAMESCALE_APP_ROOT env override
    custom_root = tmp_path / "custom_root"
    monkeypatch.setenv("FRAMESCALE_APP_ROOT", str(custom_root))
    assert config.resolve_app_root() == custom_root.resolve()


def test_desktop_run_self_test(tmp_path: Path):
    import json

    report_path = tmp_path / "selftest_report.json"
    report = desktop.run_self_test(report_path=report_path)
    assert report["ok"] is True, report.get("error")
    assert report_path.is_file()
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    checked_paths = {item["path"]: item["status"] for item in saved["checked_urls"]}
    for expected in (
        "/",
        "/static/styles.css",
        "/static/js/app.js",
        "/static/js/api.js",
        "/static/js/utils.js",
        "/static/js/review.js",
        "/api/config",
        "/api/videos",
    ):
        assert checked_paths.get(expected) == 200, (expected, checked_paths)


def test_filter_dropped_paths_and_folder_rules(tmp_path: Path):
    import os

    # Supported video extensions (mixed case)
    v_mp4 = tmp_path / "ep01.mp4"
    v_mkv = tmp_path / "ep02.MKV"
    v_mov = tmp_path / "clip.Mov"
    v_ts = tmp_path / "rec.TS"
    for f in (v_mp4, v_mkv, v_mov, v_ts):
        f.write_bytes(b"0")

    # Unsupported files
    f_srt = tmp_path / "ep01.srt"
    f_ass = tmp_path / "ep01.ass"
    f_txt = tmp_path / "readme.txt"
    f_gif = tmp_path / "anim.gif"
    f_noext = tmp_path / "LICENSE"
    for f in (f_srt, f_ass, f_txt, f_gif, f_noext):
        f.write_text("x", encoding="utf-8")

    # Supported image extension
    f_png = tmp_path / "cover.png"
    f_png.write_bytes(b"png")

    # Empty folder
    dir_empty = tmp_path / "empty_dir"
    dir_empty.mkdir()

    # Folder with only non-video files
    dir_subs = tmp_path / "subs_only"
    dir_subs.mkdir()
    (dir_subs / "a.srt").write_text("sub", encoding="utf-8")
    (dir_subs / "b.txt").write_text("txt", encoding="utf-8")

    # Folder with videos ONLY in nested subdirectory (matches recursive=False)
    dir_nested = tmp_path / "nested_only"
    (dir_nested / "inner").mkdir(parents=True)
    (dir_nested / "inner" / "deep.mp4").write_bytes(b"0")

    # Folder with top-level supported videos (+ non-video files)
    dir_valid = tmp_path / "valid_batch"
    dir_valid.mkdir()
    (dir_valid / "01.mp4").write_bytes(b"0")
    (dir_valid / "02.webm").write_bytes(b"0")
    (dir_valid / "01.srt").write_text("sub", encoding="utf-8")

    # Directory whose name ends with .srt should still be checked as a directory
    dir_named_srt = tmp_path / "folder.srt"
    dir_named_srt.mkdir()
    (dir_named_srt / "real.avi").write_bytes(b"0")

    missing = tmp_path / "missing.mp4"

    # 1. Pure unsupported drop
    res_bad = desktop.filter_dropped_paths([str(f_srt), str(f_ass), str(dir_empty), str(dir_subs), str(dir_nested), str(missing)])
    assert res_bad["paths"] == []
    assert res_bad["video_count"] == 0
    assert res_bad["folder_count"] == 0
    assert res_bad["folder_video_count"] == 0
    assert res_bad["total_video_count"] == 0
    assert len(res_bad["ignored"]) == 6
    reasons = {item["name"]: item["reason"] for item in res_bad["ignored"]}
    assert ".srt" in reasons["ep01.srt"]
    assert ".ass" in reasons["ep01.ass"]
    assert "未找到受支持的视频" in reasons["empty_dir"]
    assert "未找到受支持的视频" in reasons["subs_only"]
    assert "未找到受支持的视频" in reasons["nested_only"]
    assert "不存在" in reasons["missing.mp4"]

    # 2. Mixed drop + duplicate normalization
    raw_dup = str(v_mp4).upper() if os.name == "nt" else str(v_mp4)
    res_mixed = desktop.filter_dropped_paths(
        [
            str(v_mp4),
            raw_dup,
            str(v_mkv),
            str(v_mov),
            str(v_ts),
            str(f_srt),
            str(f_txt),
            str(f_gif),
            str(f_png),
            str(f_noext),
            str(dir_valid),
            str(dir_named_srt),
            str(dir_empty),
        ]
    )
    assert res_mixed["paths"] == [str(v_mp4), str(v_mkv), str(v_mov), str(v_ts), str(f_png), str(dir_valid), str(dir_named_srt)]
    assert res_mixed["video_count"] == 4
    assert res_mixed["image_count"] == 1
    assert res_mixed["folder_count"] == 2
    assert res_mixed["folder_video_count"] == 3
    assert res_mixed["total_video_count"] == 8
    assert [item["name"] for item in res_mixed["ignored"]] == ["ep01.srt", "readme.txt", "anim.gif", "LICENSE", "empty_dir"]


def test_bind_native_drop_only_binds_drop_and_filters_payload(tmp_path: Path):
    import json

    class _FakeEventSlot:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

    class _FakeEvents:
        def __init__(self):
            self.dragenter = _FakeEventSlot()
            self.dragover = _FakeEventSlot()
            self.dragleave = _FakeEventSlot()
            self.drop = _FakeEventSlot()

    class _FakeWindow:
        def __init__(self):
            self.events_obj = _FakeEvents()
            self.dom = type("Dom", (), {"document": type("Doc", (), {"events": self.events_obj})()})()
            self.js_calls = []

        def evaluate_js(self, script: str):
            self.js_calls.append(script)

    win = _FakeWindow()
    desktop._bind_native_drop(win)

    # Zero high-frequency drag handlers bound to Python
    assert win.events_obj.dragenter.handlers == []
    assert win.events_obj.dragover.handlers == []
    assert win.events_obj.dragleave.handlers == []
    assert len(win.events_obj.drop.handlers) == 1

    drop_handler = win.events_obj.drop.handlers[0]
    assert drop_handler.prevent_default is True
    assert drop_handler.stop_propagation is False

    # Empty files drop -> no evaluate_js call
    drop_handler.callback({"dataTransfer": {"files": []}})
    assert win.js_calls == []

    # Mixed drop -> filters and dispatches structured payload
    good = tmp_path / "ok.mp4"
    bad = tmp_path / "sub.srt"
    good.write_bytes(b"0")
    bad.write_text("sub", encoding="utf-8")
    drop_handler.callback(
        {
            "dataTransfer": {
                "files": [
                    {"pywebviewFullPath": str(good)},
                    {"pywebviewFullPath": str(bad)},
                ]
            }
        }
    )
    assert len(win.js_calls) == 1
    call = win.js_calls[0]
    assert "__handleNativeDrop" in call
    assert "__setDropActive" not in call
    prefix = "window.__handleNativeDrop && window.__handleNativeDrop("
    assert call.startswith(prefix) and call.endswith(")")
    payload = json.loads(call[len(prefix) : -1])
    assert payload["paths"] == [str(good)]
    assert payload["video_count"] == 1
    assert payload["folder_count"] == 0
    assert [x["name"] for x in payload["ignored"]] == ["sub.srt"]

    # Pure .srt drop -> still dispatches so frontend shows unsupported toast (and never opens modal)
    drop_handler.callback({"dataTransfer": {"files": [{"pywebviewFullPath": str(bad)}]}})
    assert len(win.js_calls) == 2
    payload_bad = json.loads(win.js_calls[1][len(prefix) : -1])
    assert payload_bad["paths"] == []
    assert [x["name"] for x in payload_bad["ignored"]] == ["sub.srt"]


def test_frontend_drop_watchdog_and_overlay_css(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    app_js = client.get("/static/js/app.js").text
    assert "pendingDragDepth" not in app_js
    assert "__setDropActive" not in app_js
    assert "DRAG_WATCHDOG_MS" in app_js
    assert "canAcceptFileDrop" in app_js
    assert "quickScanModal" not in app_js
    assert ".modal-backdrop.open" in app_js
    assert 't("toast.drop_already_in_queue")' in app_js
    zh_locale = client.get("/static/locales/zh-CN.json").json()
    assert zh_locale["toast.drop_already_in_queue"] == "所选文件已在队列中"
    assert "formatAddSelectionSummary" in app_js

    css = client.get("/static/styles.css").text
    start = css.index(".drop-overlay {")
    end = css.index(".drop-box {")
    overlay_block = css[start:end]
    assert "backdrop-filter" not in overlay_block
    assert "opacity: 0;" in overlay_block
    assert "visibility: hidden;" in overlay_block
    assert "display: none;" not in overlay_block

    # Modal keeps topbar draggable & does not close on backdrop click
    mb_start = css.index(".modal-backdrop {")
    mb_end = css.index(".modal-backdrop.open")
    modal_backdrop_block = css[mb_start:mb_end]
    assert "top: var(--topbar-h);" in modal_backdrop_block
    assert "inset: 0;" not in modal_backdrop_block
    assert "body.modal-open .topbar-actions" in css
    assert "syncModalOpenState" in app_js
    assert 'querySelectorAll(".modal-backdrop").forEach' not in app_js


def test_desktop_review_window_bridge_and_frontend_fixes(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    # 1. ReviewWindowBridge intercepts closing until force_close_window is called
    closed_ids: list[str] = []

    class _FakeWin:
        def __init__(self):
            self.js_calls = []
            self.destroyed = False
            self.maximized = False
            self.shown = False

        def evaluate_js(self, js: str):
            self.js_calls.append(js)

        def destroy(self):
            self.destroyed = True

        def maximize(self):
            self.maximized = True

        def show(self):
            self.shown = True

    rbridge = desktop.ReviewWindowBridge("vid-123", on_closed=closed_ids.append)
    fake_win = _FakeWin()
    rbridge.attach_window(fake_win)
    assert rbridge.handle_window_closing() is False
    assert any("__requestReviewClose" in c for c in fake_win.js_calls)
    assert rbridge.force_close_window() is True
    assert fake_win.destroyed is True
    assert closed_ids == ["vid-123"]
    assert rbridge.handle_window_closing() is True

    # 2. start_window_resize rejects invalid edge / missing window gracefully
    assert rbridge.start_window_resize("invalid") is False
    assert desktop.DesktopBridge(svc).start_window_resize("se") is False

    # 3. DesktopBridge.open_review_window uses valid URL & auto-maximizes on shown
    bridge = desktop.DesktopBridge(svc, base_url="http://127.0.0.1:9999")
    created_windows = []

    class _FakeEvent:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

    class _FakeCreatedWin(_FakeWin):
        def __init__(self, title, **kwargs):
            super().__init__()
            self.title = title
            self.kwargs = kwargs
            self.events = type(
                "Events",
                (),
                {
                    "shown": _FakeEvent(),
                    "loaded": _FakeEvent(),
                    "maximized": _FakeEvent(),
                    "restored": _FakeEvent(),
                    "resized": _FakeEvent(),
                    "closing": _FakeEvent(),
                    "closed": _FakeEvent(),
                },
            )()

    import webview
    orig_create = webview.create_window
    try:
        webview.create_window = lambda title, **kw: (created_windows.append(_FakeCreatedWin(title, **kw)) or created_windows[-1])
        assert bridge.open_review_window("vid-abc", "demo.mp4") is True
        assert len(created_windows) == 1
        win_obj = created_windows[0]
        assert "view=review" in win_obj.kwargs["url"]
        assert "video_id=vid-abc" in win_obj.kwargs["url"]
        assert win_obj.kwargs["resizable"] is True
        # Fire shown -> should auto-maximize
        for fn in win_obj.events.shown.handlers:
            fn()
        assert win_obj.maximized is True
        # Calling again focuses existing window instead of creating duplicate
        assert bridge.open_review_window("vid-abc", "demo.mp4") is True
        assert len(created_windows) == 1
        # Close all cleans up
        bridge._close_all_review_windows()
        assert win_obj.destroyed is True
    finally:
        webview.create_window = orig_create

    # 4. Frontend markup/CSS/JS sanity checks for review workbench fixes
    html = client.get("/").text
    assert 'id="winResizeHandles"' in html
    assert 'id="reviewCancelModal"' in html
    assert 'id="btnSaveOnlyCloseReview"' in html
    assert 'id="btnSaveAndCloseReview"' in html
    assert 'id="btnConfirmReviewCancel"' not in html
    assert "保存并关闭" in html
    assert "保存并开始超分" in html
    assert "开始超分" in html
    assert "完成复查" not in html
    assert "← 返回队列" not in html
    assert "is-review-window" in html

    review_section = html.split('id="reviewView"', 1)[1].split('id="dropOverlay"', 1)[0]
    assert 'id="btnBackQueue"' not in review_section
    assert 'id="rvBtnThresholdHelp"' in review_section
    assert 'aria-controls="thresholdHelpModal"' in review_section
    assert "复用帧统计" in review_section
    assert "实时复用统计" not in review_section
    for removed in (
        "rvFrameNote",
        "rv-rule-note",
        "rv-threshold-box",
        "rv-yscale-group",
        "rvStatInferNum",
        "tick-default-k-rv",
        "data-ymult=",
    ):
        assert removed not in review_section, f"unexpected {removed} in reviewView"

    app_js_review = client.get("/static/js/app.js").text
    assert 'el("rvBtnThresholdHelp")?.addEventListener("click"' in app_js_review
    assert 'data-action="pause-one"' in app_js_review
    assert "api.pauseVideo(id)" in app_js_review
    api_js = client.get("/static/js/api.js").text
    assert "pauseVideo:" in api_js

    css = client.get("/static/styles.css").text
    assert "calc(100vh - 368px)" not in css
    assert "calc(100vh - 210px)" not in css
    assert "calc(100vh - 220px)" not in css
    for selector in (".rv-canvas-box.is-rep {", ".rv-canvas-box.is-compare-rep {"):
        s = css.index(selector)
        block = css[s : css.index("}", s)]
        assert "0 0 0 2px" not in block, (selector, block)
    assert ".win-resize-handle" in css
    assert "body.is-review-window .review-view" in css

    review_js = client.get("/static/js/review.js").text
    assert "fitMainCanvas" in review_js
    assert "hasUnsavedChanges" in review_js
    assert "saveChangesAndClose" in review_js
    assert "revertChangesAndClose" not in review_js
    assert "requestCancelOrClose" in review_js
    assert "confirmAndClose" in review_js
    assert 'text.textContent = t("review.btn_start");' in review_js
    assert "完成复查" not in review_js
    assert "formatCompactNum" in review_js


def test_edit_preset_frontend_merges_saved_config_into_queue_item(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    app_js = client.get("/static/js/app.js").text
    utils_js = client.get("/static/js/utils.js").text
    assert "applyVideoConfigPatch" in app_js
    assert "const synced = applyVideoConfigPatch(updated, overrides);" in app_js
    assert "upsertVideo(synced);" in app_js
    assert "renderQueue();" in app_js
    assert "export function applyVideoConfigPatch(video, patch = {})" in utils_js
    assert "config: nextConfig" in utils_js


def test_preset_modal_layout_and_defaults(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    assert cfg.scale_mode == "2"
    assert cfg.output_format == "mp4"
    assert cfg.nvenc_preset == "p7"
    assert config.NVENC_PRESET == "p7"

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    index_html = client.get("/").text
    preset_section = index_html.split('id="presetModal"', 1)[1].split('id="cancelModal"', 1)[0]
    slider_section = preset_section.split('id="sliderPanel"', 1)[1].split('id="advBox"', 1)[0]

    assert 'id="optModelLabel" data-i18n="preset.model">模型</span>' in preset_section
    assert 'id="optScaleLabel" data-i18n="preset.scale">放大倍率</span>' in preset_section
    assert 'id="optNoiseLabel" data-i18n="preset.noise">降噪等级</span>' in preset_section
    assert 'id="optFormatLabel" data-i18n="preset.video_format">视频格式</span>' in preset_section
    assert 'id="optCodecLabel" data-i18n="preset.encoder">编码器</span>' in preset_section
    assert 'id="optPresetLabel" data-i18n="preset.encoding_preset">编码预设</span>' in preset_section
    for select_id in ("optModel", "optScale", "optNoise", "optFormat", "optCodec", "optPreset"):
        assert f'for="{select_id}"' not in preset_section
        assert f'aria-labelledby="{select_id}Label"' in preset_section
    adv_section = preset_section.split('id="advBox"', 1)[1].split("</details>", 1)[0]
    assert '<summary data-i18n="preset.encoding_settings">编码设置</summary>' in adv_section
    assert "高级 / 编码设置" not in adv_section
    assert 'class="form-grid-2"' in adv_section
    pos_format = adv_section.index('id="optFormat"')
    pos_codec = adv_section.index('id="optCodec"')
    pos_quality = adv_section.index('id="optQuality"')
    pos_preset = adv_section.index('id="optPreset"')
    assert pos_format < pos_codec < pos_quality < pos_preset
    for fmt in ("mp4", "mkv", "mov", "m4v"):
        assert f'<option value="{fmt}">' in adv_section
    assert adv_section.split('id="optFormat"', 1)[1].split("</select>", 1)[0].index('value="mp4"') < adv_section.split('id="optFormat"', 1)[1].split("</select>", 1)[0].index('value="mkv"')
    assert 'id="presetFilesHint"' in preset_section
    assert 'id="presetEditScopeBar"' in preset_section
    assert 'id="btnResetVideoPreset"' in preset_section
    assert 'id="btnBackToSharedPreset"' in preset_section
    assert "Real-CUGAN 模型" not in preset_section
    assert "modelAvailHint" not in preset_section
    assert "slider-preview-box" not in preset_section
    assert "thresholdPreview" not in preset_section
    assert "(主阈值 S)" not in preset_section
    assert "(k)" not in preset_section
    assert "直跑三异步" not in preset_section
    assert "skipReviewDesc" not in preset_section
    assert 'id="skipReviewRow"' in slider_section
    assert 'id="btnThresholdHelp"' in slider_section
    assert 'id="btnSkipReviewHelp"' in slider_section
    assert 'id="thresholdHelpPanel"' not in preset_section

    th_modal = index_html.split('id="thresholdHelpModal"', 1)[1].split('id="skipReviewHelpModal"', 1)[0]
    assert "视频压缩自带细微噪点" in th_modal
    assert "宽松度（主阈值）" in th_modal
    assert "设为 0 则仅与上一帧完全相同时才会被复用" in th_modal
    assert "上下帧系数" in th_modal
    assert "设为 1 则相当于不启用上下帧判断" in th_modal

    skip_modal = index_html.split('id="skipReviewHelpModal"', 1)[1].split('id="cancelModal"', 1)[0]
    assert "若已确认在当前系数下，所有具有真实变化的帧均不会被跳过，则建议勾选；此时逐帧判重、超分以及编码将同步进行，以进一步节省时间。" in skip_modal

    app_js = client.get("/static/js/app.js").text
    utils_js = client.get("/static/js/utils.js").text
    assert 'openModal("thresholdHelpModal")' in app_js
    assert 'openModal("skipReviewHelpModal")' in app_js
    assert "当前可用降噪" not in app_js
    assert "自动 (&lt;540p" not in app_js
    assert "normalizeOutputFormat" in utils_js
    assert "optFormat" in app_js
    styles_css = client.get("/static/styles.css").text
    assert ".form-grid-2" in styles_css
    assert "modelLabel(" in app_js
    assert "normalizeScaleMode(" in app_js
    assert '"p6"' not in app_js
    assert "return `${prefix} · ${shortName}`;" in utils_js
    assert "return String(Number(n));" in utils_js


def test_output_format_config_and_remux(tmp_path: Path):
    import pytest

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    assert cfg.output_format == "mp4"
    with pytest.raises(ValueError, match="不支持的输出视频格式"):
        config.AppConfig(
            data_dir=str(tmp_path / "data2"),
            output_dir=str(tmp_path / "out2"),
            output_format="avi",
        )

    assert media.output_paths(tmp_path / "clip.mkv", tmp_path / "out", 2, output_format="mp4")[0].name == "clip_x2.mp4"
    assert media.output_paths(tmp_path / "clip.mp4", tmp_path / "out", 2, output_format="mov")[0].name == "clip_x2.mov"
    assert media.output_paths(tmp_path / "clip.mp4", tmp_path / "out", 2, output_format="m4v")[0].name == "clip_x2.m4v"
    assert media.output_paths(tmp_path / "clip.mp4", tmp_path / "out", 2, output_format="mkv")[0].name == "clip_x2.mkv"

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    assert client.get("/api/config").json()["output_format"] == "mp4"
    assert client.patch("/api/config", json={"output_format": "avi"}).status_code == 422
    patched = client.patch("/api/config", json={"output_format": "mkv"})
    assert patched.status_code == 200
    assert patched.json()["output_format"] == "mkv"

    # Cross-container mux + verify_mux with AAC audio and metadata tag
    for src_ext, dst_ext in [(".mp4", ".mkv"), (".mp4", ".mov"), (".mp4", ".m4v"), (".mkv", ".mp4")]:
        src = tmp_path / f"src_{src_ext[1:]}_{dst_ext[1:]}{src_ext}"
        media.command([
            *media.ffmpeg_base(cfg),
            "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=1",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            "-metadata", "title=fmt_test",
            src,
        ])
        m = media.inspect_source(src, scale_override=2, cfg=cfg)
        out = tmp_path / f"dst_{src_ext[1:]}_{dst_ext[1:]}{dst_ext}"
        media.mux_video(src, ["-i", src], out, m, cfg=cfg)
        info = media.describe(out, cfg=cfg)
        media.verify_mux(src, out, m, info, cfg=cfg)

    # Confirm direct_3stage pipeline outputs the selected per-video format
    src_direct = tmp_path / "direct_src.mp4"
    media.command([
        *media.ffmpeg_base(cfg),
        "-f", "lavfi", "-i", "color=c=green:s=64x64:r=24:d=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        src_direct,
    ])
    res_add = client.post(
        "/api/videos",
        json={
            "paths": [str(src_direct)],
            "overrides": {
                "workflow_mode": "direct_3stage",
                "strategy": "off",
                "output_format": "mov",
                "encoder_codec": "libx264",
                "preset": "ultrafast",
            },
        },
    )
    assert res_add.status_code == 200
    added_vid = res_add.json()["added"][0]["video_id"]
    assert res_add.json()["added"][0]["config"]["output_format"] == "mov"
    assert client.post(f"/api/videos/{added_vid}/start").status_code == 200
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        st = client.get(f"/api/videos/{added_vid}/status").json()
        if st["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert st["status"] == "completed", st
    assert Path(st["output_path"]).suffix.lower() == ".mov"


def test_completed_tasks_hidden_on_service_restart(tmp_path: Path):
    import json

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src_done = _make_video(tmp_path / "done_restart.mp4", cfg, [((30, 128, 128), 24)])
    src_keep = _make_video(tmp_path / "keep_restart.mp4", cfg, [((90, 128, 128), 24)])

    svc1 = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client1 = TestClient(create_app(svc1))
    added = client1.post(
        "/api/videos",
        json={"paths": [str(src_done), str(src_keep)], "overrides": {"workflow_mode": "direct_3stage", "strategy": "off"}},
    ).json()["added"]
    vid_done, vid_keep = added[0]["video_id"], added[1]["video_id"]

    assert client1.post(f"/api/videos/{vid_done}/start").status_code == 200
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        st = client1.get(f"/api/videos/{vid_done}/status").json()
        if st["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert st["status"] == "completed"
    out_file = Path(st["output_path"])
    assert out_file.is_file()
    assert svc1.storage.task_dir(vid_done).exists()

    # 重新实例化服务（模拟再次打开 exe）
    svc2 = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    remaining_ids = [v["video_id"] for v in svc2.list_videos()]
    assert vid_done not in remaining_ids
    assert vid_keep in remaining_ids
    assert not svc2.storage.task_dir(vid_done).exists()
    # queue.json 已同步移除已完成条目
    saved_items = json.loads((cfg.data_path / "queue.json").read_text(encoding="utf-8"))["items"]
    assert all(item["video_id"] != vid_done for item in saved_items)
    # 严禁删除用户原片与成片
    assert src_done.is_file()
    assert out_file.is_file()


def test_frontend_auto_start_reprocess_and_no_log_dot(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    index_html = client.get("/").text
    styles_css = client.get("/static/styles.css").text
    app_js = client.get("/static/js/app.js").text
    review_js = client.get("/static/js/review.js").text

    # 1. 日志按钮无未读亮点
    assert "logsUnreadDot" not in index_html
    assert "logs-unread-dot" not in styles_css
    assert "updateUnreadDot" not in app_js

    # 2. 重配已改名为重新处理
    import json

    zh_locale = client.get("/static/locales/zh-CN.json").json()
    assert "重配" not in app_js
    assert "重配" not in json.dumps(zh_locale, ensure_ascii=False)
    assert zh_locale["actions.rerun"] == "重新处理"
    assert 't("actions.rerun")' in app_js

    # 3. 已移除开始批处理按钮，保留暂停任务的继续入口
    assert "btnGlobalMain" not in index_html
    assert "开始批处理" not in index_html
    assert "开始批处理" not in app_js
    assert "开始批处理" not in review_js
    assert 'id="btnGlobalResume"' in index_html
    assert 'data-action="resume-one"' in app_js

    # 4. 自动启动与复查开始超分逻辑存在
    assert "async function autoStartVideo(" in app_js
    assert "await autoStartVideo(" in app_js
    assert "await api.startVideo(v.video_id);" in review_js
    assert 't("toast.review_started_upscale")' in review_js
    assert zh_locale["toast.review_started_upscale"] == "已开始超分"


def test_cancel_queue_atomic_prevents_queued_race_and_emits_batch_event(tmp_path: Path, monkeypatch):
    import json
    import queue as py_queue
    from framescale.common import CancelledError

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src_done = _make_video(tmp_path / "done_atomic.mp4", cfg, [((30, 128, 128), 24)])
    src_run = _make_video(tmp_path / "run_atomic.mp4", cfg, [((60, 128, 128), 24)])
    src_q1 = _make_video(tmp_path / "q1_atomic.mp4", cfg, [((90, 128, 128), 24)])
    src_q2 = _make_video(tmp_path / "q2_atomic.mp4", cfg, [((120, 128, 128), 24)])
    src_a1 = _make_video(tmp_path / "a1_atomic.mp4", cfg, [((150, 128, 128), 24), ((200, 90, 180), 24)])
    src_a2 = _make_video(tmp_path / "a2_atomic.mp4", cfg, [((170, 128, 128), 24), ((210, 80, 170), 24)])

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    # 1. 先跑完一个 direct_3stage 任务作为已完成保护对象
    vid_done = client.post(
        "/api/videos",
        json={"paths": [str(src_done)], "overrides": {"workflow_mode": "direct_3stage", "strategy": "off"}},
    ).json()["added"][0]["video_id"]
    assert client.post(f"/api/videos/{vid_done}/start").status_code == 200
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        st_done = client.get(f"/api/videos/{vid_done}/status").json()
        if st_done["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert st_done["status"] == "completed"
    out_done = Path(st_done["output_path"])
    assert out_done.is_file()

    # 2. 添加 3 个执行任务（首个 running，后两个排队且未探测）与 2 个预分析任务（首个 analyzing，后一个排队且未探测）
    added_exec = client.post(
        "/api/videos",
        json={
            "paths": [str(src_run), str(src_q1), str(src_q2)],
            "overrides": {"workflow_mode": "direct_3stage", "strategy": "off"},
        },
    ).json()["added"]
    vid_run, vid_q1, vid_q2 = [item["video_id"] for item in added_exec]

    added_an = client.post(
        "/api/videos",
        json={
            "paths": [str(src_a1), str(src_a2)],
            "overrides": {"workflow_mode": "two_stage", "strategy": "reuse"},
        },
    ).json()["added"]
    vid_a1, vid_a2 = [item["video_id"] for item in added_an]

    # 控制首个 exec 和首个 analyze 保持活跃，直到 cancel_event 被置位
    exec_entered = threading.Event()
    analyze_entered = threading.Event()
    raced_ids: list[str] = []
    orig_ensure_probed = svc._ensure_probed

    def _spy_ensure_probed(video_id: str, *, emit_progress: bool = True, **kwargs):
        if video_id in {vid_q1, vid_q2, vid_a2}:
            raced_ids.append(video_id)
        return orig_ensure_probed(video_id, emit_progress=emit_progress, **kwargs)

    def _controlled_execute_direct(source_path, backend_obj, **kwargs):
        vid = kwargs["video_id"]
        if vid in {vid_q1, vid_q2}:
            raced_ids.append(vid)
        cancel_ev = kwargs["cancel_event"]
        if vid == vid_run:
            exec_entered.set()
            cancel_ev.wait(timeout=10.0)
            raise CancelledError("test cancelled exec")
        raise AssertionError(f"排队任务不应被拉起执行: {vid}")

    def _controlled_analyze_video(**kwargs):
        vid = kwargs["video_id"]
        if vid == vid_a2:
            raced_ids.append(vid)
        cancel_ev = kwargs["cancel_event"]
        if vid == vid_a1:
            analyze_entered.set()
            cancel_ev.wait(timeout=10.0)
            raise CancelledError("test cancelled analyze")
        raise AssertionError(f"排队任务不应被拉起分析: {vid}")

    monkeypatch.setattr(svc, "_ensure_probed", _spy_ensure_probed)
    monkeypatch.setattr(direct_pipeline, "execute_direct", _controlled_execute_direct)
    monkeypatch.setattr(analyzer, "analyze_video", _controlled_analyze_video)

    # 先让 queued 任务保持 probed=False，以便若被抢跑立即暴露 probing 行为
    with svc._lock:
        for vid in (vid_run, vid_q1, vid_q2, vid_a1, vid_a2):
            svc._entries[vid]["probed"] = False

    sub = svc.subscribe()
    try:
        r_start = client.post("/api/queue/start")
        assert r_start.status_code == 200
        assert exec_entered.wait(timeout=10.0)
        assert analyze_entered.wait(timeout=10.0)

        # 清空启动阶段事件，仅检验 cancel_queue 触发及之后的事件序列
        while True:
            try:
                sub.get_nowait()
            except py_queue.Empty:
                break

        rc = client.post("/api/queue/cancel")
        assert rc.status_code == 200
        body = rc.json()
        expected_cancelled = {vid_run, vid_q1, vid_q2, vid_a1, vid_a2}
        assert set(body["cancelled_ids"]) == expected_cancelled
        assert body["skipped_completed_ids"] == [vid_done]

        # 等待一小段时间确认后台 Worker 不会在取消后抢跑拉起排队任务
        time.sleep(0.25)

        events: list[tuple[str, dict]] = []
        while True:
            try:
                ev = sub.get_nowait()
                events.append((ev["event"], ev["data"]))
            except py_queue.Empty:
                break
    finally:
        svc.unsubscribe(sub)

    assert raced_ids == []
    assert not [e for e in events if e[0] == "video_removed"]
    batch_events = [data for name, data in events if name == "queue_cancelled"]
    assert len(batch_events) == 1
    assert set(batch_events[0]["cancelled_ids"]) == expected_cancelled
    assert batch_events[0]["skipped_completed_ids"] == [vid_done]

    for name, data in events:
        if name in {"execution_started", "analysis_started"}:
            assert data.get("video_id") not in {vid_q1, vid_q2, vid_a2}
        if name == "video_updated" and (data.get("progress") or {}).get("stage") == "probing":
            assert data.get("video_id") not in {vid_q1, vid_q2, vid_a2}
        assert name not in {"execution_cancelled", "analysis_cancelled"}

    # 待处理队列与事件字典均已清空，无泄漏
    with svc._lock:
        assert not any(e["status"] == "queued_exec" for e in svc._entries.values())
        assert not any(e["status"] == "queued_analyze" for e in svc._entries.values())
        assert not svc._exec_cancel_events
        assert not svc._exec_pause_events
        assert not svc._exec_discard_checkpoint
        assert not svc._exec_done_events
        assert not svc._exec_preempt_ids
        assert not svc._exec_user_pause_ids
        assert not svc._analyze_cancel_events
        assert not svc._analyze_pause_events
        assert not svc._analyze_discard_checkpoint
        assert not svc._analyze_done_events
        assert not svc._analyze_preempt_ids
        assert not svc._analyze_user_pause_ids

    # 所有未完成任务临时目录已清理，已完成任务与原片/成片完好无损
    for vid in expected_cancelled:
        assert not svc.storage.task_dir(vid).exists()
        assert client.get(f"/api/videos/{vid}/status").status_code == 404
    assert client.get(f"/api/videos/{vid_done}/status").json()["status"] == "completed"
    saved_items = json.loads((cfg.data_path / "queue.json").read_text(encoding="utf-8"))["items"]
    assert [item["video_id"] for item in saved_items] == [vid_done]
    assert src_done.is_file()
    assert out_done.is_file()
    assert src_run.is_file()
    assert src_q1.is_file()
    assert src_q2.is_file()


def test_frontend_placeholder_dedup_and_queue_cancelled_handling(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    api_js = client.get("/static/js/api.js").text
    app_js = client.get("/static/js/app.js").text

    # 1. api.js 注册 queue_cancelled SSE 事件
    assert '"queue_cancelled"' in api_js

    # 2. upsertVideo 按归一化路径剔除对应 probingPlaceholders
    upsert_start = app_js.index("function upsertVideo(item)")
    upsert_block = app_js[upsert_start : app_js.index("function mergeLiveProgress", upsert_start)]
    assert "normalizePathForCompare(item.path)" in upsert_block
    assert "state.probingPlaceholders = state.probingPlaceholders.filter(" in upsert_block

    # 3. renderQueue 对 probingPlaceholders 按已存在视频路径去重，并保留 tempIds 兜底清理
    rq_start = app_js.index("function renderQueue()")
    rq_block = app_js[rq_start : app_js.index("function patchProgressSlot", rq_start)]
    assert "const existingPaths = new Set(" in rq_block
    assert "normalizePathForCompare(v.path)" in rq_block
    assert "const visiblePlaceholders = state.probingPlaceholders.filter(" in rq_block
    assert "const totalCount = state.videos.length + visiblePlaceholders.length;" in rq_block
    assert "const probingHtml = visiblePlaceholders" in rq_block
    assert app_js.count("state.probingPlaceholders.filter((x) => !tempIds.includes(x.tempId))") >= 2

    # 4. btnConfirmCancel 全局取消乐观批量退场，失败回滚
    cc_start = app_js.index('el("btnConfirmCancel").addEventListener("click"')
    cc_block = app_js[cc_start : app_js.index("// --- Silent hardware/model metadata loader ---", cc_start)]
    assert 'state.videos = state.videos.filter((x) => x.status === "completed");' in cc_block
    assert "state.probingPlaceholders = [];" in cc_block
    assert "state.pausingIds.delete(id);" in cc_block
    assert "smoother.clear(id);" in cc_block
    assert cc_block.index("renderQueue();") < cc_block.index("api.cancelQueue()")
    assert "await refreshAll();" in cc_block

    # 5. handleSSE 处理 queue_cancelled 批量移除，video_added/video_updated 在移除占位行时触发重绘
    sse_start = app_js.index("function handleSSE(eventName, data)")
    sse_block = app_js[sse_start : app_js.index("// --- Bootstrap ---", sse_start)]
    assert 'if (eventName === "queue_cancelled")' in sse_block
    assert "data?.cancelled_ids" in sse_block
    assert "state.probingPlaceholders.length !== prevPhLen || !updateVideoRow(data)" in sse_block


def test_reviewing_state_and_close_review_window_bridge(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    bridge = desktop.DesktopBridge(svc, base_url="http://127.0.0.1:9999")

    class _MainWin:
        def __init__(self):
            self.js_calls = []

        def evaluate_js(self, js: str):
            self.js_calls.append(js)

    class _FakeEvent:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, fn):
            self.handlers.append(fn)
            return self

    class _FakeCreatedWin:
        def __init__(self, title, **kwargs):
            self.title = title
            self.kwargs = kwargs
            self.destroyed = False
            self.events = type(
                "Events",
                (),
                {
                    "shown": _FakeEvent(),
                    "loaded": _FakeEvent(),
                    "maximized": _FakeEvent(),
                    "restored": _FakeEvent(),
                    "resized": _FakeEvent(),
                    "closing": _FakeEvent(),
                    "closed": _FakeEvent(),
                },
            )()

        def destroy(self):
            self.destroyed = True

    main_win = _MainWin()
    bridge.attach_window(main_win)
    created = []

    import webview
    orig_create = webview.create_window
    try:
        webview.create_window = lambda title, **kw: (created.append(_FakeCreatedWin(title, **kw)) or created[-1])
        assert bridge.get_open_review_video_ids() == []
        assert bridge.open_review_window("vid-r1", "ep01.mp4") is True
        assert bridge.open_review_window("vid-r2", "ep02.mp4") is True
        assert bridge.get_open_review_video_ids() == ["vid-r1", "vid-r2"]
        assert any('__setReviewingVideoIds(["vid-r1", "vid-r2"])' in c for c in main_win.js_calls)

        # Force-close single review window from main window cancel confirmation
        assert bridge.close_review_window("vid-r1") is True
        assert created[0].destroyed is True
        assert created[1].destroyed is False
        assert bridge.get_open_review_video_ids() == ["vid-r2"]
        assert any('__setReviewingVideoIds(["vid-r2"])' in c for c in main_win.js_calls)

        # Closing nonexistent window is a safe no-op
        assert bridge.close_review_window("missing") is False

        # Close remaining
        bridge._close_all_review_windows()
        assert created[1].destroyed is True
        assert bridge.get_open_review_video_ids() == []
    finally:
        webview.create_window = orig_create


def test_custom_select_version_title_and_status_dedup_contracts(tmp_path: Path):
    import re

    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    index_html = client.get("/").text
    css = client.get("/static/styles.css").text
    app_js = client.get("/static/js/app.js").text
    select_js = client.get("/static/js/select.js").text
    api_js = client.get("/static/js/api.js").text

    # 1. Settings update header changed to 当前版本
    assert '<span class="settings-label" data-i18n="settings.update">当前版本</span>' in index_html

    # 2. Duplicate waiting subtitles removed when no saved checkpoint frames exist
    assert 't("status.wait_upscale")' not in app_js
    assert 't("status.wait_check")' not in app_js
    assert 'tPlural("status.wait_upscale_saved", saved)' in app_js
    assert 'tPlural("status.wait_check_saved", saved)' in app_js

    # 3. Reviewing state badge + locked buttons + close review window hook
    assert ".badge-reviewing" in css
    assert ':root[data-theme="light"] .badge-reviewing' in css
    assert ".split-btn.is-disabled" in css
    assert "window.__setReviewingVideoIds" in app_js
    assert "desktopBridge.closeReviewWindow(" in app_js
    assert "closeReviewWindow(videoId)" in api_js
    assert "getOpenReviewVideoIds()" in api_js
    assert 't("status.reviewing")' in app_js
    assert 't("cancel.desc_single_reviewing")' in app_js

    # 4. Every <select> in index.html is wired through the unified custom select component
    select_ids = re.findall(r'<select\s+id="([^"]+)"', index_html)
    assert set(select_ids) == {
        "optModel",
        "optScale",
        "optNoise",
        "optFormat",
        "optCodec",
        "optPreset",
        "logVideoFilter",
        "settingDevice",
        "settingAfterComplete",
        "settingLanguage",
    }
    for sid in select_ids:
        assert f'initCustomSelect(el("{sid}")' in app_js, f"{sid} not initialized via initCustomSelect"

    assert "export function initCustomSelect(" in select_js
    assert "export function syncCustomSelect(" in select_js
    assert "export function syncAllCustomSelects(" in select_js
    assert "export function closeAllCustomSelects(" in select_js
    assert "export function hasOpenCustomSelect(" in select_js
    assert "MutationObserver" in select_js
    assert "is-open-up" in select_js and ".model-picker-menu.is-open-up" in css
    assert ".model-picker-menu.is-open" in css
    assert "rgba(255, 255, 255, 0.08)" in css
    assert "rgba(15, 23, 42, 0.09)" in css



