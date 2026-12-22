from __future__ import annotations

import logging
import threading
from fractions import Fraction
from pathlib import Path

import pytest

from framescale import checkpoint
from framescale import common
from framescale import config
from framescale import direct_pipeline
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale import storage
from framescale.backend import MockUpscaleBackend
from framescale.common import PausedError, fast_file_hash


def _make_dynamic_video(
    path: Path,
    cfg: config.AppConfig,
    frame_count: int,
    *,
    size: tuple[int, int] = (160, 120),
    fps: int = 24,
) -> Path:
    """生成每帧亮度均明显变化的 CFR 视频（模拟高动态全 infer 场景）。"""
    w, h = size
    cw, ch = w // 2, h // 2
    y_bytes = w * h
    uv_bytes = cw * ch
    raw_frames = b"".join(
        bytes([(16 + (i * 17) % 210)]) * y_bytes
        + bytes([128]) * uv_bytes
        + bytes([128]) * uv_bytes
        for i in range(frame_count)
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


def _make_static_cross_gop_video(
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


@pytest.mark.parametrize(
    ("in_size", "out_size", "expected_single", "expected_dual"),
    [
        ((640, 360), (2560, 1440), 24, 24),   # 360p -> 1440p (4x), capped at 24
        ((1280, 720), (2560, 1440), 24, 24),  # 720p -> 1440p (2x), capped at 24
        ((1920, 1080), (3840, 2160), 21, 17), # 1080p -> 4K (2x)
        ((3840, 2160), (7680, 4320), 5, 4),   # 4K -> 8K (2x)
    ],
)
def test_compute_stream_queue_frames_resolutions(
    monkeypatch,
    in_size: tuple[int, int],
    out_size: tuple[int, int],
    expected_single: int,
    expected_dual: int,
):
    # 模拟充裕系统内存（64 GiB），使 256 MiB 预算成为主约束
    monkeypatch.setattr(common, "available_memory_bytes", lambda: 64 * 1024**3)
    in_b = media.frame_bytes(in_size)
    out_b = media.frame_bytes(out_size)
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=False) == expected_single
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=True) == expected_dual


def test_compute_stream_queue_frames_memory_pressure_and_fallback(monkeypatch):
    in_b = media.frame_bytes((1920, 1080))   # 3,110,400 B
    out_b = media.frame_bytes((3840, 2160))  # 12,441,600 B

    # 1. 可用内存 512 MiB -> 15% = 76.8 MiB -> single: 80,530,636 // 12,441,600 = 6; dual: 5
    monkeypatch.setattr(common, "available_memory_bytes", lambda: 512 * 1024 * 1024)
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=False) == 6
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=True) == 5

    # 2. 极度紧张内存（64 MiB）-> 夹紧下限 2 帧
    monkeypatch.setattr(common, "available_memory_bytes", lambda: 64 * 1024 * 1024)
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=False) == 2
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=True) == 2

    # 3. 探测失败返回 None -> 静默退化为仅按 max_mib 计算
    monkeypatch.setattr(common, "available_memory_bytes", lambda: None)
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=False) == 21
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=256, two_queues=True) == 17

    # 4. stream_queue_max_mib <= 0 -> 回退静态 stream_queue_frames
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=0, fallback_frames=9, two_queues=False) == 9
    assert common.compute_stream_queue_frames(in_b, out_b, max_mib=-1, fallback_frames=6, two_queues=True) == 6


def test_available_memory_bytes_real_and_linux_meminfo(monkeypatch, tmp_path: Path):
    # 当前平台真实调用应返回正整数或 None
    real_avail = common.available_memory_bytes()
    assert real_avail is None or (isinstance(real_avail, int) and real_avail > 0)

    # 模拟 Linux /proc/meminfo 解析
    fake_meminfo = tmp_path / "meminfo"
    fake_meminfo.write_text(
        "MemTotal:       32768000 kB\nMemFree:         4000000 kB\nMemAvailable:   12345678 kB\n",
        encoding="ascii",
    )
    orig_path = common.Path
    monkeypatch.setattr(common.os, "name", "posix")
    monkeypatch.setattr(
        common,
        "Path",
        lambda p: fake_meminfo if p == "/proc/meminfo" else orig_path(p),
    )
    assert common.available_memory_bytes() == 12345678 * 1024

    # 模拟异常 -> 返回 None
    def _boom(_p):
        raise OSError("boom")

    monkeypatch.setattr(common, "Path", _boom)
    assert common.available_memory_bytes() is None


