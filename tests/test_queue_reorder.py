from __future__ import annotations

import json
import queue as py_queue
import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from framescale import analyzer
from framescale import config
from framescale import media
from framescale import pipeline
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import PausedError, command
from framescale.service import FrameScaleService


def _make_video(
    path: Path,
    cfg: config.AppConfig,
    *,
    frames: int = 48,
    size: tuple[int, int] = (160, 120),
    fps: int = 24,
) -> Path:
    w, h = size
    cw, ch = w // 2, h // 2
    y_bytes = w * h
    uv_bytes = cw * ch
    chunks = []
    for i in range(frames):
        y = 30 + ((i * 7) % 180)
        u = 110 + ((i * 3) % 40)
        v = 140 - ((i * 3) % 40)
        chunks.append(bytes([y]) * y_bytes + bytes([u]) * uv_bytes + bytes([v]) * uv_bytes)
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
        pipe.write(b"".join(chunks))
    return path


def _wait_until(pred, *, timeout: float = 30.0, interval: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def test_dynamic_exec_queue_picks_reordered_order(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src_a = _make_video(tmp_path / "a.mp4", cfg, frames=24)
    src_b = _make_video(tmp_path / "b.mp4", cfg, frames=24)
    src_c = _make_video(tmp_path / "c.mp4", cfg, frames=24)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    try:
        added = client.post(
            "/api/videos",
            json={
                "paths": [str(src_a), str(src_b), str(src_c)],
                "overrides": {"workflow_mode": "direct_3stage", "strategy": "off"},
            },
        ).json()["added"]
        vid_a, vid_b, vid_c = [item["video_id"] for item in added]

        from framescale import direct_pipeline

        orig_exec = direct_pipeline.execute_direct
        a_entered = threading.Event()
        a_release = threading.Event()
        exec_order: list[str] = []
        order_lock = threading.Lock()

        def _controlled_exec(source_path, backend, **kwargs):
            vid = kwargs["video_id"]
            with order_lock:
                exec_order.append(vid)
            if vid == vid_a:
                a_entered.set()
                a_release.wait(timeout=10.0)
            return orig_exec(source_path, backend, **kwargs)

        monkeypatch.setattr(direct_pipeline, "execute_direct", _controlled_exec)

        r = client.post("/api/queue/start")
        assert r.status_code == 200
        assert a_entered.wait(timeout=10.0)

        # 将 C 移到 B 前面（都在 A 后面，不触发 A 让位）
        rr = client.post("/api/queue/reorder", json={"video_ids": [vid_a, vid_c, vid_b]})
        assert rr.status_code == 200
        body = rr.json()
        assert body["video_ids"] == [vid_a, vid_c, vid_b]
        assert body["preempted_ids"] == []

        # 验证 queue.json 已持久化新顺序
        saved = json.loads((cfg.data_path / "queue.json").read_text(encoding="utf-8"))["items"]
        assert [x["video_id"] for x in saved] == [vid_a, vid_c, vid_b]

        a_release.set()
        assert _wait_until(
            lambda: all(
                svc.get_status(v)["status"] == "completed" for v in (vid_a, vid_b, vid_c)
            )
        )
        assert exec_order == [vid_a, vid_c, vid_b]
    finally:
        svc.shutdown(mode="pause", timeout=3.0)


def test_gpu_preemption_saves_checkpoint_requeues_and_resumes(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        chunk_frames=6,
        transport_mode="chunked",
    )
    src_a = _make_video(tmp_path / "a_gpu.mp4", cfg, frames=72)
    src_b = _make_video(tmp_path / "b_gpu.mp4", cfg, frames=24)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    sub = svc.subscribe()
    try:
        added = client.post(
            "/api/videos",
            json={
                "paths": [str(src_a), str(src_b)],
                "overrides": {"workflow_mode": "two_stage", "strategy": "off"},
            },
        ).json()["added"]
        vid_a, vid_b = [item["video_id"] for item in added]
        assert client.post(f"/api/videos/{vid_a}/confirm").status_code == 200
        assert client.post(f"/api/videos/{vid_b}/confirm").status_code == 200

        orig_exec_plan = pipeline.execute_plan
        a_ckpt_ready = threading.Event()
        a_resume_start_frames: list[int] = []
        a_runs = 0
        a_yielded = threading.Event()
        exec_log: list[tuple[str, str]] = []
        log_lock = threading.Lock()

        def _controlled_exec_plan(plan, backend, **kwargs):
            nonlocal a_runs
            vid = plan["video_id"]
            if vid == vid_a:
                a_runs += 1
                run_no = a_runs
                first_cb_seen = False
                orig_cb = kwargs.get("on_progress")

                def _cb(snap: dict) -> None:
                    nonlocal first_cb_seen
                    if orig_cb:
                        orig_cb(snap)
                    committed = int(snap.get("committed_frames") or 0)
                    if run_no == 2 and not first_cb_seen:
                        first_cb_seen = True
                        a_resume_start_frames.append(int(snap.get("resume_from_frame") or committed))
                    if run_no == 1 and committed >= 24 and not a_ckpt_ready.is_set():
                        a_ckpt_ready.set()
                        # 等插队触发 pause_event 后再让 pipeline 看到并保存断点退出
                        kwargs["pause_event"].wait(timeout=10.0)

                kwargs["on_progress"] = _cb
            with log_lock:
                exec_log.append(("start", vid))
            try:
                res = orig_exec_plan(plan, backend, **kwargs)
                with log_lock:
                    exec_log.append(("done", vid))
                return res
            except PausedError:
                with log_lock:
                    exec_log.append(("paused", vid))
                if vid == vid_a:
                    a_yielded.set()
                raise

        monkeypatch.setattr(pipeline, "execute_plan", _controlled_exec_plan)

        r = client.post("/api/queue/start")
        assert r.status_code == 200
        assert a_ckpt_ready.wait(timeout=15.0)

        # 将 queued_exec 的 B 挪到 running 的 A 前面 -> 触发同队列让位
        rr = client.post("/api/queue/reorder", json={"video_ids": [vid_b, vid_a]})
        assert rr.status_code == 200
        rbody = rr.json()
        assert rbody["video_ids"] == [vid_b, vid_a]
        assert rbody["preempted_ids"] == [vid_a]
        assert rbody["preempted_exec_ids"] == [vid_a]
        assert rbody["preempted_analyze_ids"] == []

        assert a_yielded.wait(timeout=10.0)

        # 确认 A 自动退回 queued_exec 且保留断点（而非停留在 paused）
        assert _wait_until(lambda: svc.get_status(vid_b)["status"] == "completed", timeout=30.0)
        assert _wait_until(lambda: svc.get_status(vid_a)["status"] == "completed", timeout=30.0)

        events = []
        while True:
            try:
                events.append(sub.get_nowait())
            except py_queue.Empty:
                break
        reorder_events = [e["data"] for e in events if e["event"] == "queue_reordered"]
        assert len(reorder_events) == 1
        assert reorder_events[0]["preempted_ids"] == [vid_a]
        # 验证 A 曾经作为 queued_exec + resumable=True 被广播过
        requeued_updates = [
            e["data"]
            for e in events
            if e["event"] == "video_updated"
            and e["data"].get("video_id") == vid_a
            and e["data"].get("status") == "queued_exec"
            and e["data"].get("resumable") is True
        ]
        assert len(requeued_updates) >= 1
        assert (requeued_updates[0].get("committed_frames") or 0) >= 24

        # 验证执行顺序：A 开始 -> A 让位暂停 -> B 开始并完成 -> A 续跑并完成
        assert exec_log == [
            ("start", vid_a),
            ("paused", vid_a),
            ("start", vid_b),
            ("done", vid_b),
            ("start", vid_a),
            ("done", vid_a),
        ]
        assert a_resume_start_frames and a_resume_start_frames[0] >= 24
        assert Path(svc.get_status(vid_a)["output_path"]).is_file()
        assert Path(svc.get_status(vid_b)["output_path"]).is_file()
    finally:
        svc.unsubscribe(sub)
        svc.shutdown(mode="pause", timeout=3.0)


def test_cpu_analyze_preemption_saves_checkpoint_requeues_and_resumes(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
    )
    src_c = _make_video(tmp_path / "c_ana.mp4", cfg, frames=48)
    src_d = _make_video(tmp_path / "d_ana.mp4", cfg, frames=24)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    sub = svc.subscribe()
    try:
        added = client.post(
            "/api/videos",
            json={
                "paths": [str(src_c), str(src_d)],
                "overrides": {"workflow_mode": "two_stage", "strategy": "reuse"},
            },
        ).json()["added"]
        vid_c, vid_d = [item["video_id"] for item in added]

        orig_analyze = analyzer.analyze_video
        c_ready = threading.Event()
        c_yielded = threading.Event()
        ana_log: list[tuple[str, str]] = []
        log_lock = threading.Lock()

        def _controlled_analyze(**kwargs):
            vid = kwargs["video_id"]
            if vid == vid_c and kwargs.get("pause_event") is not None:
                kwargs["checkpoint_interval_frames"] = 6
                orig_cb = kwargs.get("on_progress")

                def _cb(done: int, total: int) -> None:
                    if orig_cb:
                        orig_cb(done, total)
                    if done >= 12 and not c_ready.is_set():
                        c_ready.set()
                        kwargs["pause_event"].wait(timeout=10.0)

                kwargs["on_progress"] = _cb
            with log_lock:
                ana_log.append(("start", vid))
            try:
                res = orig_analyze(**kwargs)
                with log_lock:
                    ana_log.append(("done", vid))
                return res
            except PausedError:
                with log_lock:
                    ana_log.append(("paused", vid))
                if vid == vid_c:
                    c_yielded.set()
                raise

        monkeypatch.setattr(analyzer, "analyze_video", _controlled_analyze)

        assert client.post("/api/queue/analyze").status_code == 200
        assert c_ready.wait(timeout=15.0)

        rr = client.post("/api/queue/reorder", json={"video_ids": [vid_d, vid_c]})
        assert rr.status_code == 200
        assert rr.json()["preempted_analyze_ids"] == [vid_c]
        assert rr.json()["preempted_exec_ids"] == []
        assert c_yielded.wait(timeout=10.0)

        assert _wait_until(
            lambda: svc.get_status(vid_c)["status"] == "analyzed"
            and svc.get_status(vid_d)["status"] == "analyzed",
            timeout=30.0,
        )
        assert ana_log == [
            ("start", vid_c),
            ("paused", vid_c),
            ("start", vid_d),
            ("done", vid_d),
            ("start", vid_c),
            ("done", vid_c),
        ]

        events = []
        while True:
            try:
                events.append(sub.get_nowait())
            except py_queue.Empty:
                break
        requeued_updates = [
            e["data"]
            for e in events
            if e["event"] == "video_updated"
            and e["data"].get("video_id") == vid_c
            and e["data"].get("status") == "queued_analyze"
            and e["data"].get("analysis_resumable") is True
        ]
        assert len(requeued_updates) >= 1
        assert (requeued_updates[0].get("analysis_committed_frames") or 0) >= 6
    finally:
        svc.unsubscribe(sub)
        svc.shutdown(mode="pause", timeout=3.0)


def test_cross_queue_reorder_does_not_interrupt_running_tasks(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src_gpu = _make_video(tmp_path / "gpu_run.mp4", cfg, frames=24)
    src_ana = _make_video(tmp_path / "ana_wait.mp4", cfg, frames=24)
    src_done_ana = _make_video(tmp_path / "analyzed.mp4", cfg, frames=12)
    src_queued = _make_video(tmp_path / "queued.mp4", cfg, frames=12)
    src_paused = _make_video(tmp_path / "paused.mp4", cfg, frames=12)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    try:
        added = client.post(
            "/api/videos",
            json={"paths": [str(src_gpu), str(src_ana), str(src_done_ana), str(src_queued), str(src_paused)]},
        ).json()["added"]
        v_gpu, v_ana, v_analyzed, v_queued, v_paused = [x["video_id"] for x in added]
        client.patch(f"/api/videos/{v_gpu}/config", json={"workflow_mode": "direct_3stage", "strategy": "off"})
        assert client.post(f"/api/videos/{v_analyzed}/analyze").status_code == 200
        with svc._lock:
            svc._entries[v_paused]["status"] = "paused"

        from framescale import direct_pipeline

        orig_exec = direct_pipeline.execute_direct
        gpu_entered = threading.Event()
        gpu_release = threading.Event()
        saw_pause_ev = False

        def _hold_gpu(source_path, backend, **kwargs):
            nonlocal saw_pause_ev
            if kwargs["video_id"] == v_gpu:
                gpu_entered.set()
                gpu_release.wait(timeout=10.0)
                saw_pause_ev = bool(kwargs["pause_event"].is_set())
            return orig_exec(source_path, backend, **kwargs)

        monkeypatch.setattr(direct_pipeline, "execute_direct", _hold_gpu)

        assert client.post(f"/api/videos/{v_gpu}/start").status_code == 200
        assert gpu_entered.wait(timeout=10.0)

        # 把 queued_analyze (通过状态模拟)、analyzed、queued、paused 全部拖到 running 的 GPU 任务前面
        with svc._lock:
            svc._entries[v_ana]["status"] = "queued_analyze"
        rr = client.post(
            "/api/queue/reorder",
            json={"video_ids": [v_ana, v_analyzed, v_queued, v_paused, v_gpu]},
        )
        assert rr.status_code == 200
        assert rr.json()["video_ids"] == [v_ana, v_analyzed, v_queued, v_paused, v_gpu]
        assert rr.json()["preempted_ids"] == []
        assert not svc._exec_pause_events[v_gpu].is_set()

        gpu_release.set()
        assert _wait_until(lambda: svc.get_status(v_gpu)["status"] == "completed", timeout=20.0)
        assert saw_pause_ev is False
    finally:
        svc.shutdown(mode="pause", timeout=3.0)


def test_reorder_pins_completed_preserves_concurrent_and_priority_over_preempt(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src_done = _make_video(tmp_path / "done.mp4", cfg, frames=12)
    src_a = _make_video(tmp_path / "a.mp4", cfg, frames=24)
    src_b = _make_video(tmp_path / "b.mp4", cfg, frames=24)
    src_new = _make_video(tmp_path / "new.mp4", cfg, frames=12)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    try:
        added = client.post(
            "/api/videos",
            json={
                "paths": [str(src_done), str(src_a), str(src_b), str(src_new)],
                "overrides": {"workflow_mode": "direct_3stage", "strategy": "off"},
            },
        ).json()["added"]
        v_done, v_a, v_b, v_new = [x["video_id"] for x in added]

        # 模拟 v_done 已完成置顶
        with svc._lock:
            svc._entries[v_done]["status"] = "completed"

        # 1. 尝试移动 completed 且漏传并发新增的 v_new + 包含不存在 ID
        rr = client.post("/api/queue/reorder", json={"video_ids": [v_b, "nonexistent", v_a, v_done]})
        assert rr.status_code == 200
        assert rr.json()["video_ids"] == [v_done, v_b, v_a, v_new]

        # 2. 让位保存断点期间触发用户暂停 -> 最终应停在 paused，而不是退回 queued_exec
        from framescale import direct_pipeline

        a_entered = threading.Event()
        a_allow_exit = threading.Event()

        def _slow_direct(source_path, backend, **kwargs):
            if kwargs["video_id"] == v_a:
                a_entered.set()
                kwargs["pause_event"].wait(timeout=10.0)
                a_allow_exit.wait(timeout=10.0)
                raise PausedError("simulated checkpoint saved")
            raise PausedError("stop")

        monkeypatch.setattr(direct_pipeline, "execute_direct", _slow_direct)

        client.post("/api/queue/reorder", json={"video_ids": [v_done, v_a, v_b, v_new]})
        assert client.post(f"/api/videos/{v_a}/start").status_code == 200
        with svc._lock:
            svc._entries[v_b]["status"] = "queued_exec"
            svc._exec_cancel_events[v_b] = threading.Event()
            svc._exec_pause_events[v_b] = threading.Event()
            svc._exec_discard_checkpoint[v_b] = False
            svc._exec_done_events[v_b] = threading.Event()
        assert a_entered.wait(timeout=10.0)

        # 先触发插队让位
        r_pre = client.post("/api/queue/reorder", json={"video_ids": [v_done, v_b, v_a, v_new]})
        assert r_pre.status_code == 200
        assert r_pre.json()["preempted_ids"] == [v_a]
        # 让位保存断点期间用户点击全局暂停
        assert client.post("/api/queue/pause").status_code == 200
        a_allow_exit.set()

        assert _wait_until(lambda: svc.get_status(v_a)["status"] == "paused", timeout=10.0)
        assert svc.get_status(v_b)["status"] == "paused"
        assert svc.get_status(v_a)["yielding"] is False

        # 3. 让位保存断点期间触发用户取消 -> 任务干净移除且无死锁
        a_entered.clear()
        a_allow_exit.clear()
        assert client.post(f"/api/videos/{v_a}/resume").status_code == 200
        assert a_entered.wait(timeout=10.0)
        with svc._lock:
            svc._entries[v_b]["status"] = "queued_exec"
            svc._exec_cancel_events[v_b] = threading.Event()
            svc._exec_pause_events[v_b] = threading.Event()
            svc._exec_discard_checkpoint[v_b] = False
            svc._exec_done_events[v_b] = threading.Event()
        assert client.post("/api/queue/reorder", json={"video_ids": [v_done, v_b, v_a, v_new]}).json()["preempted_ids"] == [v_a]
        cancel_done = threading.Event()

        def _do_cancel():
            rc = client.post(f"/api/videos/{v_a}/cancel")
            assert rc.status_code == 200
            assert rc.json()["removed"] is True
            cancel_done.set()

        t = threading.Thread(target=_do_cancel)
        t.start()
        time.sleep(0.05)
        a_allow_exit.set()
        assert cancel_done.wait(timeout=10.0)
        t.join(timeout=2.0)
        assert client.get(f"/api/videos/{v_a}/status").status_code == 404
        assert not svc.storage.task_dir(v_a).exists()
    finally:
        svc.shutdown(mode="pause", timeout=3.0)
