from __future__ import annotations

import threading
import time
from fractions import Fraction
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from framescale import analyzer
from framescale import checkpoint
from framescale import config
from framescale import direct_pipeline
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale import run
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend, UpscaleStreamSession
from framescale.common import PausedError, command, fast_file_hash
from framescale.service import FrameScaleService
from framescale.storage import LocalStorage


def _make_segmented_video(
    path: Path,
    cfg: config.AppConfig,
    segments: list[tuple[tuple[int, int, int], int]],
    *,
    size: tuple[int, int] = (160, 120),
    fps: int = 24,
) -> Path:
    """生成带音轨的阶跃 CFR 测试视频。"""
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


class _CountingMockBackend(MockUpscaleBackend):
    """记录 pipe/chunked 调用次数与 abort 调用，并可选在指定帧数处触发暂停。"""

    def __init__(
        self,
        cfg: config.AppConfig,
        *,
        pause_after_frames: int | None = None,
        pause_event: threading.Event | None = None,
        frame_delay_s: float = 0.0,
    ) -> None:
        super().__init__(cfg)
        self.pause_after_frames = pause_after_frames
        self.pause_event = pause_event
        self.frame_delay_s = frame_delay_s
        self.open_stream_calls = 0
        self.upscale_nut_calls = 0
        self.abort_calls = 0
        self.inferred_frames = 0
        self._lock = threading.Lock()

    def upscale_nut(
        self,
        input_nut,
        output_nut,
        scale,
        *,
        pix_fmt="yuv420p",
        input_size=None,
        cancel_event=None,
        pause_event=None,
    ):
        with self._lock:
            self.upscale_nut_calls += 1
        return super().upscale_nut(
            input_nut,
            output_nut,
            scale,
            pix_fmt=pix_fmt,
            input_size=input_size,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )

    def open_stream(self, size, fps, scale, *, pause_event=None, cancel_event=None) -> UpscaleStreamSession:
        with self._lock:
            self.open_stream_calls += 1
        inner = super().open_stream(size, fps, scale, pause_event=pause_event, cancel_event=cancel_event)
        outer = self

        class _WrappedSession(UpscaleStreamSession):
            def write_frame(self, raw_yuv420p: bytes) -> None:
                inner.write_frame(raw_yuv420p)

            def finish_input(self) -> None:
                inner.finish_input()

            def read_frame(self) -> bytes | None:
                if outer.frame_delay_s > 0:
                    time.sleep(outer.frame_delay_s)
                frame = inner.read_frame()
                if frame is not None:
                    with outer._lock:
                        outer.inferred_frames += 1
                        count = outer.inferred_frames
                    if (
                        outer.pause_after_frames is not None
                        and outer.pause_event is not None
                        and count >= outer.pause_after_frames
                    ):
                        outer.pause_event.set()
                return frame

            def abort(self, reason: str = "aborted") -> None:
                with outer._lock:
                    outer.abort_calls += 1
                inner.abort(reason)

            def close(self) -> None:
                inner.close()

        return _WrappedSession()


@pytest.mark.parametrize("strategy", ["off", "reuse"])
@pytest.mark.parametrize("strictness", [0, 20, 60])
def test_iter_decisions_matches_analyzer(tmp_path: Path, strategy: str, strictness: int):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    # 包含字节完全相同、轻微缓动（连续小幅变化以触发 min(prev, next) >= 2/3*T）与大幅阶跃
    segments = [
        ((30, 128, 128), 6),
        ((31, 128, 128), 1),
        ((32, 128, 128), 1),
        ((33, 128, 128), 1),
        ((34, 128, 128), 3),
        ((160, 80, 190), 10),
        ((160, 80, 190), 6),
    ]
    src = _make_segmented_video(tmp_path / "cmp.mp4", cfg, segments, fps=24)
    source = media.inspect_source(src, cfg=cfg)
    storage = LocalStorage(cfg.data_path, cfg.output_path)
    cache_mgr = analyzer.FrameCacheManager(storage, cfg.max_frame_cache_gib)
    reuse_cfg = reuse.ReuseConfig(strategy=strategy, strictness=strictness)

    analyzer.analyze_video(
        video_id="eq",
        source_path=src,
        source_sha256=fast_file_hash(src),
        source=source,
        reuse_cfg=reuse_cfg,
        storage=storage,
        cache_manager=cache_mgr,
        cfg=cfg,
    )
    expected = analyzer.load_confirmed_mapping("eq", storage)

    frame_bytes = media.frame_bytes(source.size)
    with media.raw_reader(src, count=source.frames, cfg=cfg) as pipe:
        raw_frames = [media.read_frame(pipe, frame_bytes) for _ in range(source.frames)]

    actual = [
        [rep, action]
        for _, rep, action, _ in direct_pipeline.iter_decisions_from(raw_frames, source.size, reuse_cfg)
    ]
    assert actual == expected