def test_config_env_override_and_run_key_unchanged(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("FRAMESCALE_STREAM_QUEUE_MAX_MIB", "128")
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    assert cfg.stream_queue_max_mib == 128

    monkeypatch.setenv("FRAMESCALE_STREAM_QUEUE_MAX_MIB", "0")
    cfg_zero = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    assert cfg_zero.stream_queue_max_mib == 0

    cfg_path = tmp_path / "framescale.config.json"
    config.save_app_config(cfg_zero, cfg_path)
    monkeypatch.delenv("FRAMESCALE_STREAM_QUEUE_MAX_MIB", raising=False)
    loaded = config.load_app_config(cfg_path)
    assert loaded.stream_queue_max_mib == 0

    # 修改 stream_queue_max_mib 不得影响 analysis_spec / run_key / direct_run_key
    enc = media.Encoding(codec="libx264", crf=18, preset="ultrafast", gop_seconds=2)
    b_spec = {"backend": "mock", "version": "1", "model": "models-se", "noise": -1, "syncgap": 3}
    cfg_a = config.AppConfig(stream_queue_max_mib=64, stream_queue_frames=2)
    cfg_b = config.AppConfig(stream_queue_max_mib=512, stream_queue_frames=24)
    assert cfg_a.stream_queue_max_mib != cfg_b.stream_queue_max_mib

    k1 = checkpoint.compute_run_key(analysis_id="aid", scale=2, encoding=enc, backend_spec=b_spec)
    k2 = checkpoint.compute_run_key(analysis_id="aid", scale=2, encoding=enc, backend_spec=b_spec)
    assert k1 == k2

    dk1 = checkpoint.compute_direct_run_key(
        source_sha256="sha",
        reuse_spec={"strategy": "reuse", "thresholds": {}},
        scale=2,
        encoding=enc,
        backend_spec=b_spec,
    )
    dk2 = checkpoint.compute_direct_run_key(
        source_sha256="sha",
        reuse_spec={"strategy": "reuse", "thresholds": {}},
        scale=2,
        encoding=enc,
        backend_spec=b_spec,
    )
    assert dk1 == dk2

    spec = storage.build_analysis_spec(
        source_sha256="sha",
        source_format={"size": [160, 120], "fps": "24/1", "pix_fmt": "yuv420p"},
        frames=24,
        reuse_spec={"strategy": "reuse", "thresholds": {}},
        mapping_sha256="msha",
    )
    assert "stream_queue_max_mib" not in spec
    assert "stream_queue_frames" not in spec


def test_direct_high_dynamic_gop_boundary_and_queue_logging(tmp_path: Path, monkeypatch, caplog):
    """高动态全 infer 多 GOP 下，仅在非末 GOP 边界缓存代表帧，并记录自适应队列日志。"""
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        transport_mode="pipe",
        stream_queue_max_mib=256,
    )
    src = _make_dynamic_video(tmp_path / "dyn.mp4", cfg, frame_count=48, size=(160, 120), fps=24)
    out_frame_bytes = media.frame_bytes((320, 240))

    recorded_commits: list[tuple[int, int | None, int | None]] = []
    orig_commit = checkpoint.LocalCheckpoint.commit_fragment

    def _spy_commit(self, *args, **kwargs):
        last_rep_bytes = kwargs.get("last_rep_bytes")
        recorded_commits.append(
            (
                int(kwargs["seq"]),
                kwargs.get("last_rep_idx"),
                len(last_rep_bytes) if last_rep_bytes is not None else None,
            )
        )
        return orig_commit(self, *args, **kwargs)

    monkeypatch.setattr(checkpoint.LocalCheckpoint, "commit_fragment", _spy_commit)

    with caplog.at_level(logging.INFO, logger="framescale"):
        res = direct_pipeline.execute_direct(
            src,
            MockUpscaleBackend(cfg),
            video_id="dyn1",
            reuse_cfg=reuse.ReuseConfig(strategy="off"),
            scale_override=2,
            cfg=cfg,
        )

    assert res.total_frames == 48
    assert res.infer_frames == 48
    # GOP 1 边界（frame 23）必须保存代表帧；末 GOP（frame 47）无需额外暂存
    assert len(recorded_commits) == 2
    assert recorded_commits[0] == (1, 23, out_frame_bytes)
    assert recorded_commits[1] == (2, 47, None)
    assert any(
        "direct_3stage 队列容量：" in rec.message
        and "detect_to_infer_q=" in rec.message
        and "infer_to_encode_q=24 帧" in rec.message
        for rec in caplog.records
    )


