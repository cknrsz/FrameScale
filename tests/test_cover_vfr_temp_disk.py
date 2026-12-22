"""覆盖内嵌封面流识别保留、VFR→CFR 转换、完成后临时文件清理、自定义 temp_dir 与磁盘水位线熔断测试。"""
from __future__ import annotations

import errno
import io
import json
import shutil
import threading
import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from framescale import api
from framescale import checkpoint
from framescale import common
from framescale import config
from framescale import direct_pipeline
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale.backend import MockUpscaleBackend
from framescale.service import ConflictError, FrameScaleService


def _wait_until(predicate, timeout: float = 25.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _make_cover_image(path: Path, color: tuple[int, int, int] = (255, 0, 0), size: tuple[int, int] = (160, 120)) -> Path:
    Image.new("RGB", size, color).save(path, format="JPEG", quality=92)
    return path


def _make_video_with_cover(
    path: Path,
    cover_path: Path,
    *,
    cover_first: bool = False,
    duration: float = 1.0,
    fps: int = 24,
    size: str = "160x120",
    with_audio: bool = True,
) -> Path:
    cfg = config.AppConfig()
    cmd = [
        cfg.ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=blue:s={size}:r={fps}:d={duration}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration}"]
    cmd += ["-i", str(cover_path)]

    cover_in_idx = 2 if with_audio else 1
    if cover_first:
        cmd += ["-map", f"{cover_in_idx}:0", "-map", "0:v:0"]
        if with_audio:
            cmd += ["-map", "1:a:0"]
        cmd += [
            "-c:v:0", "copy", "-disposition:v:0", "attached_pic",
            "-c:v:1", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "12", "-bf", "0",
        ]
    else:
        cmd += ["-map", "0:v:0"]
        if with_audio:
            cmd += ["-map", "1:a:0"]
        cmd += [
            "-map", f"{cover_in_idx}:0",
            "-c:v:0", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "12", "-bf", "0",
            "-c:v:1", "copy", "-disposition:v:1", "attached_pic",
        ]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "64k"]
    cmd += [str(path)]
    common.command(cmd)
    return path


def _make_vfr_video(path: Path, *, duration: float = 1.0, size: str = "160x120") -> Path:
    """生成一个真实的可变帧率 MP4（通过不同帧间隔 concat 拼接）。"""
    cfg = config.AppConfig()
    seg1 = path.with_name(f"{path.stem}_s1.mp4")
    seg2 = path.with_name(f"{path.stem}_s2.mp4")
    lst = path.with_name(f"{path.stem}_list.txt")
    common.command([
        cfg.ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=s={size}:r=24:d={duration / 2:.3f}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-bf", "0",
        "-video_track_timescale", "24000", str(seg1),
    ])
    common.command([
        cfg.ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=s={size}:r=30:d={duration / 2:.3f}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-bf", "0",
        "-video_track_timescale", "24000", str(seg2),
    ])
    lst.write_text(
        f"file '{seg1.as_posix()}'\nfile '{seg2.as_posix()}'\n",
        encoding="utf-8",
    )
    common.command([
        cfg.ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(lst),
        "-c", "copy", str(path),
    ])
    for tmp in (seg1, seg2, lst):
        tmp.unlink(missing_ok=True)
    return path


def _make_simple_cfr(path: Path, *, duration: float = 1.0, fps: int = 24, size: str = "160x120") -> Path:
    cfg = config.AppConfig()
    common.command([
        cfg.ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=s={size}:r={fps}:d={duration}",
        "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "12", "-bf", "0",
        "-c:a", "aac", "-b:a", "64k", "-shortest",
        str(path),
    ])
    return path


# ---------------------------------------------------------------------------
# 一、封面流识别、缩略图优先提取、无损保留与降级
# ---------------------------------------------------------------------------