def test_iter_decisions_triggers_min_adjacent_slow_drift_and_matches_batch():
    """连续缓动（每次变化 0.5 < T=0.6，但 min(prev, next)=0.5 >= 0.4）必须在 direct_3stage 中一致检出。"""
    size = (64, 64)
    w, h = size
    cw, ch = w // 2, h // 2

    def _frame(y_val: float) -> bytes:
        # 使用空间均值稳定的两阶像素构造精细的 block_mae 步进（每级约 0.5）
        base = int(y_val)
        frac = y_val - base
        y_plane = bytearray([base] * (w * h))
        count = int(round(frac * (w * h)))
        for i in range(count):
            y_plane[i] = min(255, base + 1)
        return bytes(y_plane) + bytes([128] * (cw * ch * 2))

    # 构造 5 帧：0=100, 1=100.5, 2=101.0, 3=101.0, 4=101.55
    frames = [_frame(100.0), _frame(100.5), _frame(101.0), _frame(101.0), _frame(101.5)]
    reuse_cfg = reuse.ReuseConfig(strategy="reuse", strictness=20)
    th = reuse_cfg.effective_thresholds()
    batch = reuse.classify_frames(frames, size, th)
    stream = list(direct_pipeline.iter_decisions_with_frames(frames, size, reuse_cfg))

    assert [s[0] for s in stream] == list(range(len(frames)))
    assert [[s[1], s[2]] for s in stream] == batch.mapping_pairs()
    # 验证 yielded 帧字节与原始输入逐字节一致（防 off-by-one）
    for i, (_idx, _rep, _act, _ex, raw) in enumerate(stream):
        assert raw == frames[i]
    # 第 1 帧 prev≈0.5, next≈0.5 -> 必然被缓动阈值 0.4 检出为 infer
    assert batch.decisions[1] == 1
    assert batch.decisions[3] == 0  # 与第 2 帧字节完全一致


@pytest.mark.parametrize("transport", ["pipe", "chunked"])
def test_direct_3stage_end_to_end_and_preserves_source(tmp_path: Path, transport: str):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        transport_mode=transport,
        chunk_frames=2,
        stream_queue_frames=4,
    )
    segments = [
        ((30, 128, 128), 24),
        ((140, 90, 180), 24),
        ((210, 160, 90), 24),
    ]
    src = _make_segmented_video(tmp_path / "direct.mp4", cfg, segments, fps=24)
    backend = _CountingMockBackend(cfg)
    progress_events: list[dict] = []

    res = direct_pipeline.execute_direct(
        src,
        backend,
        video_id="d1",
        reuse_cfg=reuse.ReuseConfig(strategy="reuse", strictness=20),
        scale_override=2,
        cfg=cfg,
        on_progress=progress_events.append,
    )
    assert src.is_file()
    assert res.output_path.is_file()
    assert res.total_frames == 72
    assert res.infer_frames == 3
    assert res.reuse_frames == 69
    assert res.reuse_rate == pytest.approx(69 / 72, rel=1e-4)
    assert res.execution_backend_spec["active_transport"] == transport
    assert res.execution_backend_spec["workflow_mode"] == "direct_3stage"
    if transport == "pipe":
        assert backend.open_stream_calls == 1
        assert backend.upscale_nut_calls == 0
    else:
        assert backend.open_stream_calls == 0
        assert backend.upscale_nut_calls == 2  # 3 frames / chunk_frames=2
    assert progress_events[-1]["stage"] == "completed"
    assert any("detect_done" in ev and "infer_done" in ev and "encode_done" in ev for ev in progress_events)