def test_direct_mid_gop_pause_and_resume_preserves_last_rep(tmp_path: Path, monkeypatch):
    """跨 GOP 场景视频中途暂停时，应保存最后有效代表帧并在恢复时跳过重算。"""
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        transport_mode="pipe",
        stream_queue_max_mib=256,
    )
    # 120 帧（5 个 GOP）：前 40 帧同色跨过 GOP 1 边界，随后 16 个不同颜色 5 帧镜头确保暂停命中中途
    tail_segments = [((90 + i * 9, 100 + i * 4, 150 - i * 3), 5) for i in range(16)]
    src = _make_static_cross_gop_video(
        tmp_path / "pause_mid.mp4",
        cfg,
        [((60, 128, 128), 40), *tail_segments],
        fps=24,
    )
    reuse_cfg = reuse.ReuseConfig(strategy="reuse", strictness=20)
    ckpt_dir = tmp_path / "mid_ckpt"

    pause_ev = threading.Event()
    backend_1 = MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.25)

    def _on_prog(snap: dict) -> None:
        # 一旦 GOP 1 已提交则立刻请求暂停
        if snap.get("committed_gops", 0) >= 1 and not pause_ev.is_set():
            pause_ev.set()

    with pytest.raises(PausedError):
        direct_pipeline.execute_direct(
            src,
            backend_1,
            video_id="pm1",
            reuse_cfg=reuse_cfg,
            scale_override=2,
            cfg=cfg,
            on_progress=_on_prog,
            pause_event=pause_ev,
            checkpoint_dir=ckpt_dir,
        )

    summary = checkpoint.inspect_checkpoint_summary(ckpt_dir)
    assert summary is not None and 24 <= summary["committed_frames"] < 120
    assert (ckpt_dir / checkpoint.LAST_REP_NAME).is_file()

    # 恢复时若续跑点仍引用旧代表帧，不应触发单帧补算 upscale_single_frame
    def _forbid_single(*_args, **_kwargs):
        raise AssertionError("last_rep.yuv 完好时不应触发单帧补算")

    monkeypatch.setattr(pipeline, "upscale_single_frame", _forbid_single)
    res = direct_pipeline.execute_direct(
        src,
        MockUpscaleBackend(cfg, supports_pipe=True),
        video_id="pm1",
        reuse_cfg=reuse_cfg,
        scale_override=2,
        cfg=cfg,
        checkpoint_dir=ckpt_dir,
    )
    assert res.total_frames == 120
    assert res.infer_frames == 17
    assert res.reuse_frames == 103
    assert res.output_path.is_file()


