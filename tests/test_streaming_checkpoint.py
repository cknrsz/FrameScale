from __future__ import annotations

import json
import subprocess
import threading
import time
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from framescale import analyzer
from framescale import checkpoint
from framescale import config
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend, Video2XBackend
from framescale.common import CancelledError, EnvironmentError, PausedError, atomic_record, command, fast_file_hash
from framescale.service import FrameScaleService
from framescale.storage import LocalStorage, build_confirmed_plan


def _make_segmented_video(
    path: Path,
    cfg: config.AppConfig,
    segments: list[tuple[tuple[int, int, int], int]],
    *,
    size: tuple[int, int] = (160, 120),
    fps: int = 24,
) -> Path:
    """生成带音轨的阶跃 CFR 测试视频（按 segments=(yuv, count) 拼接）。"""
    w, h = size
    cw, ch = w // 2, h // 2
    y_bytes = w * h
    uv_bytes = cw * ch
    raw_frames = b"".join(
        (bytes([y]) * y_bytes + bytes([u]) * uv_bytes + bytes([v]) * uv_bytes) * count
        for (y, u, v), count in segments
    )
    total_frames = sum(count for _, count in segments)
    raw_vid = path.with_suffix(".raw.mp4")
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
            raw_vid,
        ],
        write=True,
    ) as pipe:
        pipe.write(raw_frames)

    command(
        [
            *media.ffmpeg_base(cfg),
            "-y",
            "-i",
            raw_vid,
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={total_frames / fps:.3f}",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            path,
        ]
    )
    raw_vid.unlink(missing_ok=True)
    return path


def _analyze_and_plan(
    src: Path,
    cfg: config.AppConfig,
    *,
    video_id: str = "vid_stream",
    scale: int = 2,
    codec: str = "libx264",
    gop_seconds: int = 2,
) -> tuple[media.Media, dict]:
    src_hash = fast_file_hash(src)
    source = media.inspect_source(src, scale_override=scale, cfg=cfg)
    storage = LocalStorage(cfg.data_path, cfg.output_path)
    cache_mgr = analyzer.FrameCacheManager(storage, cfg.max_frame_cache_gib)
    reuse_cfg = reuse.ReuseConfig(strategy="reuse", strictness=20)
    summary = analyzer.analyze_video(
        video_id=video_id,
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_cfg,
        storage=storage,
        cache_manager=cache_mgr,
        cfg=cfg,
    )
    mapping = analyzer.load_confirmed_mapping(video_id, storage)
    plan = build_confirmed_plan(
        video_id=video_id,
        source_path=str(src),
        source_size=src.stat().st_size,
        source_sha256=src_hash,
        analysis_spec=summary["analysis_spec"],
        mapping=mapping,
        execution_spec={
            "model": cfg.model,
            "noise": cfg.noise,
            "encoder_codec": codec,
            "crf": cfg.crf,
            "nvenc_cq": cfg.nvenc_cq,
            "preset": "ultrafast" if codec == "libx264" else cfg.nvenc_preset,
            "gop_seconds": gop_seconds,
        },
        output_spec={"scale": scale, "filename": f"{video_id}_{codec}.mp4", "output_dir": str(cfg.output_path)},
    )
    return source, plan