def test_direct_pause_resume_switch_transport_and_recover_corruption(tmp_path: Path):
    cfg_pipe = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        transport_mode="pipe",
        chunk_frames=2,
        stream_queue_frames=4,
    )
    # 5 个场景 × 24 帧 = 120 帧，确保多个 GOP 边界与跨 GOP 复用
    segments = [
        ((30, 128, 128), 24),
        ((90, 100, 160), 24),
        ((150, 160, 100), 24),
        ((200, 120, 140), 24),
        ((240, 140, 120), 24),
    ]
    src = _make_segmented_video(tmp_path / "resume.mp4", cfg_pipe, segments, fps=24)
    reuse_cfg = reuse.ReuseConfig(strategy="reuse", strictness=20)
    pause_ev = threading.Event()
    # 稍微延迟并在第 3 帧触发暂停，此时前至少 1~2 个 GOP 已提交
    backend_pause = _CountingMockBackend(cfg_pipe, pause_after_frames=3, pause_event=pause_ev, frame_delay_s=0.15)
    ckpt_dir = tmp_path / "custom_ckpt"

    with pytest.raises(PausedError):
        direct_pipeline.execute_direct(
            src,
            backend_pause,
            video_id="r1",
            reuse_cfg=reuse_cfg,
            scale_override=2,
            cfg=cfg_pipe,
            pause_event=pause_ev,
            checkpoint_dir=ckpt_dir,
        )

    assert backend_pause.abort_calls >= 1
    summary = checkpoint.inspect_checkpoint_summary(ckpt_dir)
    assert summary is not None
    assert summary["workflow_mode"] == "direct_3stage"
    assert 0 < summary["committed_frames"] < 120
    assert (ckpt_dir / checkpoint.MAPPING_NAME).is_file()

    # 故意注入尾部脏字节到 stream.m4s，并删除 last_rep.yuv 以验证崩溃截断 + 单帧兜底补算
    stream_file = ckpt_dir / checkpoint.STREAM_NAME
    with stream_file.open("ab") as sf:
        sf.write(b"\xde\xad\xbe\xef" * 100)
    last_rep_file = ckpt_dir / checkpoint.LAST_REP_NAME
    if last_rep_file.is_file():
        last_rep_file.unlink()

    # 切换到 chunked 传输模式继续跑完
    cfg_chunked = config.AppConfig.from_dict(cfg_pipe.to_dict() | {"transport_mode": "chunked"})
    backend_resume = _CountingMockBackend(cfg_chunked)
    events: list[dict] = []

    res = direct_pipeline.execute_direct(
        src,
        backend_resume,
        video_id="r1",
        reuse_cfg=reuse_cfg,
        scale_override=2,
        cfg=cfg_chunked,
        on_progress=events.append,
        checkpoint_dir=ckpt_dir,
    )
    assert res.total_frames == 120
    assert res.infer_frames == 5
    assert res.reuse_frames == 115
    assert res.output_path.is_file()
    assert events[0]["resume_from_frame"] == summary["committed_frames"]
    assert not ckpt_dir.exists()


def test_direct_resume_all_reuse_skips_video2x_start(tmp_path: Path, monkeypatch):
    import shutil

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        transport_mode="pipe",
    )
    # 全部 72 帧相同：仅第 0 帧需要 infer，后续全为 reuse
    src = _make_segmented_video(tmp_path / "static.mp4", cfg, [((80, 128, 128), 72)], fps=24)
    reuse_cfg = reuse.ReuseConfig(strategy="reuse", strictness=20)
    ckpt_dir = tmp_path / "static_ckpt"
    saved_ckpt_dir = tmp_path / "static_ckpt_gop1"

    # 在 GOP 1 原子提交完成瞬间拍下真实检查点快照（消除编码器stdin预缓冲导致的时序抖动）
    orig_commit = checkpoint.LocalCheckpoint.commit_fragment

    def _snapshot_first_gop(self, *args, **kwargs):
        info = orig_commit(self, *args, **kwargs)
        if info["fragment_count"] == 1 and not saved_ckpt_dir.exists():
            shutil.copytree(self.ckpt_dir, saved_ckpt_dir)
        return info

    monkeypatch.setattr(checkpoint.LocalCheckpoint, "commit_fragment", _snapshot_first_gop)

    backend_1 = _CountingMockBackend(cfg)
    direct_pipeline.execute_direct(
        src,
        backend_1,
        video_id="s1",
        reuse_cfg=reuse_cfg,
        scale_override=2,
        cfg=cfg,
        checkpoint_dir=ckpt_dir,
    )
    assert backend_1.open_stream_calls == 1
    summary = checkpoint.inspect_checkpoint_summary(saved_ckpt_dir)
    assert summary is not None and 0 < summary["committed_frames"] < 72

    # 恢复时剩余全为 reuse，且 last_rep.yuv 完好：不应再次拉起 open_stream 或 upscale_nut
    backend_2 = _CountingMockBackend(cfg)
    res = direct_pipeline.execute_direct(
        src,
        backend_2,
        video_id="s1",
        reuse_cfg=reuse_cfg,
        scale_override=2,
        cfg=cfg,
        checkpoint_dir=saved_ckpt_dir,
    )
    assert res.total_frames == 72
    assert res.infer_frames == 1
    assert res.reuse_frames == 71
    assert backend_2.open_stream_calls == 0
    assert backend_2.upscale_nut_calls == 0


