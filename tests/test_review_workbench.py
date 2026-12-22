from __future__ import annotations

import io
import time
from fractions import Fraction
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from framescale import config
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import identity
from framescale.service import FrameScaleService


def _make_segmented_video(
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


def _assert_reps_invariant(reps: list[int], decisions: list[int], strategy: str) -> None:
    assert decisions[0] == 1
    assert reps[0] == 0
    mapping = [[int(r), "infer" if int(d) == 1 else "reuse"] for r, d in zip(reps, decisions)]
    assert reuse.validate_mapping(mapping, len(reps), strategy) is True
    for i in range(1, len(reps)):
        assert reps[i] >= reps[i - 1]
        if decisions[i] == 1:
            assert reps[i] == i
        else:
            assert reps[i] < i
            assert decisions[reps[i]] == 1


def test_manual_overrides_invariants_undo_confirm_and_execute(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    # 3 distinct static segments: 0..7, 8..15, 16..23 (auto reps: 0, 8, 16)
    src = _make_segmented_video(
        tmp_path / "seg.mp4",
        cfg,
        [((30, 128, 128), 8), ((140, 100, 160), 8), ((220, 128, 128), 8)],
    )
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    vid = client.post("/api/videos", json={"paths": [str(src)]}).json()["added"][0]["video_id"]
    an = client.post(f"/api/videos/{vid}/analyze").json()
    assert an["manual_override_frames"] == 0
    assert an["decisions"][0] == 1
    assert an["decisions"][8] == 1
    assert an["decisions"][16] == 1
    assert an["decisions"][1] == 0
    assert an["decisions"][10] == 0
    _assert_reps_invariant(an["reps"], an["decisions"], an["strategy"])

    vs_prev_path = svc.storage.vs_prev_path(vid)
    vs_prev_before = vs_prev_path.read_bytes()

    # 1. Frame 0 protection: attempting [0, 0] and [0, 5] -> reuse keeps frame 0 as infer
    r0 = client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={"operations": [{"start": 0, "end": 0, "action": "reuse"}]},
    )
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["decisions"][0] == 1
    assert d0["reps"][0] == 0
    assert d0["manual_overrides"][0] == -1
    assert d0["manual_override_frames"] == 0

    r1 = client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={"operations": [{"start": 0, "end": 5, "action": "reuse"}]},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["decisions"][0] == 1
    assert d1["reps"][0] == 0
    assert d1["manual_overrides"][0] == -1
    _assert_reps_invariant(d1["reps"], d1["decisions"], d1["strategy"])

    # 2. Override representative frame 8 -> reuse: frames 8..15 must cascade to rep 0
    r2 = client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={"operations": [{"start": 8, "end": 8, "action": "reuse"}]},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["decisions"][8] == 0
    assert d2["manual_overrides"][8] == 0
    assert all(d2["reps"][i] == 0 for i in range(8, 16))
    assert d2["reps"][16] == 16
    assert d2["manual_override_frames"] == 1
    _assert_reps_invariant(d2["reps"], d2["decisions"], d2["strategy"])

    # 邻帧指标 for frame 10 (exact match with frame 9, next frame 11 also identical)
    m10 = client.get(f"/api/videos/{vid}/frames/10/metrics")
    assert m10.status_code == 200
    m10_data = m10.json()
    assert m10_data["rep_index"] == 0
    assert m10_data["prev_exact"] is True
    assert m10_data["vs_prev_score"] == 0.0
    assert m10_data["vs_next_score"] == 0.0
    assert m10_data["min_adjacent_score"] == 0.0
    assert "vs_rep" not in m10_data

    # 3. Override middle reuse frame 12 -> infer: frames 12..15 must now point to rep 12
    r3 = client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={"operations": [{"start": 12, "end": 12, "action": "infer"}]},
    )
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["decisions"][12] == 1
    assert d3["manual_overrides"][12] == 1
    assert all(d3["reps"][i] == 12 for i in range(12, 16))
    assert all(d3["reps"][i] == 0 for i in range(0, 12))
    assert d3["manual_override_frames"] == 2
    assert d3["stats"]["manual_override_frames"] == 2
    assert d3["stats"]["infer_frames"] == sum(d3["decisions"])
    assert d3["stats"]["reuse_frames"] == 24 - sum(d3["decisions"])
    _assert_reps_invariant(d3["reps"], d3["decisions"], d3["strategy"])

    m12 = client.get(f"/api/videos/{vid}/frames/12/metrics").json()
    assert m12["manual_override"] == "infer"

    # 4. Confirm produces plan.json with exact overridden mapping & sha256, and executes cleanly
    c_resp = client.post(f"/api/videos/{vid}/confirm")
    assert c_resp.status_code == 200
    c_data = c_resp.json()
    plan = client.get(f"/api/videos/{vid}/plan").json()
    expected_mapping = [
        [int(r), "infer" if int(d) == 1 else "reuse"]
        for r, d in zip(d3["reps"], d3["decisions"])
    ]
    assert plan["mapping"] == expected_mapping
    assert plan["analysis_spec"]["mapping_sha256"] == identity(expected_mapping)
    assert c_data["mapping_sha256"] == identity(expected_mapping)
    assert plan["analysis_id"] == identity(plan["analysis_spec"])
    assert plan["analysis_id"] == d3["analysis_id"]

    # Confirm MUST NOT auto-start execution
    assert client.get(f"/api/videos/{vid}/status").json()["status"] == "confirmed"

    # Execute overridden plan with MockUpscaleBackend
    exec_res = pipeline.execute_plan(plan, MockUpscaleBackend(cfg), cfg=cfg)
    assert exec_res.output_path.is_file()
    assert exec_res.infer_frames == sum(d3["decisions"])
    assert src.is_file()

    # 5. Editing overrides while confirmed auto-unconfirms and deletes old plan.json
    r_clear = client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={"operations": [{"start": 12, "end": 12, "action": "clear"}]},
    )
    assert r_clear.status_code == 200
    assert r_clear.json()["manual_override_frames"] == 1
    assert client.get(f"/api/videos/{vid}/status").json()["confirmed"] is False
    assert client.get(f"/api/videos/{vid}/status").json()["status"] == "analyzed"
    assert not svc.storage.plan_path(vid).exists()

    # 6. replace_all restores exact snapshot (undo/redo contract)
    r_rep = client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={
            "operations": [{"start": 10, "end": 11, "action": "infer"}],
            "replace_all": True,
        },
    )
    assert r_rep.status_code == 200
    d_rep = r_rep.json()
    assert d_rep["manual_override_frames"] == 2
    assert d_rep["manual_overrides"][8] == -1
    assert d_rep["decisions"][8] == 1
    assert d_rep["manual_overrides"][10] == 1
    assert d_rep["manual_overrides"][11] == 1

    # 7. reset clears all manual overrides
    r_rst = client.post(f"/api/videos/{vid}/analysis/overrides", json={"reset": True})
    assert r_rst.status_code == 200
    assert r_rst.json()["manual_override_frames"] == 0
    assert all(x == -1 for x in r_rst.json()["manual_overrides"])

    # 8. Recalculate clears existing manual overrides and keeps original vs_prev.npz intact
    client.post(
        f"/api/videos/{vid}/analysis/overrides",
        json={"operations": [{"start": 2, "end": 4, "action": "infer"}]},
    )
    assert client.get(f"/api/videos/{vid}/analysis").json()["manual_override_frames"] == 3

    # Evict raw unique_frames.bin cache; recalc & metrics must STILL work via vs_prev.npz
    svc.cache_manager.evict_video(vid)
    assert not svc.cache_manager.has_cache(vid, 24)

    prev = client.post(
        f"/api/videos/{vid}/recalculate/preview",
        json={"strategy": "reuse", "strictness": 25},
    )
    assert prev.status_code == 200
    recalc = client.post(
        f"/api/videos/{vid}/recalculate",
        json={"strategy": "reuse", "strictness": 25},
    )
    assert recalc.status_code == 200
    rc_data = recalc.json()
    assert rc_data["strategy"] == "reuse"
    assert rc_data["manual_override_frames"] == 0
    assert all(x == -1 for x in rc_data["manual_overrides"])
    assert rc_data["stats"]["infer_frames"] == prev.json()["infer_frames"]
    assert rc_data["stats"]["reuse_frames"] == prev.json()["reuse_frames"]
    assert vs_prev_path.read_bytes() == vs_prev_before


