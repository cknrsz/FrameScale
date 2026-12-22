"""快速文件指纹、轻量入队探测、异步缩略图与批处理后置深度探测单元测试。"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from framescale import config
from framescale import media
from framescale.backend import MockUpscaleBackend
from framescale.common import MediaError, command, fast_file_hash, sha256
from framescale.service import FrameScaleService


def _make_video(path: Path, *, bframes: int = 2, duration: float = 2.0, fps: int = 24, size: str = "160x120") -> Path:
    cfg = config.AppConfig()
    command(
        [
            cfg.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={size}:rate={fps}:duration={duration}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "ultrafast",
            "-g",
            "12",
            "-bf",
            str(bframes),
            str(path),
        ]
    )
    return path


def test_fast_file_hash_small_file_detects_any_byte_change(tmp_path: Path):
    p = tmp_path / "small.bin"
    data = bytearray(b"A" * 2048)
    p.write_bytes(data)
    h1 = fast_file_hash(p, chunk_size=1024)
    assert len(h1) == 64
    assert h1 != sha256(p)

    # 修改中间字节
    data[1024] = ord("B")
    p.write_bytes(data)
    h2 = fast_file_hash(p, chunk_size=1024)
    assert h2 != h1


def test_fast_file_hash_large_file_samples_size_head_mid_tail(tmp_path: Path):
    chunk = 64
    p = tmp_path / "large.bin"
    buf = bytearray(b"\x11" * (chunk * 10))
    p.write_bytes(buf)
    base = fast_file_hash(p, chunk_size=chunk)

    # 改头部
    head_buf = bytearray(buf)
    head_buf[0] = 0x22
    p.write_bytes(head_buf)
    assert fast_file_hash(p, chunk_size=chunk) != base

    # 改中部
    mid_buf = bytearray(buf)
    mid_buf[(len(mid_buf) - chunk) // 2 + 5] = 0x33
    p.write_bytes(mid_buf)
    assert fast_file_hash(p, chunk_size=chunk) != base

    # 改尾部
    tail_buf = bytearray(buf)
    tail_buf[-1] = 0x44
    p.write_bytes(tail_buf)
    assert fast_file_hash(p, chunk_size=chunk) != base

    # 改未抽样区域但保持大小不变时结果一致（确认确为抽样）
    unsampled_buf = bytearray(buf)
    unsampled_buf[chunk + 10] = 0x55
    p.write_bytes(unsampled_buf)
    assert fast_file_hash(p, chunk_size=chunk) == base

    # 改变大小必然改变指纹
    p.write_bytes(buf + b"\x11")
    assert fast_file_hash(p, chunk_size=chunk) != base


def test_inspect_source_packet_probe_matches_frame_rows_with_bframes(tmp_path: Path):
    cfg = config.AppConfig()
    vid = _make_video(tmp_path / "bframes.mp4", bframes=2, duration=2.0, fps=24)

    source = media.inspect_source(vid, cfg=cfg)
    rows = media.frame_rows(vid, cfg=cfg)

    expected_pts = tuple(row["pts"] for row in rows)
    expected_kf = tuple(i for i, row in enumerate(rows) if row.get("key_frame"))

    assert source.frames == len(rows) == 48
    assert source.pts == expected_pts
    assert source.keyframes == expected_kf
    # 校验抽帧与 raw_reader_from 仍完全兼容
    f15 = media.extract_frame_raw(vid, source, 15, cfg=cfg)
    assert len(f15) == media.frame_bytes(source.size)
    with media.raw_reader_from(vid, source, start_frame=15, count=5, cfg=cfg) as pipe:
        frames = [media.read_frame(pipe, media.frame_bytes(source.size)) for _ in range(5)]
        assert frames[0] == f15


def test_timing_packets_rejects_vfr_and_nonzero_start():
    from fractions import Fraction

    stream = {"time_base": "1/24000", "start_pts": 0, "duration_ts": 3000}
    # 正常 CFR
    media.timing_packets(
        stream,
        [
            {"pts": 0, "duration": 1000, "key_frame": True},
            {"pts": 1000, "duration": 1000, "key_frame": False},
            {"pts": 2000, "duration": 1000, "key_frame": False},
        ],
        Fraction(24, 1),
    )
    # VFR 间隔
    with pytest.raises(MediaError):
        media.timing_packets(
            stream,
            [
                {"pts": 0, "duration": 1000, "key_frame": True},
                {"pts": 1500, "duration": 1000, "key_frame": False},
                {"pts": 2000, "duration": 1000, "key_frame": False},
            ],
            Fraction(24, 1),
        )
    # 非零起始 PTS
    with pytest.raises(MediaError):
        media.timing_packets(
            {**stream, "start_pts": 1000},
            [{"pts": 1000, "duration": 1000, "key_frame": True}],
            Fraction(24, 1),
        )


def _wait_until(predicate, timeout: float = 15.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_inspect_source_light_skips_packet_rows_and_validates_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = config.AppConfig()
    vid = _make_video(tmp_path / "light.mp4", bframes=2, duration=1.5, fps=24)

    def _forbid_packet_rows(*args, **kwargs):
        raise AssertionError("轻量探测不应调用 packet_rows")

    monkeypatch.setattr(media, "packet_rows", _forbid_packet_rows)
    light = media.inspect_source_light(vid, cfg=cfg)
    assert light.probed is False
    assert light.pts == ()
    assert light.keyframes == ()
    assert light.size == (160, 120)
    assert light.frames == 36

    # 用轻量 Media 生成缩略图应走快速 seek 且正常落盘
    thumb = tmp_path / "thumb.jpg"
    media.generate_thumbnail(vid, light, thumb, width=120, cfg=cfg)
    assert thumb.is_file() and thumb.stat().st_size > 100

    # 流级校验仍生效（如非 yuv420p）
    bad_info = {
        "streams": [
            {
                "codec_type": "video",
                "width": 160,
                "height": 120,
                "pix_fmt": "yuv444p",
                "field_order": "progressive",
                "avg_frame_rate": "24/1",
                "r_frame_rate": "24/1",
                "disposition": {"attached_pic": 0},
            }
        ],
        "format": {},
    }
    monkeypatch.setattr(media, "describe", lambda *a, **kw: bad_info)
    with pytest.raises(MediaError, match="yuv420p"):
        media.inspect_source_light(vid, cfg=cfg)


def test_service_add_videos_is_lightweight_and_thumbnail_async(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    vid = _make_video(tmp_path / "enqueue.mp4", bframes=2, duration=1.0, fps=24)
    svc = FrameScaleService(cfg, backend_factory=lambda c: MockUpscaleBackend())
    sub = svc.subscribe()

    def _forbid_deep_probe(*args, **kwargs):
        raise AssertionError("add_videos 不应执行包级深度探测")

    monkeypatch.setattr(media, "inspect_source", _forbid_deep_probe)
    monkeypatch.setattr(media, "packet_rows", _forbid_deep_probe)

    res = svc.add_videos([str(vid)])
    assert len(res["added"]) == 1
    assert res["skipped"] == []
    item = res["added"][0]
    assert item["probed"] is False
    assert item["frames"] == 24

    # 等待异步缩略图完成并推送 video_updated
    thumb_path = svc.storage.thumbnail_path(item["video_id"])
    assert _wait_until(lambda: thumb_path.is_file() and svc.get_video(item["video_id"])["thumb_ready"] is True)
    updated = svc.get_video(item["video_id"])
    assert "?v=" in updated["thumbnail_url"]

    seen_thumb_update = False
    while not sub.empty():
        ev = sub.get_nowait()
        if ev["event"] == "video_updated" and ev["data"].get("video_id") == item["video_id"]:
            if ev["data"].get("thumb_ready") is True:
                seen_thumb_update = True
    assert seen_thumb_update
    svc.unsubscribe(sub)


def test_batch_analyze_deferred_probe_emits_probing_and_skips_vfr_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    bad_vid = _make_video(tmp_path / "a_vfr.mp4", bframes=0, duration=1.0, fps=24)
    good_vid = _make_video(tmp_path / "b_ok.mp4", bframes=2, duration=1.0, fps=24)
    svc = FrameScaleService(cfg, backend_factory=lambda c: MockUpscaleBackend())
    sub = svc.subscribe()

    res = svc.add_videos([str(bad_vid), str(good_vid)], overrides={"workflow_mode": "two_stage", "strategy": "reuse"})
    assert len(res["added"]) == 2
    bad_id = res["added"][0]["video_id"]
    good_id = res["added"][1]["video_id"]
    assert res["added"][0]["probed"] is False
    assert res["added"][1]["probed"] is False

    real_inspect = media.inspect_source

    def _patched_inspect(path: Path, *, scale_override=None, cfg=None):
        if Path(path).name == "a_vfr.mp4":
            raise MediaError("VFR、非零起点或异常 PTS：帧 5")
        return real_inspect(path, scale_override=scale_override, cfg=cfg)

    monkeypatch.setattr(media, "inspect_source", _patched_inspect)
    svc.start_analyze_queue()

    assert _wait_until(
        lambda: svc.get_video(bad_id)["status"] == "failed" and svc.get_video(good_id)["status"] == "analyzed",
        timeout=20.0,
    )
    bad_item = svc.get_video(bad_id)
    assert bad_item["error_stage"] == "入队"
    assert "VFR" in (bad_item["error"] or "")

    good_item = svc.get_video(good_id)
    assert good_item["probed"] is True
    assert good_item["frames"] == 24

    probing_stages = set()
    while not sub.empty():
        ev = sub.get_nowait()
        if ev["event"] == "video_updated":
            prog = ev["data"].get("progress") or {}
            if prog.get("stage") == "probing":
                probing_stages.add(ev["data"].get("video_id"))
    assert bad_id in probing_stages
    assert good_id in probing_stages
    svc.unsubscribe(sub)


def test_deep_probe_cleanup_and_live_analysis_progress_replace_stage(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    src = _make_video(tmp_path / "progress.mp4", bframes=2, duration=1.0, fps=24)
    svc = FrameScaleService(cfg, backend_factory=lambda c: MockUpscaleBackend())
    sub = svc.subscribe()

    item = svc.add_videos(
        [str(src)],
        overrides={"workflow_mode": "two_stage", "strategy": "reuse"},
    )["added"][0]
    vid = item["video_id"]
    assert item["probed"] is False

    svc._ensure_probed(vid)
    probed = svc.get_video(vid)
    progress = probed["progress"]
    assert probed["probed"] is True
    assert progress.get("stage") != "probing"
    assert progress.get("phase") != "probing"

    probe_updates = []
    while not sub.empty():
        event = sub.get_nowait()
        if event["event"] == "video_updated" and event["data"].get("video_id") == vid:
            probe_updates.append(event["data"])
    assert any((data.get("progress") or {}).get("stage") == "probing" for data in probe_updates)
    completed_updates = [data for data in probe_updates if data.get("probed") is True]
    assert completed_updates
    for data in completed_updates:
        data_progress = data.get("progress") or {}
        assert data_progress.get("stage") != "probing"
        assert data_progress.get("phase") != "probing"

    svc.analyze(vid, background=False)
    analysis_events = []
    while not sub.empty():
        event = sub.get_nowait()
        if event["event"] == "analysis_progress" and event["data"].get("video_id") == vid:
            analysis_events.append(event["data"])
    assert analysis_events
    for data in analysis_events:
        assert data.get("stage") == "analyzing"
        assert data.get("phase") == "analyzing"
        assert data.get("stage") != "probing"
        assert data.get("phase") != "probing"
    analyzed_progress = svc.get_video(vid)["progress"]
    assert analyzed_progress.get("phase") == "analyzed"
    assert analyzed_progress.get("stage") != "probing"
    svc.unsubscribe(sub)


def test_direct_3stage_and_two_stage_off_deferred_probe_and_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    v_fail = _make_video(tmp_path / "01_fail.mp4", bframes=0, duration=0.5, fps=24)
    v_direct = _make_video(tmp_path / "02_direct.mp4", bframes=0, duration=0.5, fps=24)
    v_off = _make_video(tmp_path / "03_off.mp4", bframes=0, duration=0.5, fps=24)

    svc = FrameScaleService(cfg, backend_factory=lambda c: MockUpscaleBackend())
    sub = svc.subscribe()
    r1 = svc.add_videos([str(v_fail), str(v_direct)], overrides={"workflow_mode": "direct_3stage", "strategy": "reuse"})
    r2 = svc.add_videos([str(v_off)], overrides={"workflow_mode": "two_stage", "strategy": "off"})
    fail_id = r1["added"][0]["video_id"]
    direct_id = r1["added"][1]["video_id"]
    off_id = r2["added"][0]["video_id"]

    real_inspect = media.inspect_source
    inspect_calls: dict[str, int] = {}
    calls_lock = threading.Lock()

    def _counting_inspect(path: Path, *, scale_override=None, cfg=None):
        name = Path(path).name
        with calls_lock:
            inspect_calls[name] = inspect_calls.get(name, 0) + 1
        if name == "01_fail.mp4":
            raise MediaError("VFR、非零起点或异常 PTS：帧 2")
        return real_inspect(path, scale_override=scale_override, cfg=cfg)

    monkeypatch.setattr(media, "inspect_source", _counting_inspect)

    # 批量启动时不应在 start_queue 内同步阻塞深度探测
    start_res = svc.start_queue()
    assert set(start_res["started_exec_ids"]) == {fail_id, direct_id, off_id}

    assert _wait_until(
        lambda: svc.get_video(fail_id)["status"] == "failed"
        and svc.get_video(direct_id)["status"] == "completed"
        and svc.get_video(off_id)["status"] == "completed",
        timeout=40.0,
    )
    assert svc.get_video(fail_id)["error_stage"] == "入队"
    assert svc.get_video(direct_id)["probed"] is True
    assert svc.get_video(off_id)["probed"] is True
    assert svc.get_video(off_id)["confirmed"] is True
    # direct_3stage 复用已探测的 source，避免重复包级扫描
    assert inspect_calls.get("02_direct.mp4") == 1

    execution_progress: dict[str, list[dict]] = {}
    while not sub.empty():
        event = sub.get_nowait()
        if event["event"] == "execution_progress":
            execution_progress.setdefault(event["data"]["video_id"], []).append(event["data"])
    direct_progress = execution_progress.get(direct_id, [])
    two_stage_progress = execution_progress.get(off_id, [])
    assert direct_progress and two_stage_progress
    for data in direct_progress + two_stage_progress:
        assert data.get("stage") not in {None, "", "probing"}
        assert data.get("phase") not in {None, "", "probing"}
    assert any(data["stage"] == "direct_running" and data["phase"] == "direct_running" for data in direct_progress)
    assert any(
        data["stage"] == "upscaling_encoding" and data["phase"] == "upscaling_encoding"
        for data in two_stage_progress
    )
    assert any(data["stage"] == "completed" and data["phase"] == "completed" for data in direct_progress)
    svc.unsubscribe(sub)
