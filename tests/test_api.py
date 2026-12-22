from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from framescale import config
from framescale import media
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import command
from framescale.service import FrameScaleService


def _create_sample_video(path: Path, cfg: config.AppConfig) -> Path:
    command(
        [
            *media.ffmpeg_base(cfg),
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=160x120:r=24:d=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-bf",
            "0",
            str(path),
        ]
    )
    return path


def test_api_full_lifecycle(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    src = _create_sample_video(tmp_path / "sample.mp4", cfg)
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    app = create_app(svc)
    client = TestClient(app)

    # 1. 系统自检
    r = client.get("/api/system/check")
    assert r.status_code == 200
    assert r.json()["ok"] is True

    # 2. 入队与静态缩略图
    r = client.post("/api/videos", json={"paths": [str(src)]})
    assert r.status_code == 200
    added = r.json()["added"]
    assert len(added) == 1
    vid = added[0]["video_id"]
    assert added[0]["default_scale"] == 4
    assert added[0]["status"] == "queued"

    r = client.get(f"/api/videos/{vid}/thumbnail")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert len(r.content) > 500

    # 3. 确认门禁：未确认前启动必须 409 Conflict
    r = client.post(f"/api/videos/{vid}/start")
    assert r.status_code == 409

    # 4. 第一阶段分析（reuse）
    r = client.post(f"/api/videos/{vid}/analyze")
    assert r.status_code == 200
    data = r.json()
    assert data["strategy"] == "reuse"
    assert "vs_rep" not in data
    assert "threshold_tiers" not in data
    assert set(data["vs_prev"].keys()) == {"block_mae", "score", "exact"}
    assert len(data["reps"]) == 24
    assert len(data["decisions"]) == 24

    # 5. 轻量预览接口：不写盘、不改 revision/确认态，与完整重算统计一致
    r_prev = client.post(
        f"/api/videos/{vid}/recalculate/preview",
        json={"strategy": "adjacent", "strictness": 40, "slow_ratio": 0.35},
    )
    assert r_prev.status_code == 200
    prev_data = r_prev.json()
    assert prev_data["strategy"] == "reuse"
    assert prev_data["strictness"] == 40
    assert prev_data["slow_ratio"] == pytest.approx(0.35)
    assert prev_data["total_frames"] == 24
    assert prev_data["infer_frames"] + prev_data["reuse_frames"] == 24
    assert client.get(f"/api/videos/{vid}/analysis").json()["revision"] == data["revision"]

    # 完整重算（旧 strategy='adjacent' 自动兼容映射为 reuse）
    r = client.post(
        f"/api/videos/{vid}/recalculate",
        json={"strategy": "adjacent", "strictness": 40, "slow_ratio": 0.35},
    )
    assert r.status_code == 200
    rc40 = r.json()
    assert rc40["strategy"] == "reuse"
    assert rc40["slow_ratio"] == pytest.approx(0.35)
    assert rc40["stats"]["infer_frames"] == prev_data["infer_frames"]
    assert rc40["stats"]["reuse_frames"] == prev_data["reuse_frames"]
    assert rc40["stats"]["reuse_rate"] == prev_data["reuse_rate"]

    # 非法 slow_ratio (<0.1 / >1.0) 被契约拒绝
    assert client.post(f"/api/videos/{vid}/recalculate/preview", json={"slow_ratio": 0.05}).status_code == 422
    assert client.patch(f"/api/videos/{vid}/config", json={"slow_ratio": 1.1}).status_code == 422

    # 6. 切回 reuse 重算并读取单帧邻帧对比指标与精准抽帧
    r = client.post(f"/api/videos/{vid}/recalculate", json={"strategy": "dual_rep", "strictness": 20})
    assert r.status_code == 200
    assert r.json()["strategy"] == "reuse"

    r = client.get(f"/api/videos/{vid}/frames/5/metrics")
    assert r.status_code == 200
    m = r.json()
    assert m["index"] == 5
    assert "vs_prev_score" in m and "vs_next_score" in m and "min_adjacent_score" in m
    assert "vs_rep" not in m and "global_mae" not in str(m)

    r = client.get(f"/api/videos/{vid}/frame", params={"index": 5, "format": "jpeg"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert len(r.content) > 500

    # 7. 确认并修改参数触发自动解锁
    r = client.post(f"/api/videos/{vid}/confirm")
    assert r.status_code == 200
    assert r.json()["confirmed"] is True

    r = client.patch(f"/api/videos/{vid}/config", json={"slow_ratio": 0.8})
    assert r.status_code == 200
    assert r.json()["confirmed"] is False
    assert r.json()["slow_ratio"] == pytest.approx(0.8)

    # 8. 重新分析确认后执行第二阶段
    r = client.post(f"/api/videos/{vid}/recalculate", json={"strictness": 20})
    assert r.status_code == 200
    r = client.post(f"/api/videos/{vid}/confirm")
    assert r.status_code == 200

    r = client.get(f"/api/videos/{vid}/plan")
    assert r.status_code == 200
    assert r.json()["confirmed"] is True

    r = client.post(f"/api/videos/{vid}/start")
    assert r.status_code == 200

    deadline = time.monotonic() + 30
    status_data = {}
    while time.monotonic() < deadline:
        status_data = client.get(f"/api/videos/{vid}/status").json()
        if status_data["status"] in {"completed", "failed"}:
            break
        time.sleep(0.1)

    assert status_data["status"] == "completed", status_data
    assert Path(status_data["output_path"]).is_file()
    assert src.is_file()


def test_api_probe_videos(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    src = _create_sample_video(tmp_path / "probe_sample.mp4", cfg)
    folder = tmp_path / "some_dir"
    folder.mkdir()
    bad_ext = tmp_path / "notes.txt"
    bad_ext.write_text("hello", encoding="utf-8")
    missing = tmp_path / "missing.mp4"

    # 确保仅调用轻量探测 inspect_source_light，绝不触发 packet_rows 全片扫描
    def _fail_full_scan(*_args, **_kwargs):
        raise AssertionError("probe 不应调用全片包级探测 inspect_source")

    monkeypatch.setattr(media, "inspect_source", _fail_full_scan)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    assert client.post("/api/videos/probe", json={"paths": []}).status_code == 422

    r = client.post(
        "/api/videos/probe",
        json={"paths": [str(src), str(folder), str(bad_ext), str(missing)]},
    )
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 4

    ok_item = items[0]
    assert ok_item["ok"] is True
    assert ok_item["is_dir"] is False
    assert ok_item["name"] == "probe_sample.mp4"
    assert ok_item["width"] == 160
    assert ok_item["height"] == 120
    assert ok_item["fps"] == "24"
    assert ok_item["duration"] == pytest.approx(1.0, abs=0.1)
    assert ok_item["default_scale"] == 4
    assert ok_item["error"] is None

    dir_item = items[1]
    assert dir_item["ok"] is True
    assert dir_item["is_dir"] is True

    ext_item = items[2]
    assert ext_item["ok"] is False
    assert ext_item["is_dir"] is False
    assert ext_item["error"]

    missing_item = items[3]
    assert missing_item["ok"] is False
    assert missing_item["is_dir"] is False
    assert missing_item["error"]


def test_api_add_videos_per_path_overrides(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    src_a = _create_sample_video(tmp_path / "ep01.mp4", cfg)
    src_b = _create_sample_video(tmp_path / "ep02.mp4", cfg)
    sub_dir = tmp_path / "batch_dir"
    sub_dir.mkdir()
    src_c = _create_sample_video(sub_dir / "ep03.mp4", cfg)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    r = client.post(
        "/api/videos",
        json={
            "paths": [str(src_a), str(src_b), str(sub_dir)],
            "overrides": {
                "model": "models-se",
                "scale_mode": "2",
                "strategy": "reuse",
                "strictness": 30,
                "workflow_mode": "two_stage",
                "encoder_codec": "libx264",
                "crf": 18,
                "preset": "fast",
            },
            "per_path_overrides": {
                str(src_b): {
                    "model": "models-pro",
                    "scale_mode": "3",
                    "strategy": "off",
                    "workflow_mode": "direct_3stage",
                    "encoder_codec": "libx264",
                    "crf": 15,
                    "preset": "medium",
                },
                str(sub_dir): {
                    "model": "models-se",
                    "scale_mode": "4",
                    "strategy": "reuse",
                    "strictness": 45,
                    "slow_ratio": 0.35,
                    "workflow_mode": "two_stage",
                    "encoder_codec": "libx264",
                    "crf": 20,
                    "preset": "veryfast",
                },
            },
        },
    )
    assert r.status_code == 200
    by_name = {item["name"]: item for item in r.json()["added"]}
    assert set(by_name.keys()) == {src_a.name, src_b.name, src_c.name}

    item_a = by_name[src_a.name]
    assert item_a["effective_scale"] == 2
    assert item_a["config"]["model"] == "models-se"
    assert item_a["strategy"] == "reuse"
    assert item_a["strictness"] == 30
    assert item_a["workflow_mode"] == "two_stage"
    assert item_a["config"]["crf"] == 18

    item_b = by_name[src_b.name]
    assert item_b["effective_scale"] == 3
    assert item_b["config"]["model"] == "models-pro"
    assert item_b["strategy"] == "off"
    assert item_b["workflow_mode"] == "direct_3stage"
    assert item_b["config"]["crf"] == 15

    item_c = by_name[src_c.name]
    assert item_c["effective_scale"] == 4
    assert item_c["strategy"] == "reuse"
    assert item_c["strictness"] == 45
    assert item_c["slow_ratio"] == pytest.approx(0.35)
    assert item_c["config"]["crf"] == 20