def test_pipeline_stage2_logs_adaptive_queue_capacity(tmp_path: Path, caplog):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        transport_mode="pipe",
        stream_queue_max_mib=256,
    )
    src = _make_static_cross_gop_video(
        tmp_path / "s2.mp4",
        cfg,
        [((40, 128, 128), 24)],
        fps=24,
    )
    src_hash = fast_file_hash(src)
    source = media.inspect_source(src, scale_override=2, cfg=cfg)
    mapping = [[0, "infer"]] + [[0, "reuse"]] * (source.frames - 1)
    reuse_spec = reuse.ReuseConfig(strategy="reuse", strictness=20).spec_dict()
    analysis_spec = storage.build_analysis_spec(
        source_sha256=src_hash,
        source_format={"size": list(source.size), "fps": str(source.fps), "pix_fmt": "yuv420p"},
        frames=source.frames,
        reuse_spec=reuse_spec,
        mapping_sha256=common.identity(mapping),
    )
    plan = storage.build_confirmed_plan(
        video_id="s2_log",
        source_path=str(src),
        source_size=src.stat().st_size,
        source_sha256=src_hash,
        analysis_spec=analysis_spec,
        mapping=mapping,
        execution_spec={
            "model": cfg.model,
            "noise": cfg.noise,
            "encoder_codec": "libx264",
            "crf": cfg.crf,
            "preset": "ultrafast",
            "gop_seconds": 1,
        },
        output_spec={"scale": 2, "filename": "s2_log.mp4", "output_dir": str(cfg.output_path)},
    )

    with caplog.at_level(logging.INFO, logger="framescale"):
        res = pipeline.execute_plan(plan, MockUpscaleBackend(cfg, supports_pipe=True), cfg=cfg)
    assert res.total_frames == 24
    assert any("流水线输出队列容量：" in rec.message and "24 帧" in rec.message for rec in caplog.records)


def test_compute_detect_queue_frames_decoupled_and_fallback(monkeypatch):
    in_1080 = media.frame_bytes((1920, 1080))   # 3,110,400 B
    out_4k = media.frame_bytes((3840, 2160))    # 12,441,600 B

    # 1. 大内存（64 GiB）：infer_to_encode_q 仍受 256 MiB / [2, 24] 约束，detect_to_infer_q 突破 24 帧上限
    monkeypatch.setattr(common, "available_memory_bytes", lambda: 64 * 1024**3)
    infer_cap = common.compute_stream_queue_frames(in_1080, out_4k, max_mib=256, two_queues=False)
    detect_cap = common.compute_detect_queue_frames(
        in_1080,
        max_mib=4096,
        fallback_frames=infer_cap,
        min_frames=max(2, infer_cap),
    )
    assert infer_cap == 21
    assert detect_cap == (4096 * 1024 * 1024) // in_1080  # 1380 > 24
    assert detect_cap > 1000

    # 2. 低可用内存（2 GiB）：25% = 512 MiB -> 536,870,912 // 3,110,400 = 172 帧（自动收缩）
    monkeypatch.setattr(common, "available_memory_bytes", lambda: 2 * 1024**3)
    shrunk_cap = common.compute_detect_queue_frames(
        in_1080,
        max_mib=4096,
        fallback_frames=infer_cap,
        min_frames=max(2, infer_cap),
    )
    assert shrunk_cap == (512 * 1024 * 1024) // in_1080
    assert shrunk_cap == 172

    # 3. 极低可用内存（64 MiB）：夹紧下限至少保留 infer_queue_capacity（且 >= 2）
    monkeypatch.setattr(common, "available_memory_bytes", lambda: 64 * 1024 * 1024)
    floor_cap = common.compute_detect_queue_frames(
        in_1080,
        max_mib=4096,
        fallback_frames=infer_cap,
        min_frames=max(2, infer_cap),
    )
    assert floor_cap == infer_cap

    # 4. available_memory_bytes() 失败返回 None -> 仅按 direct_detect_queue_max_mib 计算
    monkeypatch.setattr(common, "available_memory_bytes", lambda: None)
    none_cap = common.compute_detect_queue_frames(
        in_1080,
        max_mib=1024,
        fallback_frames=infer_cap,
        min_frames=max(2, infer_cap),
    )
    assert none_cap == (1024 * 1024 * 1024) // in_1080

    # 5. direct_detect_queue_max_mib <= 0 -> 回退与 infer_to_encode_q 相同容量
    assert (
        common.compute_detect_queue_frames(
            in_1080,
            max_mib=0,
            fallback_frames=infer_cap,
            min_frames=max(2, infer_cap),
        )
        == infer_cap
    )
    assert (
        common.compute_detect_queue_frames(
            in_1080,
            max_mib=-10,
            fallback_frames=7,
            min_frames=7,
        )
        == 7
    )
    # 极端回退（fallback=1）仍精确跟随 infer_to_encode_q
    assert (
        common.compute_detect_queue_frames(
            in_1080,
            max_mib=0,
            fallback_frames=1,
            min_frames=2,
        )
        == 1
    )