def test_edit_strictness_while_waiting_review_updates_queue_config(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    src = _make_segmented_video(
        tmp_path / "strictness.mp4",
        cfg,
        [((30, 128, 128), 8), ((140, 100, 160), 8), ((220, 128, 128), 8)],
    )
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    vid = client.post(
        "/api/videos",
        json={
            "paths": [str(src)],
            "overrides": {"strategy": "dual_rep", "strictness": 20},
        },
    ).json()["added"][0]["video_id"]
    assert client.post(f"/api/videos/{vid}/analyze").status_code == 200
    waiting = client.get(f"/api/videos/{vid}").json()
    assert waiting["status"] == "analyzed"
    assert waiting["config"]["strictness"] == 20

    resp = client.patch(
        f"/api/videos/{vid}/config",
        json={"strategy": "dual_rep", "strictness": 0},
    )
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["status"] == "analyzed"
    assert updated["strictness"] == 0
    assert updated["config"]["strictness"] == 0

    listed = client.get("/api/videos").json()
    queue_item = next(item for item in listed if item["video_id"] == vid)
    assert queue_item["strictness"] == 0
    assert queue_item["config"]["strictness"] == 0

    # 验证旧版 analysis.json 缺失 slow_ratio 字段时可从 thresholds 反推
    summary = svc.storage.load_analysis(vid)
    assert summary is not None
    legacy_summary = dict(summary)
    legacy_summary.pop("slow_ratio", None)
    legacy_summary["thresholds"] = {"block_mae": 0.6, "slow_block_mae": 0.4}
    svc.storage.save_analysis(vid, legacy_summary)
    loaded = client.get(f"/api/videos/{vid}/analysis").json()
    assert loaded["slow_ratio"] == pytest.approx(0.6667, abs=1e-4)


def test_frame_preview_resize_webp_cache_and_prefetch(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    assert cfg.frame_image_lru_size == 512
    src = _make_segmented_video(
        tmp_path / "preview.mp4",
        cfg,
        [((50, 128, 128), 10), ((180, 90, 180), 10)],
        size=(160, 120),
    )
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    vid = client.post("/api/videos", json={"paths": [str(src)]}).json()["added"][0]["video_id"]
    assert client.post(f"/api/videos/{vid}/analyze").status_code == 200

    # Resize + WebP + Cache-Control header
    r_webp = client.get(
        f"/api/videos/{vid}/frame",
        params={"index": 2, "format": "webp", "max_width": 80, "quality": 75},
    )
    assert r_webp.status_code == 200
    assert r_webp.headers["content-type"] == "image/webp"
    assert "max-age=3600" in r_webp.headers.get("cache-control", "")
    im = Image.open(io.BytesIO(r_webp.content))
    assert im.width == 80
    assert im.height == 60

    # Prefetch queues frames and reports already_cached on repeat
    pf1 = client.post(
        f"/api/videos/{vid}/frames/prefetch",
        json={"indices": [0, 1, 2, 10, 11, 12], "format": "jpeg", "max_width": 80, "quality": 75},
    )
    assert pf1.status_code == 200
    body1 = pf1.json()
    assert body1["queued"] >= 1

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        pf2 = client.post(
            f"/api/videos/{vid}/frames/prefetch",
            json={"indices": [0, 1, 2, 10, 11, 12], "format": "jpeg", "max_width": 80, "quality": 75},
        ).json()
        if pf2["already_cached"] == 6:
            break
        time.sleep(0.05)
    assert pf2["already_cached"] == 6
    assert pf2["queued"] == 0


def _make_bframe_video(
    path: Path,
    cfg: config.AppConfig,
    *,
    size: tuple[int, int] = (320, 240),
    fps: int = 24,
    seconds: int = 3,
    gop: int = 24,
    b_frames: int = 3,
) -> Path:
    from framescale.common import command

    command(
        [
            *media.ffmpeg_base(cfg),
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s={size[0]}x{size[1]}:r={fps}:d={seconds}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            "-g",
            str(gop),
            "-bf",
            str(b_frames),
            "-refs",
            "4",
            str(path),
        ]
    )
    return path


def test_resident_decoder_bframes_byte_exact_idle_evict_and_windows_unlock(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
    )
    assert cfg.frame_image_lru_max_mib == 200
    assert cfg.preview_decoder_idle_s == 120.0
    assert cfg.preview_decoder_max_open == 4
    assert media.pyav_available() is True

    src_path = _make_bframe_video(tmp_path / "bframes.mp4", cfg)
    source = media.inspect_source(src_path, cfg=cfg)
    assert source.frames == 72
    assert (source.stream.get("has_b_frames") or 0) > 0

    pool = media.ResidentFrameDecoderPool(idle_timeout_s=0.15, max_open=2)
    try:
        # 覆盖首帧、GOP 边界、顺序 +1 步进、跨 GOP 随机跳转、回跳与末尾 B 帧
        test_order = [0, 1, 2, 3, 23, 24, 25, 47, 48, 70, 71, 50, 12, 13, 14, 0, 71]
        for idx in test_order:
            got = pool.extract_frame("vid-b", src_path, source, idx, cfg=cfg)
            ref = media.extract_frame_raw(src_path, source, idx, cfg=cfg)
            assert got == ref, f"B-frame video mismatch at frame {idx}"

        assert pool.active_count() == 1
        assert pool.has_decoder("vid-b") is True

        # max_open LRU 淘汰
        src2 = _make_bframe_video(tmp_path / "bframes2.mp4", cfg, seconds=1)
        src3 = _make_bframe_video(tmp_path / "bframes3.mp4", cfg, seconds=1)
        s2 = media.inspect_source(src2, cfg=cfg)
        s3 = media.inspect_source(src3, cfg=cfg)
        pool.extract_frame("vid-2", src2, s2, 0, cfg=cfg)
        pool.extract_frame("vid-3", src3, s3, 0, cfg=cfg)
        assert pool.active_count() == 2
        assert pool.has_decoder("vid-b") is False
        assert pool.has_decoder("vid-2") is True
        assert pool.has_decoder("vid-3") is True

        # 空闲超时自动回收（显式传入未来时间戳，避免与后台回收线程竞态）
        evicted = pool.evict_idle(now=time.monotonic() + 1.0)
        assert evicted == 2
        assert pool.active_count() == 0

        # 主动释放后无文件锁残留（Windows 下可立即重命名）
        pool.extract_frame("vid-lock", src_path, source, 10, cfg=cfg)
        assert pool.has_decoder("vid-lock") is True
        assert pool.release("vid-lock") is True
        assert pool.active_count() == 0
        renamed = tmp_path / "bframes_renamed.mp4"
        src_path.rename(renamed)
        assert renamed.is_file()
    finally:
        pool.close()


def test_resident_decoder_falls_back_to_ffmpeg_when_pyav_fails(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
    )
    src_path = _make_bframe_video(tmp_path / "fallback.mp4", cfg, seconds=1)
    source = media.inspect_source(src_path, cfg=cfg)

    called_ffmpeg: list[int] = []
    orig_extract = media.extract_frame_raw

    def _spy_ffmpeg(path, src, index, *, cfg=None):
        called_ffmpeg.append(index)
        return orig_extract(path, src, index, cfg=cfg)

    monkeypatch.setattr(media, "extract_frame_raw", _spy_ffmpeg)
    monkeypatch.setattr(media, "pyav_available", lambda: False)

    pool = media.ResidentFrameDecoderPool()
    try:
        raw = pool.extract_frame("vid-fb", src_path, source, 5, cfg=cfg)
        assert len(raw) == media.frame_bytes(source.size)
        assert called_ffmpeg == [5]
        assert pool.active_count() == 0
    finally:
        pool.close()


def test_frame_image_lru_byte_budget_exceeds_legacy_count_and_evicts_oldest(tmp_path: Path):
    from framescale import analyzer
    from framescale.storage import LocalStorage

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        frame_image_lru_max_mib=2,
    )
    storage = LocalStorage(cfg.data_path, cfg.output_path)
    cache_mgr = analyzer.FrameCacheManager(storage, 0.0)
    srv = analyzer.FrameImageServer(cache_mgr, cfg, max_bytes=1200)
    try:
        # 1) 小字节预算：写入 4 帧（每帧 500 B），总字节应被限制在 <= 1200 B 且最旧的 0、1 被淘汰
        with srv._lock:
            for i in range(4):
                srv._store_lru_locked(("v1", "idx", i, "jpeg", 1280, 82), b"x" * 500)
            assert len(srv._lru) == 2
            assert srv._total_bytes == 1000
            assert ("v1", "idx", 0, "jpeg", 1280, 82) not in srv._lru
            assert ("v1", "idx", 1, "jpeg", 1280, 82) not in srv._lru
            assert ("v1", "idx", 2, "jpeg", 1280, 82) in srv._lru
            assert ("v1", "idx", 3, "jpeg", 1280, 82) in srv._lru
        stats = srv.cache_stats()
        assert stats["entries"] == 2
        assert stats["bytes"] == 1000

        # 2) 大字节预算：可轻松缓存超过旧 512 条硬上限（验证不再卡死在 512）
        srv_big = analyzer.FrameImageServer(cache_mgr, cfg, max_bytes=10 * 1024 * 1024)
        try:
            with srv_big._lock:
                for i in range(700):
                    srv_big._store_lru_locked(("v2", "idx", i, "jpeg", 1280, 82), b"y" * 200)
            stats_big = srv_big.cache_stats()
            assert stats_big["entries"] == 700
            assert stats_big["bytes"] == 700 * 200
        finally:
            srv_big.close()
    finally:
        srv.close()


def test_frame_image_server_preempts_stale_request_and_api_release(tmp_path: Path):
    import threading
    from framescale import analyzer
    from framescale.storage import LocalStorage

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
    )
    src_path = _make_bframe_video(tmp_path / "preempt.mp4", cfg, seconds=1)
    source = media.inspect_source(src_path, cfg=cfg)
    storage = LocalStorage(cfg.data_path, cfg.output_path)
    cache_mgr = analyzer.FrameCacheManager(storage, 0.0)

    started_first = threading.Event()
    release_first = threading.Event()
    aborted_indices: list[int] = []

    class _SlowDecoderPool:
        def extract_frame_image(
            self,
            video_id,
            path,
            src,
            index,
            *,
            fmt="jpeg",
            quality=85,
            max_width=None,
            fast_resize=True,
            cfg=None,
            should_abort=None,
        ):
            if index == 1:
                started_first.set()
                deadline = time.monotonic() + 2.0
                while not release_first.is_set() and time.monotonic() < deadline:
                    if should_abort is not None and should_abort():
                        aborted_indices.append(index)
                        raise media.DecodeAbortedError("aborted")
                    time.sleep(0.01)
            return f"frame-{index}".encode("ascii")

        def release(self, video_id):
            return True

        def close(self):
            return None

    srv = analyzer.FrameImageServer(cache_mgr, cfg, decoder_pool=_SlowDecoderPool())
    try:
        outcomes: dict[int, object] = {}

        def _req(idx: int):
            try:
                outcomes[idx] = srv.get_frame_image(
                    video_id="vp",
                    source_path=src_path,
                    source=source,
                    index=idx,
                )
            except analyzer.RequestSupersededError:
                outcomes[idx] = "SUPERSEDED"

        t1 = threading.Thread(target=_req, args=(1,))
        t1.start()
        assert started_first.wait(timeout=1.0)

        t2 = threading.Thread(target=_req, args=(10,))
        t2.start()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        release_first.set()

        assert outcomes[1] == "SUPERSEDED"
        assert aborted_indices == [1]
        assert outcomes[10] == b"frame-10"
    finally:
        srv.close()

    # API 联动：获取帧后打开常驻句柄，调用 /preview/release 与删除任务后释放干净
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    try:
        vid = client.post("/api/videos", json={"paths": [str(src_path)]}).json()["added"][0]["video_id"]
        assert client.post(f"/api/videos/{vid}/analyze").status_code == 200
        # 驱逐磁盘缓存，确保走常驻解码器路径
        svc.cache_manager.evict_video(vid)
        r_frame = client.get(f"/api/videos/{vid}/frame", params={"index": 5, "max_width": 160, "quality": 80})
        assert r_frame.status_code == 200
        assert svc.decoder_pool.has_decoder(vid) is True

        r_rel = client.post(f"/api/videos/{vid}/preview/release")
        assert r_rel.status_code == 200
        assert r_rel.json()["released"] is True
        assert svc.decoder_pool.has_decoder(vid) is False

        # 幂等再次释放
        r_rel2 = client.post(f"/api/videos/{vid}/preview/release")
        assert r_rel2.status_code == 200
        assert r_rel2.json()["released"] is False

        # 验证移除任务也会释放句柄
        assert client.get(f"/api/videos/{vid}/frame", params={"index": 6, "max_width": 160, "quality": 80}).status_code == 200
        assert svc.decoder_pool.has_decoder(vid) is True
        assert client.delete(f"/api/videos/{vid}").status_code == 200
        assert svc.decoder_pool.has_decoder(vid) is False
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_review_frontend_latest_wins_and_loading_debounce_contract():
    review_js = (Path(__file__).resolve().parent.parent / "frontend" / "js" / "review.js").read_text(encoding="utf-8")
    api_js = (Path(__file__).resolve().parent.parent / "frontend" / "js" / "api.js").read_text(encoding="utf-8")

    assert "AbortController" in review_js
    assert "loadForeground" in review_js
    assert "loadScrub" in review_js
    assert "pendingFgIdx" in review_js
    assert "SCRUB_INFLIGHT_TIMEOUT_MS" in review_js
    assert "pausePrefetch" in review_js
    assert "LOADING_DEBOUNCE_MS" in review_js
    assert "rebuildTimelineStaticLayers" in review_js
    assert "tlCache" in review_js
    assert "if (sizeChanged)" in review_js
    assert "mainDisplayedIdx" in review_js
    assert "releasePreviewDecoder" in review_js
    assert "releasePreviewDecoderBeacon" in api_js
    assert "/preview/release" in api_js
    assert "pagehide" in review_js