def test_cover_stream_classification_thumbnail_and_lossless_mux(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    cover_img = _make_cover_image(tmp_path / "cover.jpg", color=(240, 20, 20))
    src = _make_video_with_cover(tmp_path / "with_cover.mp4", cover_img, cover_first=True, fps=24, duration=1.0)

    # 1. 流分类精确识别主视频流与封面流（即使封面流在 index 0）
    source = media.inspect_source(src, cfg=cfg)
    assert source.has_cover is True
    assert len(source.cover_streams) == 1
    assert source.stream_index != int(source.cover_streams[0]["index"])
    assert source.frames == 24

    # 2. 精确抽帧与 PyAV 解码均准确解码蓝色主视频流（不是红色封面）
    raw0 = media.extract_frame_raw(src, source, 0, cfg=cfg)
    rgb0 = media.yuv420p_to_rgb_array(raw0, source.size)
    assert rgb0[:, :, 2].mean() > rgb0[:, :, 0].mean() + 80

    # 3. 缩略图优先使用红色封面流
    thumb = tmp_path / "thumb.jpg"
    media.generate_thumbnail(src, source, thumb, width=160, cfg=cfg)
    with Image.open(thumb) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
        assert arr[:, :, 0].mean() > arr[:, :, 2].mean() + 100

    # 4. 封装无损保留封面流且 validate_video / verify_mux 忽略封面流校验主视频流
    encoded_only = tmp_path / "encoded.mp4"
    common.command([
        cfg.ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src), "-map", f"0:{source.stream_index}",
        "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-g", "12", "-bf", "0", "-video_track_timescale", str(media.track_timescale(source.fps)),
        str(encoded_only),
    ])
    muxed = tmp_path / "muxed.mp4"
    media.mux_video(src, ["-i", encoded_only], muxed, source, cfg=cfg)
    out_info, evidence, _ = media.validate_video(muxed, source, 1, 24, cfg=cfg)
    assert evidence["actual_frames"] == 24
    assert len(media.cover_streams(out_info)) == 1
    assert media.cover_streams(out_info)[0]["disposition"].get("attached_pic") == 1
    media.verify_mux(src, muxed, source, out_info, cfg=cfg)


def test_cover_thumbnail_fallback_and_mux_cover_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    cover_img = _make_cover_image(tmp_path / "cover.jpg", color=(240, 20, 20))
    src = _make_video_with_cover(tmp_path / "with_cover.mp4", cover_img, cover_first=False, fps=24, duration=1.0)
    source = media.inspect_source(src, cfg=cfg)

    # 封面提取失败时静默回退到正片抽帧（蓝色画面）
    monkeypatch.setattr(
        media,
        "_extract_cover_thumbnail_bytes",
        lambda *a, **kw: (_ for _ in ()).throw(common.MediaError("broken cover")),
    )
    thumb = tmp_path / "thumb_fallback.jpg"
    media.generate_thumbnail(src, source, thumb, width=160, cfg=cfg)
    with Image.open(thumb) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
        assert arr[:, :, 2].mean() > arr[:, :, 0].mean() + 80

    # 封装保留封面失败时自动降级为仅主视频+音轨
    encoded_only = tmp_path / "encoded.mp4"
    common.command([
        cfg.ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src), "-map", f"0:{source.stream_index}",
        "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-g", "12", "-bf", "0", "-video_track_timescale", str(media.track_timescale(source.fps)),
        str(encoded_only),
    ])
    real_cmd = media.command
    calls = {"count": 0}

    def _fail_first_mux(args, *a, **kw):
        calls["count"] += 1
        if calls["count"] == 1:
            raise common.MediaError("muxer rejected attached_pic")
        return real_cmd(args, *a, **kw)

    monkeypatch.setattr(media, "command", _fail_first_mux)
    muxed = tmp_path / "muxed_fallback.mp4"
    media.mux_video(src, ["-i", encoded_only], muxed, source, cfg=cfg)
    assert calls["count"] == 2
    out_info, evidence, _ = media.validate_video(muxed, source, 1, 24, cfg=cfg)
    assert evidence["actual_frames"] == 24
    assert media.cover_streams(out_info) == []
    media.verify_mux(src, muxed, source, out_info, cfg=cfg)


def test_classify_video_streams_rejects_two_main_streams():
    info = {
        "streams": [
            {"index": 0, "codec_type": "video", "disposition": {"attached_pic": 0}},
            {"index": 1, "codec_type": "video", "disposition": {"attached_pic": 0}},
        ]
    }
    with pytest.raises(common.MediaError):
        media.classify_video_streams(info)


# ---------------------------------------------------------------------------
# 二、VFR → CFR 自动转换、吸附帧率、进度上报、中断清理与复用
# ---------------------------------------------------------------------------