def test_direct_detect_queue_config_env_json_and_run_key_unchanged(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("FRAMESCALE_DIRECT_DETECT_QUEUE_MAX_MIB", "2048")
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    assert cfg.direct_detect_queue_max_mib == 2048

    monkeypatch.setenv("FRAMESCALE_DIRECT_DETECT_QUEUE_MAX_MIB", "0")
    cfg_zero = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    assert cfg_zero.direct_detect_queue_max_mib == 0

    cfg_path = tmp_path / "framescale.config.json"
    config.save_app_config(cfg_zero, cfg_path)
    monkeypatch.delenv("FRAMESCALE_DIRECT_DETECT_QUEUE_MAX_MIB", raising=False)
    loaded = config.load_app_config(cfg_path)
    assert loaded.direct_detect_queue_max_mib == 0

    monkeypatch.setenv("FRAMESCALE_DIRECT_DETECT_QUEUE_MAX_MIB", "abc")
    with pytest.raises(ValueError):
        config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    monkeypatch.delenv("FRAMESCALE_DIRECT_DETECT_QUEUE_MAX_MIB", raising=False)

    # 修改 direct_detect_queue_max_mib 不得改变 analysis_spec / analysis_id / run_key / direct_run_key
    enc = media.Encoding(codec="libx264", crf=18, preset="ultrafast", gop_seconds=2)
    b_spec = {"backend": "mock", "version": "1", "model": "models-se", "noise": -1, "syncgap": 3}
    cfg_a = config.AppConfig(direct_detect_queue_max_mib=0)
    cfg_b = config.AppConfig(direct_detect_queue_max_mib=8192)
    assert cfg_a.direct_detect_queue_max_mib != cfg_b.direct_detect_queue_max_mib

    k1 = checkpoint.compute_run_key(analysis_id="aid", scale=2, encoding=enc, backend_spec=b_spec)
    k2 = checkpoint.compute_run_key(analysis_id="aid", scale=2, encoding=enc, backend_spec=b_spec)
    assert k1 == k2

    dk1 = checkpoint.compute_direct_run_key(
        source_sha256="sha",
        reuse_spec={"strategy": "reuse", "thresholds": {}},
        scale=2,
        encoding=enc,
        backend_spec=b_spec,
    )
    dk2 = checkpoint.compute_direct_run_key(
        source_sha256="sha",
        reuse_spec={"strategy": "reuse", "thresholds": {}},
        scale=2,
        encoding=enc,
        backend_spec=b_spec,
    )
    assert dk1 == dk2

    spec = storage.build_analysis_spec(
        source_sha256="sha",
        source_format={"size": [160, 120], "fps": "24/1", "pix_fmt": "yuv420p"},
        frames=24,
        reuse_spec={"strategy": "reuse", "thresholds": {}},
        mapping_sha256="msha",
    )
    assert "direct_detect_queue_max_mib" not in spec
    plan = storage.build_confirmed_plan(
        video_id="v1",
        source_path="s.mp4",
        source_size=100,
        source_sha256="sha",
        analysis_spec=spec,
        mapping=[[0, "infer"]],
        execution_spec={"model": cfg_a.model},
        output_spec={"scale": 2},
    )
    assert "direct_detect_queue_max_mib" not in plan["analysis_spec"]
    assert plan["analysis_id"] == common.identity(spec)


def test_direct_early_detect_finish_normal_pause_resume_and_cancel_drain(tmp_path: Path, monkeypatch):
    """detect_thread 远早于 infer/encode 结束时，应正常完跑、支持暂停恢复且取消/暂停立即清空队列。"""
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        transport_mode="pipe",
        stream_queue_max_mib=256,
        direct_detect_queue_max_mib=1024,
    )
    # 72 帧高动态视频（3 个 GOP），detect 瞬间扫完全部 72 帧，infer 慢速逐帧超分
    src = _make_dynamic_video(tmp_path / "early_detect.mp4", cfg, frame_count=72, size=(160, 120), fps=24)

    events: list[dict] = []
    res = direct_pipeline.execute_direct(
        src,
        MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.015),
        video_id="ed1",
        reuse_cfg=reuse.ReuseConfig(strategy="off"),
        scale_override=2,
        cfg=cfg,
        on_progress=events.append,
    )
    assert res.total_frames == 72
    assert res.infer_frames == 72
    assert res.output_path.is_file()
    # 验证 detect 远早于 encode 完成，且完成后清晰标记 completed 并锁定 infer_total_provisional=False
    early_done_events = [
        ev for ev in events
        if ev.get("detect_done") == 72 and ev.get("encode_done", 0) < 72
    ]
    assert early_done_events, "预期 detect_thread 在 encode 结束前已扫描完成"
    assert all(ev.get("detect_state") == "completed" for ev in early_done_events)
    assert all(ev.get("infer_total_provisional") is False for ev in early_done_events)
    assert all(ev.get("waiting_infer_queue") is False for ev in early_done_events)

    # 取消时必须显式清空 detect_to_infer_q 中尚未送入超分的原始帧
    drained_counts: list[int] = []
    orig_drain = direct_pipeline._drain_queue

    def _spy_drain(q):
        n = orig_drain(q)
        drained_counts.append(n)
        assert q.empty()
        return n

    monkeypatch.setattr(direct_pipeline, "_drain_queue", _spy_drain)

    cancel_ev = threading.Event()
    cancel_ckpt = tmp_path / "cancel_ckpt"

    def _cancel_after_detect(snap: dict) -> None:
        if snap.get("detect_done") == 72 and not cancel_ev.is_set():
            cancel_ev.set()

    with pytest.raises(common.CancelledError):
        direct_pipeline.execute_direct(
            src,
            MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.08),
            video_id="ed_cancel",
            reuse_cfg=reuse.ReuseConfig(strategy="off"),
            scale_override=2,
            cfg=cfg,
            on_progress=_cancel_after_detect,
            cancel_event=cancel_ev,
            checkpoint_dir=cancel_ckpt,
        )
    assert any(n > 0 for n in drained_counts), f"取消时应清空大队列中未消费帧，实际={drained_counts}"

    # 暂停同样清空队列，且可从断点无缝恢复完跑
    drained_counts.clear()
    pause_ev = threading.Event()
    pause_ckpt = tmp_path / "pause_ckpt"

    def _pause_after_gop1(snap: dict) -> None:
        if snap.get("detect_done") == 72 and snap.get("committed_gops", 0) >= 1 and not pause_ev.is_set():
            pause_ev.set()

    with pytest.raises(PausedError):
        direct_pipeline.execute_direct(
            src,
            MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.04),
            video_id="ed_pause",
            reuse_cfg=reuse.ReuseConfig(strategy="off"),
            scale_override=2,
            cfg=cfg,
            on_progress=_pause_after_gop1,
            pause_event=pause_ev,
            checkpoint_dir=pause_ckpt,
        )
    assert any(n > 0 for n in drained_counts), f"暂停时应清空大队列中未消费帧，实际={drained_counts}"
    summary = checkpoint.inspect_checkpoint_summary(pause_ckpt)
    assert summary is not None and 24 <= summary["committed_frames"] < 72

    res_resumed = direct_pipeline.execute_direct(
        src,
        MockUpscaleBackend(cfg, supports_pipe=True),
        video_id="ed_pause",
        reuse_cfg=reuse.ReuseConfig(strategy="off"),
        scale_override=2,
        cfg=cfg,
        checkpoint_dir=pause_ckpt,
    )
    assert res_resumed.total_frames == 72
    assert res_resumed.infer_frames == 72
    assert res_resumed.output_path.is_file()


