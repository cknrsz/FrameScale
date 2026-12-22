"""端到端验证脚本：分析 -> 调参重算 -> 确认 -> 超分∥编码 -> API 单帧抽图与缩略图验证。

默认使用 MockUpscaleBackend + 真实 FFmpeg（可选 --real-video2x 与 --encoder gpu）。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from framescale import config  # noqa: E402
from framescale import media  # noqa: E402
from framescale.api import create_app  # noqa: E402
from framescale.backend import create_backend  # noqa: E402
from framescale.common import command  # noqa: E402
from framescale.service import FrameScaleService  # noqa: E402


def generate_test_video(target: Path, cfg: config.AppConfig) -> Path:
    """生成 48 帧纸芝居风格测试片（3 个静止镜头，共 48 帧 + AAC 音轨）。"""
    size = (320, 180)
    w, h = size
    cw, ch = w // 2, h // 2
    scenes = [(28, 128, 128), (130, 95, 175), (210, 165, 85)]
    raw_frames = b"".join(
        (bytes([y]) * (w * h) + bytes([u]) * (cw * ch) + bytes([v]) * (cw * ch)) * 16
        for y, u, v in scenes
    )
    raw_vid = target.with_suffix(".raw.mp4")
    with media.media_pipe(
        [
            *media.ffmpeg_base(cfg),
            *media.raw_args(size, media.Fraction(24)),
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
            "sine=frequency=523:duration=2.0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            target,
        ]
    )
    raw_vid.unlink(missing_ok=True)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="FrameScale 后端端到端流程验证")
    parser.add_argument("--real-video2x", action="store_true", help="使用真实 Video2XBackend 而非 Mock 后端")
    parser.add_argument("--encoder", choices=("cpu", "gpu"), default="gpu", help="编码器：cpu(libx264) 或 gpu(h264_nvenc)")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="framescale-e2e-") as td:
        root = Path(td)
        cfg = config.AppConfig(
            data_dir=str(root / "data"),
            output_dir=str(root / "output"),
            encoder_codec="h264_nvenc" if args.encoder == "gpu" else "libx264",
            x264_preset="fast",
            nvenc_preset="p6",
            scale_mode="2",
            chunk_frames=2,
        )
        src = generate_test_video(root / "framescale_sample.mp4", cfg)
        svc = FrameScaleService(
            cfg=cfg,
            backend_factory=lambda c: create_backend(c, use_mock=not args.real_video2x),
        )
        client = TestClient(create_app(svc))

        print("[1/6] 入队与缩略图验证...")
        add_resp = client.post("/api/videos", json={"paths": [str(src)]}).json()
        vid = add_resp["added"][0]["video_id"]
        thumb = client.get(f"/api/videos/{vid}/thumbnail")
        assert thumb.status_code == 200 and len(thumb.content) > 500

        print("[2/6] 第一阶段全片分析 (dual_rep, strictness=20)...")
        a1 = client.post(f"/api/videos/{vid}/analyze").json()
        print(f"      总帧数={a1['stats']['total_frames']}, 需超分={a1['stats']['infer_frames']}, 复用率={a1['stats']['reuse_rate']:.2%}")

        print("[3/6] 轻量预览与 strictness 重算...")
        p2 = client.post(f"/api/videos/{vid}/recalculate/preview", json={"strategy": "dual_rep", "strictness": 35}).json()
        a2 = client.post(f"/api/videos/{vid}/recalculate", json={"strategy": "dual_rep", "strictness": 35}).json()
        assert a2["stats"]["infer_frames"] == p2["infer_frames"] and a2["stats"]["reuse_frames"] == p2["reuse_frames"]
        a3 = client.post(f"/api/videos/{vid}/recalculate", json={"strategy": "dual_rep", "strictness": 20}).json()
        assert a3["vs_rep"] is not None and len(a3["threshold_tiers"]) == 48

        print("[4/6] API 精准抽帧与 2x2 指标验证...")
        frame_img = client.get(f"/api/videos/{vid}/frame", params={"index": 18, "format": "jpeg"})
        assert frame_img.status_code == 200 and len(frame_img.content) > 500
        metrics = client.get(f"/api/videos/{vid}/frames/18/metrics").json()
        print(f"      帧 18: decision={metrics['decision']}, rep={metrics['rep_index']}, vs_prev={metrics['vs_prev']}, vs_rep={metrics['vs_rep']}")

        print("[5/6] 确认锁定映射表并启动第二阶段 (超分 ∥ 编码)...")
        conf = client.post(f"/api/videos/{vid}/confirm").json()
        assert conf["confirmed"] is True
        start = client.post(f"/api/videos/{vid}/start")
        assert start.status_code == 200

        deadline = time.monotonic() + 60
        st = {}
        while time.monotonic() < deadline:
            st = client.get(f"/api/videos/{vid}/status").json()
            if st["status"] in {"completed", "failed"}:
                break
            time.sleep(0.1)
        assert st["status"] == "completed", st

        print("[6/6] 验证最终成片与原片安全保留...")
        out_path = Path(st["output_path"])
        assert out_path.is_file() and src.is_file()
        out_media = media.inspect_source(out_path, scale_override=1, cfg=cfg)
        assert out_media.frames == 48 and out_media.size == (640, 360)
        print(f"端到端验证通过！输出成片：{out_path} ({out_media.size[0]}x{out_media.size[1]}, {out_media.frames} 帧, encoder={cfg.encoder_codec})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