def test_streaming_pipe_matches_chunked_and_passes_validation(tmp_path: Path):
    cfg_pipe = config.AppConfig(
        data_dir=str(tmp_path / "data_pipe"),
        output_dir=str(tmp_path / "out_pipe"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="pipe",
        stream_queue_frames=4,
    )
    cfg_chunk = config.AppConfig(
        data_dir=str(tmp_path / "data_chunk"),
        output_dir=str(tmp_path / "out_chunk"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="chunked",
        chunk_frames=2,
    )
    src = _make_segmented_video(
        tmp_path / "clip.mp4",
        cfg_pipe,
        [((30, 128, 128), 18), ((140, 90, 180), 18), ((210, 160, 90), 12)],
    )
    source, plan_pipe = _analyze_and_plan(src, cfg_pipe, video_id="v_pipe")
    _, plan_chunk = _analyze_and_plan(src, cfg_chunk, video_id="v_chunk")

    backend_pipe = MockUpscaleBackend(cfg_pipe, supports_pipe=True)
    res_pipe = pipeline.execute_plan(plan_pipe, backend_pipe, cfg=cfg_pipe)
    assert backend_pipe.stream_sessions == 1
    assert backend_pipe.stream_frames == 3
    assert len(backend_pipe.calls) == 0

    backend_chunk = MockUpscaleBackend(cfg_chunk, supports_pipe=False)
    res_chunk = pipeline.execute_plan(plan_chunk, backend_chunk, cfg=cfg_chunk)
    assert len(backend_chunk.calls) == 2

    out_pipe = media.inspect_source(res_pipe.output_path, scale_override=1, cfg=cfg_pipe)
    out_chunk = media.inspect_source(res_chunk.output_path, scale_override=1, cfg=cfg_chunk)
    assert out_pipe.frames == out_chunk.frames == 48
    assert out_pipe.pts == out_chunk.pts
    assert media.packets(res_pipe.output_path, "a", cfg=cfg_pipe) == media.packets(
        res_chunk.output_path, "a", cfg=cfg_chunk
    )


def test_cross_gop_reuse_pause_resume_and_zero_dedup(tmp_path: Path, monkeypatch):
    # 120 frames @ 24fps, gop_seconds=2 -> GOP=48 frames.
    # Segment B starts at frame 20 and spans through frame 69 (crosses GOP boundary at frame 48!).
    # Segment C has 10 distinct 5-frame scenes (frames 70..119) so GOP #1 commits while Segment C is still inferring.
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="pipe",
        gop_seconds=2,
        stream_queue_frames=4,
    )
    tail_segments = [((160 + i * 7, 120 + i * 5, 95 + i * 4), 5) for i in range(10)]
    src = _make_segmented_video(
        tmp_path / "cross_gop.mp4",
        cfg,
        [((25, 128, 128), 20), ((135, 100, 170), 50), *tail_segments],
    )
    source, plan = _analyze_and_plan(src, cfg, video_id="v_cross", gop_seconds=2)
    mapping = plan["mapping"]
    # Confirm frame 48 (start of GOP #2) reuses rep 20 from GOP #1
    assert mapping[48] == [20, "reuse"]
    assert mapping[70] == [70, "infer"]

    # Spy: zero dedup in stage 2 across BOTH pause and resume
    def _forbid(*_args, **_kwargs):
        raise AssertionError("第二阶段禁止调用判重逻辑！")

    monkeypatch.setattr(reuse, "extract_frame_features", _forbid)
    monkeypatch.setattr(reuse, "pair_metrics_single", _forbid)
    monkeypatch.setattr(reuse, "classify_frames", _forbid)
    monkeypatch.setattr(reuse, "classify_from_vs_prev", _forbid)
    monkeypatch.setattr(reuse, "preview_from_vs_prev", _forbid)
    monkeypatch.setattr(analyzer, "analyze_video", _forbid)
    monkeypatch.setattr(analyzer, "recalculate_analysis", _forbid)

    pause_ev = threading.Event()
    backend1 = MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.2)
    seen_progress: list[dict] = []

    def _on_prog(snap: dict) -> None:
        seen_progress.append(snap)
        if snap.get("committed_gops", 0) >= 1 and not pause_ev.is_set():
            pause_ev.set()

    with pytest.raises(PausedError):
        pipeline.execute_plan(plan, backend1, cfg=cfg, on_progress=_on_prog, pause_event=pause_ev)

    summary = checkpoint.find_latest_checkpoint(cfg.temp_tasks_path / "v_cross")
    assert summary is not None
    assert 48 <= summary["committed_frames"] < 120
    committed_before = summary["committed_frames"]

    # Resume with fresh backend; verify previous GOP reps (0, 20) are NOT re-inferred
    backend2 = MockUpscaleBackend(cfg, supports_pipe=True)
    result = pipeline.execute_plan(plan, backend2, cfg=cfg)
    assert result.total_frames == 120
    assert result.output_path.is_file()
    expected_remaining_infers = sum(1 for i in range(committed_before, 120) if mapping[i][1] == "infer")
    assert backend2.stream_frames == expected_remaining_infers
    assert backend2.stream_frames < sum(1 for _, act in mapping if act == "infer")

    out_media = media.inspect_source(result.output_path, scale_override=1, cfg=cfg)
    assert out_media.frames == 120
    # Verify pixels at key frames across the GOP boundary
    w, h = out_media.size
    for idx, expected_y in ((0, 25), (20, 135), (48, 135), (69, 135), (70, 160), (119, 223)):
        raw = media.extract_frame_raw(result.output_path, out_media, idx, cfg=cfg)
        mean_y = float(np.frombuffer(raw[: w * h], dtype=np.uint8).mean())
        assert abs(mean_y - expected_y) < 3.0, f"frame {idx}: got Y={mean_y}, expected ~{expected_y}"