def test_review_timeline_layout_dual_curves_range_bar_and_strip_pan_contract():
    root = Path(__file__).resolve().parent.parent
    index_html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    styles_css = (root / "frontend" / "styles.css").read_text(encoding="utf-8")
    review_js = (root / "frontend" / "js" / "review.js").read_text(encoding="utf-8")
    app_js = (root / "frontend" / "js" / "app.js").read_text(encoding="utf-8")

    # 1. Quick Scan removed completely across HTML / CSS / JS
    for dead in ("btnRvQuickScan", "quickScanModal", "qs-modal", "快速过一遍", "归一化变化率", "全局 MAE", "optDiscardCkpt"):
        assert dead not in index_html, f"unexpected {dead} in index.html"
        assert dead not in styles_css, f"unexpected {dead} in styles.css"
        assert dead not in review_js, f"unexpected {dead} in review.js"
        assert dead not in app_js, f"unexpected {dead} in app.js"

    # 2. Timeline breathing room, taller panel, dual curves & range scrollbar
    panel_block = styles_css.split(".rv-timeline-panel {", 1)[1].split("}", 1)[0]
    assert "clamp(270px, 38vh, 380px)" in panel_block
    wrap_block = styles_css.split(".rv-timeline-wrap {", 1)[1].split("}", 1)[0]
    assert "border: 1px solid var(--border);" in wrap_block
    assert "border-radius: 6px;" in wrap_block
    assert "overflow: visible;" in wrap_block
    assert 'id="rvRangeBar"' in index_html
    assert 'id="rvRangeThumb"' in index_html
    assert 'data-range-handle="left"' in index_html
    assert 'data-range-handle="right"' in index_html
    assert "vs 上一帧" in index_html
    assert "min(上一帧, 下一帧)" in index_html
    assert "rowSplitMenu" in index_html
    assert "btn-review-done" in app_js

    # 3. 60fps local recomputation (zero HTTP preview on input) & fixed Y range during slider drag
    assert "computeLocalClassification" in review_js
    assert "recalculatePreview" not in review_js
    assert "const FIXED_UPPER_Y_MAX = 110;" in review_js
    assert "const FIXED_LOWER_Y_MAX = 110;" in review_js
    assert "updateYScaleButtons" not in review_js
    assert 'id="rvSlowRatioSlider"' in index_html
    assert 'min="0.1" max="1" step="0.01"' in index_html
    assert 'id="optSlowRatio"' in index_html
    assert "drawSubPlot(" in review_js

    # 4. 80% zoom-out left alignment, strip pan disabled (range bar handles panning), scrub lock & edge auto-pan
    assert "const maxSpan = Math.max(state.totalFrames, Math.floor(state.totalFrames * 1.25));" in review_js
    assert "Math.max(80, Math.min(100, Math.round((totalFrames / span) * 100)))" in review_js
    assert "if (span >= totalFrames) return 0;" in review_js
    assert "ctrlPressed" not in review_js
    assert "strip-pan-pending" not in review_js
    assert "STRIP_PAN_THRESHOLD_PX" not in review_js
    assert "const startScrub = (e) => {" in review_js
    assert "stepEdgeAutoPan" in review_js
    assert "syncRangeScrollbar" in review_js
    assert 'window.addEventListener("blur"' in review_js


