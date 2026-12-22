from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from framescale import analyzer
from framescale import config
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale.backend import MockUpscaleBackend
from framescale.common import MediaError, command, fast_file_hash, identity
from framescale.storage import LocalStorage, build_confirmed_plan


def _make_step_video(path: Path, cfg: config.AppConfig, *, size=(160, 120), fps=24, repeat=12) -> Path:
    """生成带音轨的 3 场景阶跃 CFR 测试视频（每场景 repeat 帧，共 3*repeat 帧）。"""
    w, h = size
    cw, ch = w // 2, h // 2
    y_bytes = w * h
    uv_bytes = cw * ch
    colors = [
        (30, 128, 128),
        (140, 90, 180),
        (210, 160, 90),
    ]
    raw_frames = b"".join(
        (bytes([y]) * y_bytes + bytes([u]) * uv_bytes + bytes([v]) * uv_bytes) * repeat
        for y, u, v in colors
    )
    raw_vid = path.with_suffix(".raw.mp4")
    with media.media_pipe(
        [
            *media.ffmpeg_base(cfg),
            *media.raw_args(size, media.Fraction(fps)),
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
            f"sine=frequency=440:duration={3 * repeat / fps:.3f}",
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


@pytest.mark.parametrize("codec", ["libx264", "h264_nvenc"])
def test_two_stage_handoff_no_dedup_in_stage2_and_preserves_source(tmp_path: Path, monkeypatch, codec: str):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec=codec,
        chunk_frames=2,  # 强制多分块与双阶段重叠
    )
    if codec == "h264_nvenc" and not media.check_encoder("h264_nvenc", cfg)["available"]:
        pytest.skip("本机无 h264_nvenc")

    src = _make_step_video(tmp_path / "input_clip.mp4", cfg)
    src_hash = fast_file_hash(src)
    source = media.inspect_source(src, cfg=cfg)
    assert source.frames == 36

    storage = LocalStorage(cfg.data_path, cfg.output_path)
    cache_mgr = analyzer.FrameCacheManager(storage, cfg.max_frame_cache_gib)
    reuse_cfg = reuse.ReuseConfig(strategy="reuse", strictness=20)
    summary = analyzer.analyze_video(
        video_id="vid01",
        source_path=src,
        source_sha256=src_hash,
        source=source,
        reuse_cfg=reuse_cfg,
        storage=storage,
        cache_manager=cache_mgr,
        cfg=cfg,
    )
    assert summary["stats"]["total_frames"] == 36
    assert summary["stats"]["infer_frames"] == 3
    assert summary["stats"]["reuse_frames"] == 33

    mapping = analyzer.load_confirmed_mapping("vid01", storage)
    plan = build_confirmed_plan(
        video_id="vid01",
        source_path=r"/colab/fake/path/input_clip.mp4",  # 验证跨平台路径覆盖
        source_size=src.stat().st_size,
        source_sha256=src_hash,
        analysis_spec=summary["analysis_spec"],
        mapping=mapping,
        execution_spec={
            "model": "models-se",
            "noise": -1,
            "encoder_codec": codec,
            "crf": 18,
            "nvenc_cq": 20,
            "preset": "p6" if codec == "h264_nvenc" else "fast",
            "chunk_frames": 2,
        },
        output_spec={"scale": 2, "filename": f"out_{codec}.mp4", "output_dir": str(cfg.output_path)},
    )

    # 未确认计划必须被拒绝
    unconfirmed = dict(plan, confirmed=False)
    mock_backend = MockUpscaleBackend(cfg)
    with pytest.raises(MediaError, match="尚未确认"):
        pipeline.execute_plan(unconfirmed, mock_backend, source_path_override=src, cfg=cfg)

    # 关键断言：第二阶段绝对不得再调用任何判重逻辑
    def _forbid(*_args, **_kwargs):
        raise AssertionError("第二阶段禁止调用判重逻辑！")

    monkeypatch.setattr(reuse, "extract_frame_features", _forbid)
    monkeypatch.setattr(reuse, "pair_metrics_single", _forbid)
    monkeypatch.setattr(reuse, "classify_frames", _forbid)
    monkeypatch.setattr(reuse, "classify_from_vs_prev", _forbid)
    monkeypatch.setattr(reuse, "preview_from_vs_prev", _forbid)
    monkeypatch.setattr(analyzer, "analyze_video", _forbid)
    monkeypatch.setattr(analyzer, "recalculate_analysis", _forbid)

    result = pipeline.execute_plan(plan, mock_backend, source_path_override=src, cfg=cfg)
    assert result.total_frames == 36
    assert result.infer_frames == 3
    assert result.output_path.is_file()
    assert src.is_file()  # 绝不删除原片

    # Mock backend 仅处理了 3 个代表帧（分成 chunk=2 和 chunk=1 两批）
    assert len(mock_backend.calls) == 2

    # 校验输出视频帧数、尺寸、无 B 帧与音频保真
    out_media = media.inspect_source(result.output_path, scale_override=1, cfg=cfg)
    assert out_media.frames == 36
    assert out_media.size == (320, 240)

    # 验证第 11 帧（复用第 0 帧）与第 12 帧（第 2 个代表帧）亮度准确区分
    f0 = media.extract_frame_raw(result.output_path, out_media, 0, cfg=cfg)
    f11 = media.extract_frame_raw(result.output_path, out_media, 11, cfg=cfg)
    f12 = media.extract_frame_raw(result.output_path, out_media, 12, cfg=cfg)
    y0 = np.frombuffer(f0[: 320 * 240], dtype=np.uint8).mean()
    y11 = np.frombuffer(f11[: 320 * 240], dtype=np.uint8).mean()
    y12 = np.frombuffer(f12[: 320 * 240], dtype=np.uint8).mean()
    assert abs(y11 - y0) < 2.0
    assert abs(y12 - y0) > 60.0