def test_snap_standard_fps_cases():
    assert media.snap_standard_fps(Fraction(2398, 100)) == Fraction(24000, 1001)
    assert media.snap_standard_fps(Fraction(2401, 100)) == Fraction(24, 1)
    assert media.snap_standard_fps(Fraction(2502, 100)) == Fraction(25, 1)
    assert media.snap_standard_fps(Fraction(2996, 100)) == Fraction(30000, 1001)
    assert media.snap_standard_fps(Fraction(3005, 100)) == Fraction(30, 1)
    assert media.snap_standard_fps(Fraction(5001, 100)) == Fraction(50, 1)
    assert media.snap_standard_fps(Fraction(5993, 100)) == Fraction(60000, 1001)
    assert media.snap_standard_fps(Fraction(6010, 100)) == Fraction(60, 1)
    assert media.snap_standard_fps(Fraction(183, 10)) == Fraction(18, 1)
    assert media.snap_standard_fps(Fraction(478, 10)) == Fraction(48, 1)
    # 均值被冻结帧拉偏时优先信任中位帧间隔
    assert media.snap_standard_fps(Fraction(10, 1), median_interval_s=1.0 / 30.0) == Fraction(30, 1)


def test_convert_vfr_to_cfr_pure_video_and_progress(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    vfr_src = _make_vfr_video(tmp_path / "clip_vfr.mp4", duration=1.0)
    orig_info = media.describe(vfr_src, cfg=cfg)
    orig_stream, _ = media.classify_video_streams(orig_info)
    target_fps, est = media.probe_vfr_target_fps(vfr_src, orig_info, orig_stream, cfg=cfg)

    events: list[dict] = []
    out_cfr = tmp_path / "cfr.mp4"
    media.convert_vfr_to_cfr(
        vfr_src,
        out_cfr,
        stream=orig_stream,
        target_fps=target_fps,
        estimated_frames=est,
        cfg=cfg,
        on_progress=events.append,
    )
    assert out_cfr.is_file()
    assert not out_cfr.with_name("cfr.part.mp4").exists()
    assert events and events[0]["stage"] == "converting_cfr"

    cfr_media = media.inspect_source(out_cfr, cfg=cfg)
    assert cfr_media.fps == target_fps
    assert media.other_streams(cfr_media.info) == []  # 纯视频轨


def test_service_vfr_auto_converts_reuses_and_cleans_on_success(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        temp_dir=str(tmp_path / "temp"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        strategy="reuse",
    )
    vfr_src = _make_vfr_video(tmp_path / "auto_vfr.mp4", duration=1.0)
    svc = FrameScaleService(cfg, backend_factory=lambda c: MockUpscaleBackend())
    try:
        item = svc.add_videos(
            [str(vfr_src)],
            overrides={"workflow_mode": "two_stage", "strategy": "reuse", "scale_mode": "2"},
        )["added"][0]
        vid = item["video_id"]

        svc.start_analyze_queue()
        assert _wait_until(lambda: svc.get_video(vid)["status"] == "analyzed", timeout=30.0)
        entry = svc._entries[vid]
        cfr_path = Path(entry["cfr_path"])
        assert cfr_path.is_file()
        assert str(cfr_path).startswith(str((tmp_path / "temp").resolve()))

        # 再次调用 _ensure_probed 直接复用现有 CFR 文件
        svc._media_cache.pop(vid, None)
        re_probed = svc._ensure_probed(vid, emit_progress=False)
        assert re_probed.probed is True
        assert cfr_path.is_file()

        svc.confirm_video(vid)
        svc.start_video(vid)
        assert _wait_until(lambda: svc.get_video(vid)["status"] == "completed", timeout=30.0)

        # 三、完成后全部重型临时文件被彻底清理，但保留队列卡片缩略图
        done_item = svc.get_video(vid)
        assert Path(done_item["output_path"]).is_file()
        assert not cfr_path.exists()
        assert not svc.storage.task_temp_dir(vid).exists()
        assert not svc.storage.analysis_json_path(vid).exists()
        assert not svc.storage.plan_path(vid).exists()
        assert svc.storage.thumbnail_path(vid).is_file()

        # 移除条目后缩略图一并删除
        svc.remove_video(vid)
        assert not svc.storage.thumbnail_path(vid).exists()
    finally:
        svc.shutdown(mode="cancel", timeout=3.0)


# ---------------------------------------------------------------------------
# 四、自定义 temp_dir 持久化、存量隔离、禁用锁与磁盘空间水位线熔断
# ---------------------------------------------------------------------------

def test_temp_dir_config_persistence_binding_and_locking(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    tmp1 = tmp_path / "temp_a"
    tmp2 = tmp_path / "temp_b"
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        temp_dir=str(tmp1),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    svc = FrameScaleService(cfg, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend())
    client = TestClient(api.create_app(svc))
    try:
        # GET/PATCH /api/config 持久化 temp_dir
        assert Path(client.get("/api/config").json()["temp_dir"]) == tmp1.resolve()
        src1 = _make_simple_cfr(tmp_path / "v1.mp4", duration=0.5)
        vid1 = svc.add_videos([str(src1)], overrides={"workflow_mode": "two_stage", "strategy": "reuse"})["added"][0]["video_id"]
        assert Path(svc._entries[vid1]["temp_dir"]) == tmp1.resolve()

        # 切换到 tmp2
        resp = client.patch("/api/config", json={"temp_dir": str(tmp2)})
        assert resp.status_code == 200
        assert Path(resp.json()["temp_dir"]) == tmp2.resolve()
        assert Path(config.load_app_config(cfg_path).temp_dir) == tmp2.resolve()

        # 存量任务仍绑定 tmp1，新任务绑定 tmp2
        src2 = _make_simple_cfr(tmp_path / "v2.mp4", duration=0.5)
        vid2 = svc.add_videos([str(src2)], overrides={"workflow_mode": "two_stage", "strategy": "reuse"})["added"][0]["video_id"]
        assert Path(svc._entries[vid1]["temp_dir"]) == tmp1.resolve()
        assert Path(svc._entries[vid2]["temp_dir"]) == tmp2.resolve()

        # 队列存在运行中或排队中任务时禁用修改 temp_dir
        with svc._lock:
            svc._entries[vid2]["status"] = "queued_exec"
        blocked = client.patch("/api/config", json={"temp_dir": str(tmp1)})
        assert blocked.status_code == 409
        with svc._lock:
            svc._entries[vid2]["status"] = "queued"

        # 重置为默认
        reset_resp = client.patch("/api/config", json={"temp_dir": None})
        assert reset_resp.status_code == 200
        assert reset_resp.json()["temp_dir"] is None
    finally:
        svc.shutdown(mode="cancel", timeout=3.0)


def test_disk_waterline_circuit_breaker_preserves_checkpoint_and_halts_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        temp_dir=str(tmp_path / "temp"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        strategy="off",
    )
    src1 = _make_simple_cfr(tmp_path / "disk1.mp4", duration=0.5, fps=24)
    src2 = _make_simple_cfr(tmp_path / "disk2.mp4", duration=0.5, fps=24)
    svc = FrameScaleService(cfg, backend_factory=lambda c: MockUpscaleBackend())
    try:
        added = svc.add_videos(
            [str(src1), str(src2)],
            overrides={"workflow_mode": "direct_3stage", "strategy": "off", "scale_mode": "2"},
        )["added"]
        vid1, vid2 = added[0]["video_id"], added[1]["video_id"]

        # 模拟磁盘剩余空间跌破 2 GB 安全水位线
        real_usage = shutil.disk_usage
        state = {"low": True}

        def _fake_usage(p):
            if state["low"]:
                return SimpleNamespace(total=100 * 1024**3, used=99 * 1024**3, free=512 * 1024**2)
            return real_usage(p)

        monkeypatch.setattr(shutil, "disk_usage", _fake_usage)
        svc.start_queue()
        assert _wait_until(
            lambda: svc.get_video(vid1)["status"] == "failed" and svc.get_video(vid2)["status"] == "paused",
            timeout=20.0,
        )
        v1 = svc.get_video(vid1)
        assert v1["error_reason_key"] in {"logs.error.disk_full_sized", "logs.error.disk_full_paused", "logs.error.disk_full"}

        # 清理空间后恢复并成功跑通
        state["low"] = False
        svc.resume_video(vid1)
        assert _wait_until(lambda: svc.get_video(vid1)["status"] == "completed", timeout=30.0)
        assert Path(svc.get_video(vid1)["output_path"]).is_file()
    finally:
        svc.shutdown(mode="cancel", timeout=3.0)


def test_checkpoint_commit_disk_guard_keeps_prior_gop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ckpt_dir = tmp_path / "ckpt"
    ckpt = checkpoint.LocalCheckpoint(
        ckpt_dir,
        run_key="testkey",
        video_id="vid1",
        analysis_id="aid1",
        fps=Fraction(24, 1),
        safety_floor=2 * 1024**3,
    )
    # 模拟低于安全水位线，commit_fragment 在写入前即拒绝并抛 DiskSpaceError
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda p: SimpleNamespace(total=100 * 1024**3, used=99 * 1024**3, free=256 * 1024**2),
    )
    with pytest.raises(common.DiskSpaceError):
        ckpt.commit_fragment(
            b"ftyp" + b"\x00" * 16,
            b"moof" + b"\x00" * 32,
            seq=1,
            dts=0,
            frames=1,
            last_rep_idx=0,
            last_rep_bytes=None,
        )
    assert not ckpt.stream_path.exists()
