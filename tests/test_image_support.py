from __future__ import annotations

import time
from fractions import Fraction
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from framescale import config
from framescale import desktop
from framescale import media
from framescale import pipeline
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.common import is_image_path, list_supported_media
from framescale.service import FrameScaleService


def _make_video(path: Path, cfg: config.AppConfig, size: tuple[int, int] = (96, 64)) -> Path:
    w, h = size
    cw, ch = w // 2, h // 2
    raw = bytes([64]) * (w * h) + bytes([128]) * (cw * ch * 2)
    with media.media_pipe(
        [
            *media.ffmpeg_base(cfg),
            *media.raw_args(size, Fraction(24)),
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
        pipe.write(raw * 6)
    return path


def _wait_terminal(client: TestClient, video_id: str, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st = client.get(f"/api/videos/{video_id}/status").json()
        if st["status"] in {"completed", "failed", "cancelled", "paused"}:
            return st
        time.sleep(0.05)
    raise AssertionError(f"任务 {video_id} 在 {timeout_s}s 内未结束")


def test_image_helpers_and_odd_rgba_pipeline(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    src_rgba = tmp_path / "sprite.png"
    img = Image.new("RGBA", (63, 47), (210, 90, 40, 128))
    img.putpixel((0, 0), (255, 0, 0, 0))
    img.save(src_rgba, format="PNG")

    assert is_image_path(src_rgba) is True
    assert is_image_path(tmp_path / "clip.mp4") is False
    assert list_supported_media(tmp_path) == [src_rgba]

    info = media.inspect_image(src_rgba, scale_override=2)
    assert info.is_image is True
    assert info.size == (63, 47)
    assert info.frames == 1
    assert info.scale == 2

    backend = MockUpscaleBackend(cfg)
    res = pipeline.execute_image(src_rgba, backend, video_id="img1", scale=2, cfg=cfg)
    assert res.output_format == "png"
    assert res.output_path.name == "sprite_x2.png"
    assert res.output_path.parent == tmp_path
    assert res.output_size == (126, 94)
    assert backend.calls[-1]["pix_fmt"] == "rgb24"
    assert src_rgba.is_file()

    with Image.open(res.output_path) as out_img:
        assert out_img.format == "PNG"
        assert out_img.size == (126, 94)
        assert out_img.mode == "RGBA"
        # Transparent corner preserved
        assert out_img.getpixel((0, 0))[3] == 0
        # Color preserved accurately without YUV shift
        r, g, b, a = out_img.getpixel((60, 40))
        assert (r, g, b, a) == (210, 90, 40, 128)


def test_service_and_api_image_end_to_end_and_mixed_batch(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        output_format="mp4",
        encoder_codec="libx264",
        x264_preset="ultrafast",
    )
    src_img = tmp_path / "poster.jpg"
    Image.new("RGB", (80, 60), (40, 140, 220)).save(src_img, format="JPEG", quality=95)
    src_vid = _make_video(tmp_path / "clip.mp4", cfg)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    # 1. Probe returns image without duration/fps
    pr = client.post("/api/videos/probe", json={"paths": [str(src_img), str(src_vid)]})
    assert pr.status_code == 200
    items = pr.json()["items"]
    img_probe, vid_probe = items[0], items[1]
    assert img_probe["ok"] is True
    assert img_probe["media_type"] == "image"
    assert img_probe["duration"] is None
    assert img_probe["fps"] is None
    assert (img_probe["width"], img_probe["height"]) == (80, 60)
    assert vid_probe["media_type"] == "video"
    assert vid_probe["fps"] is not None

    # 2. Mixed add: image defaults to PNG + off + direct_3stage, video keeps mp4
    add_res = client.post(
        "/api/videos",
        json={
            "paths": [str(src_img), str(src_vid)],
            "overrides": {
                "model": "models-se",
                "scale_mode": "2",
                "noise": 0,
                "output_format": "mp4",
                "strategy": "reuse",
                "workflow_mode": "two_stage",
            },
        },
    )
    assert add_res.status_code == 200
    added = {it["name"]: it for it in add_res.json()["added"]}
    img_item = added["poster.jpg"]
    vid_item = added["clip.mp4"]
    assert img_item["media_type"] == "image"
    assert img_item["config"]["output_format"] == "png"
    assert img_item["strategy"] == "off"
    assert img_item["workflow_mode"] == "direct_3stage"
    assert img_item["probed"] is True
    assert vid_item["media_type"] == "video"
    assert vid_item["config"]["output_format"] == "mp4"
    assert vid_item["workflow_mode"] == "two_stage"
    # Global config output_format stays mp4
    assert client.get("/api/config").json()["output_format"] == "mp4"

    # 3. Analyze / confirm rejected for image
    assert client.post(f"/api/videos/{img_item['video_id']}/analyze").status_code == 409
    assert client.post(f"/api/videos/{img_item['video_id']}/confirm").status_code == 409

    # 4. Thumbnail and frame preview work
    thumb = client.get(f"/api/videos/{img_item['video_id']}/thumbnail")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"].startswith("image/jpeg")
    frame = client.get(f"/api/videos/{img_item['video_id']}/frame?index=0&format=png")
    assert frame.status_code == 200
    assert frame.headers["content-type"] == "image/png"

    # 5. Start image job and verify PNG output published next to source
    st_start = client.post(f"/api/videos/{img_item['video_id']}/start")
    assert st_start.status_code == 200
    done = _wait_terminal(client, img_item["video_id"])
    assert done["status"] == "completed", done
    out_path = Path(done["output_path"])
    assert out_path.name == "poster_x2.png"
    assert out_path.parent == tmp_path
    assert out_path.is_file()
    assert src_img.is_file()
    with Image.open(out_path) as out_img:
        assert out_img.format == "PNG"
        assert out_img.size == (160, 120)

    # 6. Updating image config only changes model settings and keeps PNG / direct_3stage
    upd = client.patch(
        f"/api/videos/{img_item['video_id']}/config",
        json={"model": "models-pro", "scale_mode": "3", "output_format": "mp4", "strategy": "reuse"},
    )
    assert upd.status_code == 200
    upd_json = upd.json()
    assert upd_json["config"]["model"] == "models-pro"
    assert upd_json["config"]["scale_mode"] == "3"
    assert upd_json["config"]["output_format"] == "png"
    assert upd_json["strategy"] == "off"
    assert upd_json["workflow_mode"] == "direct_3stage"


def test_desktop_and_frontend_image_ui_contract(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    file_types = desktop.build_video_file_types()
    assert "*.png" in file_types[0]
    assert "*.jpg" in file_types[0]
    assert "*.mp4" in file_types[0]

    idx_html = client.get("/").text
    assert 'id="strategyField"' in idx_html
    assert 'id="sliderPanel"' in idx_html
    assert 'id="advBox"' in idx_html

    app_js = client.get("/static/js/app.js").text
    utils_js = client.get("/static/js/utils.js").text

    assert 'DEFAULT_IMAGE_OUTPUT_FORMAT = "png"' in utils_js
    assert "function updatePresetFormVisibility()" in app_js
    assert 'el("strategyField")?.classList.toggle("hidden", imageOnly)' in app_js
    assert 'el("sliderPanel")?.classList.toggle("hidden", imageOnly)' in app_js
    assert 'el("advBox")?.classList.toggle("hidden", imageOnly)' in app_js
    # Image cards omit duration/fps pills under filename
    cards_start = app_js.index("function renderPresetVideoCards()")
    cards_block = app_js[cards_start : app_js.index("function startPresetProbe", cards_start)]
    assert "if (isImg)" in cards_block
    assert "pillsHtml = resPill;" in cards_block
    # Image-only save only patches model/scale/noise into global config
    assert "const configPatch = allImages" in app_js