def test_pyav_decoder_threads_and_gop_frame_lru_cache(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
    )
    src_path = _make_bframe_video(tmp_path / "gop_cache.mp4", cfg, size=(320, 240), seconds=2, gop=48, b_frames=3)
    source = media.inspect_source(src_path, cfg=cfg)
    assert source.frames == 48

    # 1) 验证多线程配置（thread_type=AUTO, thread_count=0）与同 GOP 回退命中内存（零 seek、逐字节一致）
    sig = media.ResidentFrameDecoderPool._file_sig(src_path)
    dec = media._PyAVFrameDecoder(src_path, source, sig, max_frame_cache_bytes=64 * 1024 * 1024)
    try:
        assert dec._codec_ctx is not None
        assert str(dec._codec_ctx.thread_type).endswith("AUTO")
        assert int(dec._codec_ctx.thread_count) == 0

        # 解到第 35 帧后，沿途 0..35 均已进入活跃 GOP LRU 缓存
        f35 = dec.decode_frame_raw(35)
        assert f35 == media.extract_frame_raw(src_path, source, 35, cfg=cfg)
        stats = dec.frame_cache_stats()
        assert stats["entries"] >= 30

        seek_calls = 0
        orig_seek = dec._seek_and_decode

        def _spy_seek(*args, **kwargs):
            nonlocal seek_calls
            seek_calls += 1
            return orig_seek(*args, **kwargs)

        dec._seek_and_decode = _spy_seek  # type: ignore[method-assign]

        # 同 GOP 连续回退 -1 帧：必须全部命中内存、零 seek、且逐字节精确
        for idx in (34, 33, 32, 30, 25, 20):
            assert dec.decode_frame_raw(idx) == media.extract_frame_raw(src_path, source, idx, cfg=cfg)
        assert seek_calls == 0

        # 命中缓存后继续向后解码第 36 帧：游标未受回退命中污染，仍零 seek 顺序步进
        assert dec.decode_frame_raw(36) == media.extract_frame_raw(src_path, source, 36, cfg=cfg)
        assert seek_calls == 0
    finally:
        dec.close()

    # 关闭解码器后内存缓存必须彻底释放
    assert dec.frame_cache_stats()["entries"] == 0
    assert dec.frame_cache_stats()["bytes"] == 0

    # 2) 验证字节预算严格封顶（小预算自动淘汰最旧帧）
    one_frame_bytes = media.frame_bytes(source.size)
    dec_small = media._PyAVFrameDecoder(src_path, source, sig, max_frame_cache_bytes=one_frame_bytes * 4)
    try:
        dec_small.decode_frame_raw(20)
        st = dec_small.frame_cache_stats()
        assert st["bytes"] <= one_frame_bytes * 4
        assert st["entries"] <= 4
    finally:
        dec_small.close()