def test_checkpoint_key_isolation():
    enc = media.Encoding(codec="libx264", crf=18, preset="ultrafast", gop_seconds=2)
    b_spec = {"backend": "mock", "version": "1", "model": "models-se", "noise": -1, "syncgap": 3}
    k_two = checkpoint.compute_run_key(analysis_id="abc", scale=2, encoding=enc, backend_spec=b_spec)
    k_dir = checkpoint.compute_direct_run_key(
        source_sha256="abc",
        reuse_spec={"strategy": "reuse", "thresholds": {}},
        scale=2,
        encoding=enc,
        backend_spec=b_spec,
    )
    assert k_two != k_dir


def test_api_dual_workflow_modes_and_mixed_queue(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        workflow_mode="two_stage",
    )
    src_a = _make_segmented_video(tmp_path / "a_two_stage.mp4", cfg, [((40, 128, 128), 24)], fps=24)
    src_b = _make_segmented_video(
        tmp_path / "b_direct.mp4", cfg, [((40, 128, 128), 24), ((180, 90, 180), 24)], fps=24
    )
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    app = create_app(svc)
    client = TestClient(app)

    added = client.post("/api/videos", json={"paths": [str(src_a), str(src_b)]}).json()["added"]
    vid_a, vid_b = added[0]["video_id"], added[1]["video_id"]
    assert added[0]["workflow_mode"] == "two_stage"
    assert added[1]["workflow_mode"] == "two_stage"

    # two_stage 未确认启动必须 409
    assert client.post(f"/api/videos/{vid_a}/start").status_code == 409

    # 单视频切换为 direct_3stage，无需分析与确认即可入队启动（legacy 'dual_rep' 自动迁移为 'reuse'）
    r = client.patch(f"/api/videos/{vid_b}/config", json={"workflow_mode": "direct_3stage", "strategy": "dual_rep"})
    assert r.status_code == 200
    assert r.json()["workflow_mode"] == "direct_3stage"
    assert r.json()["strategy"] == "reuse"

    # 混合队列启动：vid_b 直接进 GPU 执行队列，未确认的 two_stage + dual_rep vid_a 自动进入串行预分析队列
    r_q = client.post("/api/queue/start")
    assert r_q.status_code == 200
    body = r_q.json()
    assert body["started_ids"] == [vid_b]
    assert body["started_exec_ids"] == [vid_b]
    assert body["started_analyze_ids"] == [vid_a]

    deadline = time.monotonic() + 30
    st_b = {}
    st_a = {}
    while time.monotonic() < deadline:
        st_b = client.get(f"/api/videos/{vid_b}/status").json()
        st_a = client.get(f"/api/videos/{vid_a}/status").json()
        if st_b["status"] in {"completed", "failed"} and st_a["status"] in {"analyzed", "failed"}:
            break
        time.sleep(0.1)

    assert st_b["status"] == "completed", st_b
    assert st_b["workflow_mode"] == "direct_3stage"
    assert Path(st_b["output_path"]).is_file()
    item_b = client.get(f"/api/videos/{vid_b}").json()
    assert item_b["infer_frames"] == 2
    assert item_b["reuse_frames"] == 46
    assert st_a["status"] == "analyzed", st_a

    # 测试全局 config patch workflow_mode
    r_cfg = client.patch("/api/config", json={"workflow_mode": "direct_3stage"})
    assert r_cfg.status_code == 200
    assert r_cfg.json()["workflow_mode"] == "direct_3stage"


def test_cli_direct_parser():
    parser = run.build_parser()
    args = parser.parse_args(
        [
            "direct",
            "--input",
            "sample.mp4",
            "--strategy",
            "adjacent",
            "--strictness",
            "30",
            "--slow-ratio",
            "0.65",
            "--encoder",
            "gpu",
            "--transport",
            "pipe",
            "--fresh",
            "--json",
        ]
    )
    assert args.action == "direct"
    assert args.strategy == "reuse"  # legacy 'adjacent' auto-migrated
    assert args.strictness == 30
    assert args.slow_ratio == pytest.approx(0.65)
    assert args.encoder == "gpu"
    assert args.transport == "pipe"
    assert args.fresh is True
    assert args.json is True