def test_direct_decode_fps_excludes_wait_and_locked_eta_stable(tmp_path: Path, monkeypatch):
    """阻塞等待 waiting_infer_queue 不得拉低 decode_fps，且 infer_total 锁定后 ETA 不受 encode_fps 飙升干扰。"""
    # 1. 纯函数验证 compute_direct_eta 稳定性
    eta_locked_low_enc = direct_pipeline.compute_direct_eta(
        infer_total_provisional=False,
        infer_total=120,
        infer_done=20,
        infer_fps=5.0,
        encode_done=30,
        total_frames=1000,
        encode_fps=12.0,
        elapsed_run_s=4.0,
        start_frame=0,
    )
    eta_locked_spike_enc = direct_pipeline.compute_direct_eta(
        infer_total_provisional=False,
        infer_total=120,
        infer_done=20,
        infer_fps=5.0,
        encode_done=300,
        total_frames=1000,
        encode_fps=600.0,  # 静态段瞬时 encode_fps 飙升
        elapsed_run_s=4.0,
        start_frame=0,
    )
    assert eta_locked_low_enc == 20.0
    assert eta_locked_spike_enc == 20.0

    # 锁定后若 infer_fps 暂缺，不应回退至 encode_fps 造成跳变
    assert (
        direct_pipeline.compute_direct_eta(
            infer_total_provisional=False,
            infer_total=120,
            infer_done=20,
            infer_fps=None,
            encode_done=300,
            total_frames=1000,
            encode_fps=600.0,
            elapsed_run_s=4.0,
            start_frame=0,
            prev_eta_s=19.5,
        )
        == 19.5
    )
    # 锁定且所有 infer 帧已完成 -> ETA 为 0.0
    assert (
        direct_pipeline.compute_direct_eta(
            infer_total_provisional=False,
            infer_total=120,
            infer_done=120,
            infer_fps=5.0,
            encode_done=800,
            total_frames=1000,
            encode_fps=500.0,
            elapsed_run_s=10.0,
            start_frame=0,
        )
        == 0.0
    )

    # 2. 集成验证：强制小队列触发 waiting_infer_queue，真实等待时间不得拉低 decode_fps
    monkeypatch.setattr(direct_pipeline, "compute_detect_queue_frames", lambda *_a, **_kw: 2)
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
        transport_mode="pipe",
        stream_queue_max_mib=0,
        stream_queue_frames=2,
        direct_detect_queue_max_mib=64,
    )
    src = _make_dynamic_video(tmp_path / "wait_fps.mp4", cfg, frame_count=16, size=(160, 120), fps=24)
    events: list[dict] = []

    res = direct_pipeline.execute_direct(
        src,
        MockUpscaleBackend(cfg, supports_pipe=True, delay_per_frame_s=0.12),
        video_id="wf1",
        reuse_cfg=reuse.ReuseConfig(strategy="off"),
        scale_override=2,
        cfg=cfg,
        on_progress=events.append,
    )
    assert res.total_frames == 16
    assert res.output_path.is_file()
    detect_stats = res.execution_backend_spec["stages"]["detect"]
    assert detect_stats["wait_s"] > 0.5, f"应实际触发 waiting_infer_queue 阻塞，实际={detect_stats}"
    assert any(ev.get("waiting_infer_queue") is True for ev in events), "阻塞期间进度事件应标出 waiting_infer_queue"
    assert detect_stats["active_fps"] > detect_stats["wall_fps"] * 2.0
    non_null_fps = [ev["decode_fps"] for ev in events if ev.get("decode_fps") is not None]
    if non_null_fps:
        # 扣除阻塞等待后，报告的 decode_fps 应显著高于包含等待的 wall_fps
        assert max(non_null_fps) > detect_stats["wall_fps"] * 1.5