def test_frame_cache_manager_negative_cache_skips_redundant_stats(tmp_path: Path, monkeypatch):
    from framescale import analyzer
    from framescale.storage import LocalStorage

    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
    )
    storage = LocalStorage(cfg.data_path, cfg.output_path)
    cm = analyzer.FrameCacheManager(storage, 1.0)

    stat_calls = 0
    orig_stat = Path.stat

    def _spy_stat(self, *args, **kwargs):
        nonlocal stat_calls
        s = str(self)
        if "frame_offsets.npy" in s or "unique_frames.bin" in s:
            stat_calls += 1
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _spy_stat)

    # 首次查询触发 stat 并写入负缓存；后续 50 次查询（含 get_frame_offset / read_frame_with_offset / has_cache）必须零 stat
    for i in range(50):
        assert cm.get_frame_offset("vid-miss", i) is None
        assert cm.read_frame_with_offset("vid-miss", i, 1024) is None
        assert cm.has_cache("vid-miss", 10) is False
    assert stat_calls == 1

    # register_cache 后必须失效负缓存，允许立即读到新写入的缓存
    import numpy as np

    cache_dir = storage.cache_dir("vid-miss")
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "unique_frames.bin").write_bytes(b"A" * 16)
    np.save(cache_dir / "frame_offsets.npy", np.array([0, 0, 8], dtype=np.int64))
    cm.register_cache("vid-miss", 16, 3)

    assert cm.has_cache("vid-miss", 3) is True
    assert cm.get_frame_offset("vid-miss", 2) == 8

    # evict_video 后重新进入负缓存，后续查询不再触发 stat
    cm.evict_video("vid-miss")
    before = stat_calls
    for i in range(10):
        assert cm.get_frame_offset("vid-miss", i) is None
        assert cm.read_frame_with_offset("vid-miss", i, 8) is None
        assert cm.has_cache("vid-miss", 3) is False
    assert stat_calls == before