def test_crash_tail_truncation_and_corrupt_last_rep_fallback(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="pipe",
        gop_seconds=2,
        stream_queue_frames=4,
    )
    tail_segments = [((160 + i * 5, 120 + i * 4, 95 + i * 3), 5) for i in range(12)]
    src = _make_segmented_video(
        tmp_path / "crash.mp4",
        cfg,
        [((25, 128, 128), 20), ((135, 100, 170), 40), *tail_segments],
    )
    _, plan = _analyze_and_plan(src, cfg, video_id="v_crash", gop_seconds=2)
    assert plan["mapping"][48] == [20, "reuse"]

    pause_ev = threading.Event()

    def _on_prog(snap: dict) -> None:
        if snap.get("committed_gops", 0) >= 1 and not pause_ev.is_set():
            pause_ev.set()

    backend1 = MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.25)
    with pytest.raises(PausedError):
        pipeline.execute_plan(plan, backend1, cfg=cfg, on_progress=_on_prog, pause_event=pause_ev)

    ckpt_summary = checkpoint.find_latest_checkpoint(cfg.temp_tasks_path / "v_crash")
    assert ckpt_summary is not None
    ckpt_dir = Path(ckpt_summary["ckpt_dir"])
    manifest = json.loads((ckpt_dir / "checkpoint.json").read_text(encoding="utf-8"))
    assert len(manifest["fragments"]) >= 2
    frag1_end = manifest["fragments"][0]["offset"] + manifest["fragments"][0]["length"]

    # Simulate hard crash mid-fragment #2: truncate stream.m4s inside fragment #2 + append partial junk,
    # and corrupt last_rep.yuv. Recovery must roll back cleanly to GOP #1 (frame 48).
    stream_path = ckpt_dir / "stream.m4s"
    raw_stream = stream_path.read_bytes()
    stream_path.write_bytes(raw_stream[: frag1_end + 64] + b"\x00\x00\x01\x23corrupt-tail")
    last_rep_path = ckpt_dir / "last_rep.yuv"
    assert last_rep_path.is_file()
    last_rep_path.write_bytes(b"corrupted-rep-bytes")

    # Resume: must truncate back to frame 48, fall back to single-frame upscale of rep_idx=20, and complete cleanly
    backend2 = MockUpscaleBackend(cfg, supports_pipe=True)
    result = pipeline.execute_plan(plan, backend2, cfg=cfg)
    assert result.total_frames == 120
    assert result.output_path.is_file()
    # 1 frame for rep 20 fallback + 12 frames for frames 60..115 = 13 frames (frame 0 NOT recomputed)
    assert backend2.stream_frames == 13
    assert not ckpt_dir.exists()


