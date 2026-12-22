from __future__ import annotations

import threading
import time
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from framescale import analyzer
from framescale import config
from framescale import media
from framescale import reuse
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import PausedError, atomic_record, command, fast_file_hash, load_record
from framescale.service import FrameScaleService
from framescale.storage import LocalStorage


def _make_varied_video(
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


@pytest.mark.parametrize("strategy", ["reuse"])
def test_analyze_pause_resume_bit_exact_match(tmp_path: Path, strategy: str):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    segments = [
        ((30, 128, 128), 6),
        ((31, 128, 128), 4),
        ((32, 128, 128), 4),
        ((150, 90, 180), 8),
        ((151, 90, 180), 5),
        ((220, 160, 90), 9),
    ]
    src = _make_varied_video(tmp_path / "pa.mp4", cfg, segments, fps=24)
    src_hash = fast_file_hash(src)
    source = media.inspect_source(src, cfg=cfg)
    reuse_cfg = reuse.ReuseConfig(strategy=strategy, strictness=20)

    # 参考组：一次性不中断分析
    ref_storage = LocalStorage(tmp_path / "ref_data", tmp_path / "ref_out")
    ref_cache = analyzer.FrameCacheManager(ref_storage, cfg.max_frame_cache_gib)
    ref_summary = analyzer.analyze_video(
        video_id="vid_ref",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_cfg,
        storage=ref_storage,
        cache_manager=ref_cache,
        cfg=cfg,
    )
    ref_payload = analyzer.load_analysis_payload("vid_ref", ref_storage)

    # 实验组：中途暂停 -> 校验断点 -> 从 raw_reader_from 续扫
    storage = LocalStorage(cfg.data_path, cfg.output_path)
    cache_mgr = analyzer.FrameCacheManager(storage, cfg.max_frame_cache_gib)
    pause_ev = threading.Event()

    def _pause_at_12(done: int, total: int) -> None:
        if done >= 12:
            pause_ev.set()

    with pytest.raises(PausedError):
        analyzer.analyze_video(
            video_id="vid_p",
            source_path=src,
            source_sha256=src_hash,
            source=source,
            reuse_cfg=reuse_cfg,
            storage=storage,
            cache_manager=cache_mgr,
            cfg=cfg,
            on_progress=_pause_at_12,
            pause_event=pause_ev,
            checkpoint_interval_frames=5,
        )

    ckpt_dir = storage.analysis_checkpoint_dir("vid_p")
    a_info = analyzer.inspect_analysis_checkpoint(storage.task_temp_dir("vid_p"))
    assert a_info is not None
    assert 0 < a_info["committed_frames"] < source.frames
    assert (ckpt_dir / analyzer.ANALYSIS_CKPT_ROWS).stat().st_size == (
        a_info["committed_frames"] * analyzer._ROW_STRUCT.size
    )
    # 确认不再生成旧版 features_partial.bin
    assert not (ckpt_dir / "features_partial.bin").exists()

    resumed_summary = analyzer.analyze_video(
        video_id="vid_p",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_cfg,
        storage=storage,
        cache_manager=cache_mgr,
        cfg=cfg,
        checkpoint_interval_frames=5,
    )
    resumed_payload = analyzer.load_analysis_payload("vid_p", storage)

    assert not ckpt_dir.exists()
    assert resumed_summary["analysis_id"] == ref_summary["analysis_id"]
    assert resumed_summary["stats"] == ref_summary["stats"]
    assert resumed_summary["cached_frames_available"] == ref_summary["cached_frames_available"]
    assert resumed_payload["reps"] == ref_payload["reps"]
    assert resumed_payload["decisions"] == ref_payload["decisions"]
    assert resumed_payload["vs_prev"] == ref_payload["vs_prev"]
    assert "vs_rep" not in resumed_payload
    assert "threshold_tiers" not in resumed_payload
    # 校验缓存文件字节级完全一致
    assert (storage.cache_dir("vid_p") / "unique_frames.bin").read_bytes() == (
        ref_storage.cache_dir("vid_ref") / "unique_frames.bin"
    ).read_bytes()
    np.testing.assert_array_equal(
        np.load(storage.cache_dir("vid_p") / "frame_offsets.npy"),
        np.load(ref_storage.cache_dir("vid_ref") / "frame_offsets.npy"),
    )


def test_analyze_crash_tail_truncation_cache_degrade_and_key_invalidation(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    segments = [((40, 128, 128), 10), ((180, 90, 180), 10), ((90, 160, 110), 10)]
    src = _make_varied_video(tmp_path / "crash.mp4", cfg, segments, fps=24)
    src_hash = fast_file_hash(src)
    source = media.inspect_source(src, cfg=cfg)
    reuse_20 = reuse.ReuseConfig(strategy="reuse", strictness=20)
    reuse_60 = reuse.ReuseConfig(strategy="reuse", strictness=60)

    ref_storage = LocalStorage(tmp_path / "ref", tmp_path / "ref_out")
    ref_cache = analyzer.FrameCacheManager(ref_storage, cfg.max_frame_cache_gib)
    ref_20 = analyzer.analyze_video(
        video_id="r20",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_20,
        storage=ref_storage,
        cache_manager=ref_cache,
        cfg=cfg,
    )
    ref_60 = analyzer.analyze_video(
        video_id="r60",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_60,
        storage=ref_storage,
        cache_manager=ref_cache,
        cfg=cfg,
    )

    # 1. 注入 rows.bin 与 partial_unique_frames.bin 尾部脏字节后恢复 -> 精确一致
    s1 = LocalStorage(tmp_path / "s1", tmp_path / "s1_out")
    c1 = analyzer.FrameCacheManager(s1, cfg.max_frame_cache_gib)
    p1 = threading.Event()
    with pytest.raises(PausedError):
        analyzer.analyze_video(
            video_id="t1",
            source_path=src,
            source_sha256=src_hash,
            source=source,
            reuse_cfg=reuse_20,
            storage=s1,
            cache_manager=c1,
            cfg=cfg,
            on_progress=lambda d, _t: p1.set() if d >= 10 else None,
            pause_event=p1,
            checkpoint_interval_frames=4,
        )
    ck1 = s1.analysis_checkpoint_dir("t1")
    with (ck1 / analyzer.ANALYSIS_CKPT_ROWS).open("ab") as f:
        f.write(b"\xaa" * 17)
    with (ck1 / analyzer.ANALYSIS_CKPT_FRAMES).open("ab") as f:
        f.write(b"\xbb" * 123)
    res1 = analyzer.analyze_video(
        video_id="t1",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_20,
        storage=s1,
        cache_manager=c1,
        cfg=cfg,
        checkpoint_interval_frames=4,
    )
    assert res1["analysis_id"] == ref_20["analysis_id"]
    assert res1["cached_frames_available"] is True

    # 2. 删除 partial_unique_frames.bin 后恢复 -> 安全降级无缓存且不丢进度
    s2 = LocalStorage(tmp_path / "s2", tmp_path / "s2_out")
    c2 = analyzer.FrameCacheManager(s2, cfg.max_frame_cache_gib)
    p2 = threading.Event()
    with pytest.raises(PausedError):
        analyzer.analyze_video(
            video_id="t2",
            source_path=src,
            source_sha256=src_hash,
            source=source,
            reuse_cfg=reuse_20,
            storage=s2,
            cache_manager=c2,
            cfg=cfg,
            on_progress=lambda d, _t: p2.set() if d >= 10 else None,
            pause_event=p2,
            checkpoint_interval_frames=4,
        )
    (s2.analysis_checkpoint_dir("t2") / analyzer.ANALYSIS_CKPT_FRAMES).unlink()
    res2 = analyzer.analyze_video(
        video_id="t2",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_20,
        storage=s2,
        cache_manager=c2,
        cfg=cfg,
        checkpoint_interval_frames=4,
    )
    assert res2["analysis_id"] == ref_20["analysis_id"]
    assert res2["cached_frames_available"] is False

    # 3. 变动 strictness 后旧断点必须作废，避免阈值混拼
    s3 = LocalStorage(tmp_path / "s3", tmp_path / "s3_out")
    c3 = analyzer.FrameCacheManager(s3, cfg.max_frame_cache_gib)
    p3 = threading.Event()
    with pytest.raises(PausedError):
        analyzer.analyze_video(
            video_id="t3",
            source_path=src,
            source_sha256=src_hash,
            source=source,
            reuse_cfg=reuse_20,
            storage=s3,
            cache_manager=c3,
            cfg=cfg,
            on_progress=lambda d, _t: p3.set() if d >= 10 else None,
            pause_event=p3,
            checkpoint_interval_frames=4,
        )
    res3 = analyzer.analyze_video(
        video_id="t3",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_60,
        storage=s3,
        cache_manager=c3,
        cfg=cfg,
        checkpoint_interval_frames=4,
    )
    assert res3["analysis_id"] == ref_60["analysis_id"]

    # 4. 旧 schema_version=1/2 / adjacent / dual_rep 残留断点必须自动作废并忽略
    old_ck = s3.analysis_checkpoint_dir("t_old")
    old_ck.mkdir(parents=True, exist_ok=True)
    for bad_ver, bad_strat in ((1, "adjacent"), (2, "dual_rep")):
        atomic_record(
            old_ck / analyzer.ANALYSIS_CKPT_MANIFEST,
            {
                "schema_version": bad_ver,
                "analysis_key": "legacy",
                "strategy": bad_strat,
                "committed_frames": 10,
                "total_frames": source.frames,
            },
        )
        assert analyzer.inspect_analysis_checkpoint(s3.task_dir("t_old")) is None


def test_cache_pin_prevents_eviction_during_active_review(tmp_path: Path):
    storage = LocalStorage(tmp_path / "data", tmp_path / "out")
    # 总上限仅够 1 帧多一点
    frame_bytes = media.frame_bytes((160, 120))
    mgr = analyzer.FrameCacheManager(storage, max_cache_gib=(frame_bytes * 1.5) / (1024**3))
    mgr.register_cache("vidA", frame_bytes, 1)

    with mgr.pin_video("vidA"):
        with mgr._lock:
            idx = mgr._load_index()
            room_ok = mgr._ensure_room_locked(idx, frame_bytes, "vidB")
        assert room_ok is False
        assert "vidA" in mgr._load_index()["entries"]

    # 解锁后允许淘汰
    with mgr._lock:
        idx = mgr._load_index()
        room_ok = mgr._ensure_room_locked(idx, frame_bytes, "vidB")
        if room_ok:
            mgr._save_index(idx)
    assert room_ok is True
    assert "vidA" not in mgr._load_index()["entries"]


def test_batch_preanalysis_queue_exclusions_and_two_stage_off_confirm(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src_a = _make_varied_video(tmp_path / "a.mp4", cfg, [((30, 128, 128), 16), ((160, 90, 180), 16)])
    src_b = _make_varied_video(tmp_path / "b.mp4", cfg, [((60, 128, 128), 16), ((200, 150, 100), 16)])
    src_c = _make_varied_video(tmp_path / "c_direct.mp4", cfg, [((80, 128, 128), 24)])
    src_d = _make_varied_video(tmp_path / "d_off.mp4", cfg, [((100, 128, 128), 24)])

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    added = client.post("/api/videos", json={"paths": [str(src_a), str(src_b), str(src_c), str(src_d)]}).json()[
        "added"
    ]
    vid_a, vid_b, vid_c, vid_d = [item["video_id"] for item in added]

    # Legacy strategy 'adjacent' / 'dual_rep' auto-migrates to 'reuse'
    r_mig = client.patch(f"/api/videos/{vid_b}/config", json={"strategy": "adjacent"})
    assert r_mig.status_code == 200
    assert r_mig.json()["strategy"] == "reuse"
    client.patch(f"/api/videos/{vid_c}/config", json={"workflow_mode": "direct_3stage"})
    client.patch(f"/api/videos/{vid_d}/config", json={"workflow_mode": "two_stage", "strategy": "off"})

    # /api/queue/analyze 仅接管 A、B，排除 direct_3stage (C) 与 strategy=="off" (D)
    r = client.post("/api/queue/analyze")
    assert r.status_code == 200
    assert r.json()["started_analyze_ids"] == [vid_a, vid_b]
    assert r.json()["started_exec_ids"] == []

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        sa = client.get(f"/api/videos/{vid_a}/status").json()["status"]
        sb = client.get(f"/api/videos/{vid_b}/status").json()["status"]
        if sa == "analyzed" and sb == "analyzed":
            break
        time.sleep(0.05)

    assert client.get(f"/api/videos/{vid_a}/status").json()["status"] == "analyzed"
    assert client.get(f"/api/videos/{vid_b}/status").json()["status"] == "analyzed"
    assert client.get(f"/api/videos/{vid_c}/status").json()["status"] == "queued"
    assert client.get(f"/api/videos/{vid_d}/status").json()["status"] == "queued"

    # two_stage + strategy=="off" (D) 不应卡死在 queued：可直接 confirm 锁定并进入 GPU 队列跑完
    rc = client.post(f"/api/videos/{vid_d}/confirm")
    assert rc.status_code == 200
    assert rc.json()["confirmed"] is True
    rs = client.post(f"/api/videos/{vid_d}/start")
    assert rs.status_code == 200

    deadline = time.monotonic() + 30
    st_d = {}
    while time.monotonic() < deadline:
        st_d = client.get(f"/api/videos/{vid_d}/status").json()
        if st_d["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert st_d["status"] == "completed", st_d
    assert Path(st_d["output_path"]).is_file()

    # 两边队列都空时 /api/queue/start 返回 409？此时 C (direct_3stage) 仍待执行，先跑完 C 后再验证 409
    r_q1 = client.post("/api/queue/start")
    assert r_q1.status_code == 200
    assert r_q1.json()["started_exec_ids"] == [vid_c]
    assert r_q1.json()["started_analyze_ids"] == []
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if client.get(f"/api/videos/{vid_c}/status").json()["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert client.get(f"/api/videos/{vid_c}/status").json()["status"] == "completed"

    # 确认 A、B 后先不启动，当前 A/B 处于 analyzed（不可 exec 也不可 analyze），两边都空 -> 409
    assert client.post("/api/queue/start").status_code == 409


def test_service_analyze_pause_resume_cancel_restart_delete_and_concurrent_recalc(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    src_a = _make_varied_video(tmp_path / "a.mp4", cfg, [((30, 128, 128), 24), ((160, 90, 180), 24)])
    src_b = _make_varied_video(tmp_path / "b.mp4", cfg, [((60, 128, 128), 24), ((200, 150, 100), 24)])
    src_c = _make_varied_video(tmp_path / "c.mp4", cfg, [((90, 128, 128), 24), ((220, 120, 80), 24)])

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    added = client.post("/api/videos", json={"paths": [str(src_a), str(src_b), str(src_c)]}).json()["added"]
    vid_a, vid_b, vid_c = [item["video_id"] for item in added]

    # 先同步分析完 vid_a，用于后续“vid_b 分析期间并发 recalculate vid_a”
    assert client.post(f"/api/videos/{vid_a}/analyze").status_code == 200

    # 让 vid_b 分析稍慢以便确定性测试 pause / concurrent recalculate / worker 立即切换 vid_c
    orig_analyze = analyzer.analyze_video
    vid_b_entered = threading.Event()
    vid_b_release = threading.Event()

    def _controlled_analyze(**kwargs):
        if kwargs["video_id"] == vid_b and kwargs.get("pause_event") is not None:
            kwargs["checkpoint_interval_frames"] = 6
            vid_b_entered.set()
            orig_cb = kwargs.get("on_progress")

            def _slow_cb(done: int, total: int) -> None:
                if orig_cb:
                    orig_cb(done, total)
                if done >= 10:
                    vid_b_release.wait(timeout=5.0)

            kwargs["on_progress"] = _slow_cb
        return orig_analyze(**kwargs)

    monkeypatch.setattr(analyzer, "analyze_video", _controlled_analyze)

    r_q = client.post("/api/queue/analyze")
    assert r_q.status_code == 200
    assert r_q.json()["started_analyze_ids"] == [vid_b, vid_c]
    assert vid_b_entered.wait(timeout=10.0)

    # 1. vid_b 正在预分析时，拦截对 vid_b 自身的 recalculate (409)，同时允许并发 recalculate vid_a (200)
    assert client.post(f"/api/videos/{vid_b}/recalculate", json={"strictness": 40}).status_code == 409
    assert client.post(f"/api/videos/{vid_a}/recalculate", json={"strategy": "dual_rep", "strictness": 35}).status_code == 200

    # 2. 暂停 vid_b：Worker 立即释放并切到 vid_c 完成分析
    rp = client.post(f"/api/videos/{vid_b}/pause")
    assert rp.status_code == 200
    vid_b_release.set()

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        sb = client.get(f"/api/videos/{vid_b}/status").json()
        sc = client.get(f"/api/videos/{vid_c}/status").json()
        if sb["status"] == "paused_analyze" and sc["status"] == "analyzed":
            break
        time.sleep(0.05)

    sb = client.get(f"/api/videos/{vid_b}/status").json()
    assert sb["status"] == "paused_analyze"
    assert sb["paused_stage"] == "analyze"
    assert sb["analysis_resumable"] is True
    assert sb["resumable"] is True
    assert (sb["analysis_committed_frames"] or 0) > 0
    assert client.get(f"/api/videos/{vid_c}/status").json()["status"] == "analyzed"

    # 3. 模拟服务重启：把 queue.json 中 vid_b 改成 analyzing，新建服务实例应恢复为 paused_analyze + resumable=True
    q_path = svc.storage.data_dir / "queue.json"
    q_data = load_record(q_path)
    assert q_data is not None
    for item in q_data["items"]:
        if item["video_id"] == vid_b:
            item["status"] = "analyzing"
    atomic_record(q_path, q_data)

    svc2 = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    st_restarted = svc2.get_status(vid_b)
    assert st_restarted["status"] == "paused_analyze"
    assert st_restarted["paused_stage"] == "analyze"
    assert st_restarted["analysis_resumable"] is True
    assert st_restarted["resumable"] is True

    # 4. 取消任务即清除队列并彻底清理临时文件与断点（不再滞留 cancelled 状态）
    client2 = TestClient(create_app(svc2))
    r_cancel = client2.post(f"/api/videos/{vid_b}/cancel")
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"
    assert r_cancel.json()["removed"] is True
    assert client2.get(f"/api/videos/{vid_b}/status").status_code == 404
    assert not svc2.storage.task_dir(vid_b).exists()

    # 5. DELETE 移除任务时彻底清理目录
    monkeypatch.setattr(analyzer, "analyze_video", orig_analyze)
    assert client2.delete(f"/api/videos/{vid_c}").status_code == 200
    assert not svc2.storage.task_dir(vid_c).exists()


def test_strictness_zero_exact_reuse_and_zero_frame_cache_recalc(tmp_path: Path, monkeypatch):
    """脱离原分辨率 unique_frames.bin（max_frame_cache_gib=0 或已淘汰）后，
    strictness=0 仍靠 64-bit 哈希精确判定且 preview/recalculate 绝不回退 FFmpeg。
    """
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        max_frame_cache_gib=0.0,
    )
    # 0..7 完全相同，8..11 轻微亮度+1（非字节一致），12..19 回到 0..7 亮度
    segments = [
        ((50, 128, 128), 8),
        ((51, 128, 128), 4),
        ((50, 128, 128), 8),
    ]
    src = _make_varied_video(tmp_path / "exact0.mp4", cfg, segments, fps=24)
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    vid = client.post("/api/videos", json={"paths": [str(src)]}).json()["added"][0]["video_id"]
    an = client.post(f"/api/videos/{vid}/analyze").json()
    assert an["cached_frames_available"] is False
    # 不再生成旧版 features.bin / features_meta.json，仅保留轻量 vs_prev.npz
    assert not (svc.storage.task_dir(vid) / "features.bin").exists()
    assert not (svc.storage.task_dir(vid) / "features_meta.json").exists()
    assert svc.storage.vs_prev_path(vid).is_file()
    assert not svc.cache_manager.has_cache(vid, 20)

    # 禁止后续重算与预览调用 FFmpeg 解码
    def _forbid_ffmpeg(*_args, **_kwargs):
        raise AssertionError("vs_prev.npz 存在时严禁回退 FFmpeg 解码！")

    monkeypatch.setattr(media, "raw_reader", _forbid_ffmpeg)
    monkeypatch.setattr(media, "extract_frame_raw", _forbid_ffmpeg)

    prev0 = client.post(f"/api/videos/{vid}/recalculate/preview", json={"strictness": 0})
    assert prev0.status_code == 200
    pd = prev0.json()
    assert pd["approximate_frames"] == 0
    assert pd["exact_frames"] == 17  # 仅第 0、8、12 帧 infer，其余 17 帧字节完全一致
    assert pd["infer_frames"] == 3

    rc0 = client.post(f"/api/videos/{vid}/recalculate", json={"strictness": 0})
    assert rc0.status_code == 200
    rd = rc0.json()
    assert rd["stats"]["exact_frames"] == 17
    assert rd["stats"]["approximate_frames"] == 0
    assert rd["stats"]["infer_frames"] == 3
    assert rd["decisions"][0] == 1
    assert rd["decisions"][8] == 1
    assert rd["decisions"][12] == 1
    assert rd["decisions"][15] == 0

    # 邻帧指标纯读轻量 vs_prev.npz，零 FFmpeg 解码
    client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={"operations": [{"start": 8, "end": 8, "action": "reuse"}]},
    )
    m10 = client.get(f"/api/videos/{vid}/frames/10/metrics")
    assert m10.status_code == 200
    assert m10.json()["rep_index"] == 0
    assert m10.json()["vs_prev_score"] == 0.0
    assert m10.json()["prev_exact"] is True


def test_legacy_adjacent_migration_config_queue_and_api(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    atomic_record(
        cfg_path,
        {
            "data_dir": str(tmp_path / "data"),
            "output_dir": str(tmp_path / "out"),
            "strategy": "adjacent",
            "strictness": 20,
        },
    )
    loaded_cfg = config.load_app_config(cfg_path)
    assert loaded_cfg.strategy == "reuse"

    # 模拟遗留 queue.json
    storage = LocalStorage(loaded_cfg.data_path, loaded_cfg.output_path)
    src = _make_varied_video(tmp_path / "legacy.mp4", loaded_cfg, [((40, 128, 128), 12)])
    atomic_record(
        storage.data_dir / "queue.json",
        {
            "version": 1,
            "items": [
                {
                    "video_id": "legacy01",
                    "name": src.name,
                    "source_path": str(src),
                    "source_sha256": fast_file_hash(src),
                    "size_bytes": src.stat().st_size,
                    "meta": {
                        "width": 160,
                        "height": 120,
                        "fps": "24",
                        "frames": 12,
                        "duration_s": 0.5,
                        "default_scale": 4,
                        "colors": {},
                    },
                    "overrides": {"strategy": "adjacent", "strictness": 25},
                    "status": "queued",
                    "confirmed": False,
                    "revision": 0,
                    "analysis_summary": {"strategy": "adjacent"},
                    "output_path": None,
                    "error": None,
                    "progress": {},
                }
            ],
        },
    )
    svc = FrameScaleService(config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    assert svc.get_video("legacy01")["strategy"] == "reuse"

    client = TestClient(create_app(svc))
    r_cfg = client.patch("/api/config", json={"strategy": "adjacent"})
    assert r_cfg.status_code == 200
    assert r_cfg.json()["strategy"] == "reuse"

    r_cfg2 = client.patch("/api/config", json={"strategy": "dual_rep"})
    assert r_cfg2.status_code == 200
    assert r_cfg2.json()["strategy"] == "reuse"