def test_checkpoint_run_key_isolation_and_transport_switch_resume(tmp_path: Path):
    enc_base = media.Encoding(codec="libx264", crf=18, preset="ultrafast", gop_seconds=2)
    spec_base = {"backend": "Video2X/ncnn/Vulkan", "version": "6.4.0", "model": "models-se", "noise": -1, "syncgap": 3}

    key_base = checkpoint.compute_run_key(analysis_id="abc", scale=2, encoding=enc_base, backend_spec=spec_base)
    assert key_base == checkpoint.compute_run_key(
        analysis_id="abc",
        scale=2,
        encoding=media.Encoding(codec="libx264", crf=18, preset="ultrafast", gop_seconds=2, threads=4),
        backend_spec=spec_base,
    )
    assert key_base != checkpoint.compute_run_key(
        analysis_id="abc",
        scale=2,
        encoding=media.Encoding(codec="libx264", crf=20, preset="ultrafast", gop_seconds=2),
        backend_spec=spec_base,
    )
    assert key_base != checkpoint.compute_run_key(
        analysis_id="abc",
        scale=4,
        encoding=enc_base,
        backend_spec=spec_base,
    )
    assert key_base != checkpoint.compute_run_key(
        analysis_id="abc",
        scale=2,
        encoding=media.Encoding(codec="h264_nvenc", cq=20, preset="p6", gop_seconds=2),
        backend_spec=spec_base,
    )
    assert key_base != checkpoint.compute_run_key(
        analysis_id="abc",
        scale=2,
        encoding=enc_base,
        backend_spec={**spec_base, "model": "models-pro"},
    )

    # Runtime transport switching (pipe -> chunked) must reuse the exact same checkpoint
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="pipe",
        gop_seconds=2,
    )
    tail_segments = [((160 + i * 7, 120 + i * 5, 95 + i * 4), 5) for i in range(10)]
    src = _make_segmented_video(
        tmp_path / "switch.mp4",
        cfg,
        [((25, 128, 128), 20), ((135, 100, 170), 50), *tail_segments],
    )
    _, plan = _analyze_and_plan(src, cfg, video_id="v_switch", gop_seconds=2)

    pause_ev = threading.Event()
    backend1 = MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.25)
    with pytest.raises(PausedError):
        pipeline.execute_plan(
            plan,
            backend1,
            cfg=cfg,
            on_progress=lambda s: pause_ev.set() if s.get("committed_gops", 0) >= 1 else None,
            pause_event=pause_ev,
        )

    ckpt_summary = checkpoint.find_latest_checkpoint(cfg.temp_tasks_path / "v_switch")
    assert ckpt_summary is not None
    assert ckpt_summary["committed_frames"] < 120

    cfg_chunked = config.AppConfig(
        data_dir=cfg.data_dir,
        output_dir=cfg.output_dir,
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="chunked",
        chunk_frames=2,
        gop_seconds=2,
    )
    backend2 = MockUpscaleBackend(cfg_chunked, supports_pipe=False)
    result = pipeline.execute_plan(plan, backend2, cfg=cfg_chunked)
    assert result.total_frames == 120
    assert len(backend2.calls) >= 1
    assert backend2.stream_sessions == 0


def test_unpaused_3221225477_without_summary_still_raises_environment_error(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "output"))
    fake_bin = tmp_path / "video2x.exe"
    fake_bin.write_bytes(b"fake")
    models_dir = tmp_path / "models"
    (models_dir / "realcugan" / "models-se").mkdir(parents=True)
    (models_dir / "realcugan" / "models-se" / "up2x-conservative.param").write_text("p", encoding="utf-8")
    (models_dir / "realcugan" / "models-se" / "up2x-conservative.bin").write_bytes(b"b")
    cfg.video2x_bin = str(fake_bin)
    cfg.video2x_models_dir = str(models_dir)

    backend = Video2XBackend(cfg)
    monkeypatch.setattr(backend, "select_device", lambda: (0, {"name": "FakeGPU"}))
    monkeypatch.setattr(backend, "check_vram", lambda: None)

    class _FakeStdout:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self._done = False

        def read(self, _n: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return self._payload

        def close(self) -> None:
            pass

    class _FakeProc:
        pid = 99999

        def __init__(self, *_a, **_kw) -> None:
            self.returncode = 3221225477
            self.stdout = _FakeStdout(b"[info] Processing file...\n")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", _FakeProc)

    in_nut = tmp_path / "in.nut"
    out_nut = tmp_path / "out.nut"
    in_nut.write_bytes(b"nut")

    # Without pause_event / cancel_event, 3221225477 without summary MUST raise EnvironmentError
    with pytest.raises(EnvironmentError):
        backend.upscale_nut(in_nut, out_nut, 2)

    # With pause_event set, raises PausedError
    pause_ev = threading.Event()
    pause_ev.set()
    with pytest.raises(PausedError):
        backend.upscale_nut(in_nut, out_nut, 2, pause_event=pause_ev)

    # With cancel_event set, raises CancelledError
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(CancelledError):
        backend.upscale_nut(in_nut, out_nut, 2, cancel_event=cancel_ev)


def test_service_pause_resume_cancel_and_restart_recovery(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="pipe",
        gop_seconds=2,
        stream_queue_frames=4,
    )
    tail_segments = [((160 + i * 7, 120 + i * 5, 95 + i * 4), 5) for i in range(10)]
    src = _make_segmented_video(
        tmp_path / "svc_clip.mp4",
        cfg,
        [((25, 128, 128), 20), ((135, 100, 170), 50), *tail_segments],
    )
    svc = FrameScaleService(
        cfg=cfg,
        backend_factory=lambda c: MockUpscaleBackend(c, supports_pipe=True, delay_per_frame_s=0.25),
    )
    sub_q = svc.subscribe()
    app = create_app(svc)
    client = TestClient(app)

    vid = client.post("/api/videos", json={"paths": [str(src)]}).json()["added"][0]["video_id"]
    assert client.post(f"/api/videos/{vid}/analyze").status_code == 200
    assert client.post(f"/api/videos/{vid}/confirm").status_code == 200

    assert client.post(f"/api/videos/{vid}/start").status_code == 200

    # Wait until at least 1 GOP commits, then pause via API
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        st = client.get(f"/api/videos/{vid}/status").json()
        if (st.get("committed_gops") or 0) >= 1:
            break
        time.sleep(0.05)
    assert client.post(f"/api/videos/{vid}/pause").status_code == 200

    deadline = time.monotonic() + 15
    st = {}
    while time.monotonic() < deadline:
        st = client.get(f"/api/videos/{vid}/status").json()
        if st["status"] == "paused":
            break
        time.sleep(0.05)
    assert st["status"] == "paused"
    assert st["resumable"] is True
    assert (st["committed_frames"] or 0) >= 48
    assert (st["checkpoint_bytes"] or 0) > 0
    ckpt_root = svc.storage.task_temp_dir(vid) / "exec_checkpoint"
    assert ckpt_root.is_dir()

    # Check SSE emitted video_paused
    events = []
    while not sub_q.empty():
        events.append(sub_q.get_nowait()["event"])
    assert "video_paused" in events

    # Simulate dirty crash recovery: mark status="running" in queue.json and reload new service
    queue_path = svc.storage.data_dir / "queue.json"
    qdata = json.loads(queue_path.read_text(encoding="utf-8"))
    qdata["items"][0]["status"] = "running"
    atomic_record(queue_path, qdata)

    svc2 = FrameScaleService(
        cfg=cfg,
        backend_factory=lambda c: MockUpscaleBackend(c, supports_pipe=True, delay_per_frame_s=0.0),
    )
    sub_q2 = svc2.subscribe()
    client2 = TestClient(create_app(svc2))
    restored = client2.get(f"/api/videos/{vid}/status").json()
    assert restored["status"] == "paused"
    assert restored["resumable"] is True
    assert (restored["committed_frames"] or 0) >= 48

    # Resume and verify completion + cleanup + video_resumed SSE
    assert client2.post(f"/api/videos/{vid}/resume").status_code == 200
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        st2 = client2.get(f"/api/videos/{vid}/status").json()
        if st2["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert st2["status"] == "completed", st2
    assert Path(st2["output_path"]).is_file()
    assert not ckpt_root.exists()

    events2 = []
    while not sub_q2.empty():
        events2.append(sub_q2.get_nowait()["event"])
    assert "video_resumed" in events2

    # Separate cancel test: pause then cancel discards checkpoint
    svc3 = FrameScaleService(
        cfg=cfg,
        backend_factory=lambda c: MockUpscaleBackend(c, supports_pipe=True, delay_per_frame_s=0.18),
    )
    client3 = TestClient(create_app(svc3))
    src2 = _make_segmented_video(
        tmp_path / "svc_cancel.mp4",
        cfg,
        [((25, 128, 128), 20), ((135, 100, 170), 50), *tail_segments],
    )
    vid2 = client3.post("/api/videos", json={"paths": [str(src2)]}).json()["added"][0]["video_id"]
    client3.post(f"/api/videos/{vid2}/analyze")
    client3.post(f"/api/videos/{vid2}/confirm")
    client3.post(f"/api/videos/{vid2}/start")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if (client3.get(f"/api/videos/{vid2}/status").json().get("committed_gops") or 0) >= 1:
            break
        time.sleep(0.05)
    client3.post(f"/api/videos/{vid2}/pause")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if client3.get(f"/api/videos/{vid2}/status").json()["status"] == "paused":
            break
        time.sleep(0.05)
    cancel_resp = client3.post(f"/api/videos/{vid2}/cancel").json()
    assert cancel_resp["status"] == "cancelled"
    assert cancel_resp["removed"] is True
    assert cancel_resp["resumable"] is False
    assert client3.get(f"/api/videos/{vid2}/status").status_code == 404
    assert not svc3.storage.task_dir(vid2).exists()


def test_service_pause_running_video_advances_queue_and_no_double_run(tmp_path: Path):
    """单独暂停正在超分的视频时，队列中后续任务立即跟进；暂停再恢复排队中任务不会重复执行。"""
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        transport_mode="auto",
        gop_seconds=1,
    )
    run_counts: dict[str, int] = {}
    a_entered = threading.Event()
    a_release = threading.Event()
    vid_a_holder: list[str] = []

    svc = FrameScaleService(
        cfg=cfg,
        backend_factory=lambda c: MockUpscaleBackend(c, supports_pipe=True, delay_per_frame_s=0.02),
    )
    orig_exec = pipeline.execute_plan

    def _spy_exec(plan, *args, **kwargs):
        vid = plan["video_id"]
        run_counts[vid] = run_counts.get(vid, 0) + 1
        if vid_a_holder and vid == vid_a_holder[0]:
            a_entered.set()
            pause_ev = kwargs.get("pause_event")
            deadline_inner = time.monotonic() + 15.0
            while not a_release.is_set() and time.monotonic() < deadline_inner:
                if pause_ev is not None and pause_ev.is_set():
                    raise PausedError("test pause")
                time.sleep(0.02)
        return orig_exec(plan, *args, **kwargs)

    import unittest.mock
    with unittest.mock.patch.object(pipeline, "execute_plan", side_effect=_spy_exec):
        client = TestClient(create_app(svc))
        segs = [
            ((20, 128, 128), 20),
            ((120, 100, 160), 20),
        ]
        src_a = _make_segmented_video(tmp_path / "q_a.mp4", cfg, segs)
        src_b = _make_segmented_video(tmp_path / "q_b.mp4", cfg, [((40, 128, 128), 16)])

        added = client.post("/api/videos", json={"paths": [str(src_a), str(src_b)]}).json()["added"]
        vid_a, vid_b = added[0]["video_id"], added[1]["video_id"]
        vid_a_holder.append(vid_a)
        for vid in (vid_a, vid_b):
            assert client.post(f"/api/videos/{vid}/analyze").status_code == 200
            assert client.post(f"/api/videos/{vid}/confirm").status_code == 200

        assert client.post(f"/api/videos/{vid_a}/start").status_code == 200
        assert a_entered.wait(timeout=10.0)
        assert client.post(f"/api/videos/{vid_b}/start").status_code == 200

        # Pause queued B and resume it immediately -> B should still only run once
        assert client.post(f"/api/videos/{vid_b}/pause").status_code == 200
        assert client.get(f"/api/videos/{vid_b}/status").json()["status"] == "paused"
        assert client.post(f"/api/videos/{vid_b}/resume").status_code == 200
        assert client.get(f"/api/videos/{vid_b}/status").json()["status"] == "queued_exec"

        # Now pause ONLY running A -> B must follow automatically and complete
        assert client.post(f"/api/videos/{vid_a}/pause").status_code == 200
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            st_a = client.get(f"/api/videos/{vid_a}/status").json()
            st_b = client.get(f"/api/videos/{vid_b}/status").json()
            if st_a["status"] == "paused" and st_b["status"] == "completed":
                break
            time.sleep(0.05)
        a_release.set()

        st_a = client.get(f"/api/videos/{vid_a}/status").json()
        st_b = client.get(f"/api/videos/{vid_b}/status").json()
        assert st_a["status"] == "paused", st_a
        assert st_b["status"] == "completed", st_b
        assert Path(st_b["output_path"]).is_file()
        assert run_counts.get(vid_a, 0) == 1
        assert run_counts.get(vid_b, 0) == 1
        svc.shutdown(mode="pause", timeout=3.0)
