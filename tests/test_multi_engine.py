"""多引擎（Real-CUGAN / Real-ESRGAN / libplacebo）模型发现、参数拼装、断点隔离与前端契约测试。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from framescale import backend
from framescale import checkpoint
from framescale import config
from framescale import media
from framescale.api import create_app
from framescale.backend import InferenceConfig, MockUpscaleBackend, Video2XBackend
from framescale.common import EnvironmentError, identity
from framescale.service import FrameScaleService

REPO_ROOT = Path(__file__).resolve().parent.parent


def _populate_models_dir(root: Path) -> Path:
    # Real-CUGAN
    se = root / "realcugan" / "models-se"
    se.mkdir(parents=True)
    for stem in ("up2x-conservative", "up2x-no-denoise", "up4x-conservative"):
        (se / f"{stem}.param").write_bytes(b"p")
        (se / f"{stem}.bin").write_bytes(b"b")
    # Missing .bin should be ignored
    (se / "up3x-no-denoise.param").write_bytes(b"p")

    # Real-ESRGAN
    re_dir = root / "realesrgan"
    re_dir.mkdir(parents=True)
    for stem in ("realesr-animevideov3-x2", "realesr-animevideov3-x3", "realesr-animevideov3-x4", "realesrgan-plus-anime-x4", "realesrgan-plus-x4"):
        (re_dir / f"{stem}.param").write_bytes(b"p")
        (re_dir / f"{stem}.bin").write_bytes(b"b")
    # Incomplete third-party ESRGAN weight should be ignored
    (re_dir / "custom-broken-x2.param").write_bytes(b"p")

    # libplacebo
    lp_dir = root / "libplacebo"
    lp_dir.mkdir(parents=True)
    for name in ("anime4k-v4-a.glsl", "anime4k-v4-a+a.glsl", "anime4k-v4.1-gan.glsl", "ArtCNN_C4F16.glsl"):
        (lp_dir / name).write_text("// shader", encoding="utf-8")
    # Non-glsl file ignored
    (lp_dir / "README.txt").write_text("ignore", encoding="utf-8")
    return root


def _make_backend_for_model(tmp_path: Path, models_dir: Path, model: str, *, noise: int = -1) -> Video2XBackend:
    v2x_bin = tmp_path / "video2x.exe"
    if not v2x_bin.exists():
        v2x_bin.write_bytes(b"fake")
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        video2x_bin=str(v2x_bin),
        video2x_models_dir=str(models_dir),
        model=model,
        noise=noise,
    )
    b = Video2XBackend(cfg)
    b._run_video2x = lambda *args, timeout=60: (  # type: ignore[method-assign]
        "Video2X version 6.4.0"
        if args == ("--version",)
        else "0. NVIDIA GeForce RTX 4060\n\tType: Discrete GPU\n\tDevice ID: 0x2882\n\tVendor ID: 0x10de"
    )
    return b


def test_discover_models_groups_and_dynamic_shader(tmp_path: Path):
    models_dir = _populate_models_dir(tmp_path / "models")
    models = backend.discover_models(models_dir)

    assert "models-se" in models
    assert models["models-se"]["engine"] == "realcugan"
    assert models["models-se"]["supports_noise"] is True
    assert models["models-se"]["scales"] == [2, 4]

    assert models["realesr-animevideov3"]["engine"] == "realesrgan"
    assert models["realesr-animevideov3"]["label"] == "animevideov3"
    assert models["realesr-animevideov3"]["scales"] == [2, 3, 4]
    assert models["realesr-animevideov3"]["supports_noise"] is False
    assert models["realesr-animevideov3"]["noise_by_scale"] == {}

    assert models["realesrgan-plus-anime"]["scales"] == [4]
    assert models["realesrgan-plus"]["scales"] == [4]
    assert "custom-broken" not in models

    assert models["anime4k-v4-a"]["engine"] == "libplacebo"
    assert models["anime4k-v4-a"]["label"] == "Anime4K A"
    assert models["anime4k-v4-a"]["scales"] == [2, 3, 4]
    assert models["anime4k-v4-a"]["supports_noise"] is False
    assert models["ArtCNN_C4F16"]["engine"] == "libplacebo"
    assert models["ArtCNN_C4F16"]["label"] == "ArtCNN_C4F16"
    assert Path(models["ArtCNN_C4F16"]["shader_path"]).is_file()
    assert "README" not in models

    groups = backend.build_model_groups(models)
    assert [g["engine"] for g in groups] == ["realcugan", "realesrgan", "libplacebo"]
    assert [m["id"] for m in groups[0]["models"]] == ["models-se"]
    assert [m["id"] for m in groups[1]["models"]] == [
        "realesr-animevideov3",
        "realesrgan-plus-anime",
        "realesrgan-plus",
    ]
    assert [m["id"] for m in groups[2]["models"]] == [
        "anime4k-v4-a",
        "anime4k-v4-a+a",
        "anime4k-v4.1-gan",
        "ArtCNN_C4F16",
    ]

    # Legacy compatibility helper still returns Real-CUGAN only in the original shape
    rc_only = backend.discover_realcugan_models(models_dir)
    assert list(rc_only.keys()) == ["models-se"]
    assert set(rc_only["models-se"].keys()) == {"scales", "noise_by_scale"}


def test_resolve_available_model_fallback_and_empty_dir(tmp_path: Path):
    models_dir = _populate_models_dir(tmp_path / "models")
    eff, meta, reason = backend.resolve_available_model("realesr-animevideov3", models_dir)
    assert eff == "realesr-animevideov3" and meta is not None and reason is None

    eff_fb, meta_fb, reason_fb = backend.resolve_available_model("missing-model", models_dir)
    assert eff_fb == "models-se" and meta_fb is not None and reason_fb is not None

    # Only libplacebo installed -> falls back to first libplacebo shader
    lp_only = tmp_path / "lp_only"
    (lp_only / "libplacebo").mkdir(parents=True)
    (lp_only / "libplacebo" / "anime4k-v4-b.glsl").write_text("// s", encoding="utf-8")
    eff_lp, meta_lp, reason_lp = backend.resolve_available_model("models-se", lp_only)
    assert eff_lp == "anime4k-v4-b"
    assert meta_lp is not None and meta_lp["engine"] == "libplacebo"
    assert reason_lp is not None

    # Non-existent dir leaves requested model untouched (mock/test environments)
    eff_none, meta_none, reason_none = backend.resolve_available_model("models-pro", None)
    assert eff_none == "models-pro" and meta_none is None and reason_none is None


def test_build_inference_args_per_engine(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])
    models_dir = _populate_models_dir(tmp_path / "models")

    # 1. Real-CUGAN keeps original args
    b_rc = _make_backend_for_model(tmp_path, models_dir, "models-se", noise=0)
    args_rc = b_rc.build_inference_args("in.nut", "out.nut", 2, resolve_paths=False)
    assert args_rc[args_rc.index("-p") + 1] == "realcugan"
    assert args_rc[args_rc.index("-s") + 1] == "2"
    assert args_rc[args_rc.index("--realcugan-model") + 1] == "models-se"
    assert "--realcugan-threads" in args_rc
    assert "--realcugan-syncgap" in args_rc
    assert args_rc[args_rc.index("--noise-level") + 1] == "0"
    assert "--realesrgan-model" not in args_rc
    assert "--libplacebo-shader" not in args_rc

    # 2. Real-ESRGAN uses -p realesrgan -s <scale> --realesrgan-model, NO realcugan/noise flags
    b_re = _make_backend_for_model(tmp_path, models_dir, "realesrgan-plus", noise=2)
    args_re = b_re.build_inference_args("in.nut", "out.nut", 4, resolve_paths=False)
    assert args_re[args_re.index("-p") + 1] == "realesrgan"
    assert args_re[args_re.index("-s") + 1] == "4"
    assert args_re[args_re.index("--realesrgan-model") + 1] == "realesrgan-plus"
    assert not any(a.startswith("--realcugan-") for a in args_re)
    assert "--noise-level" not in args_re
    assert "--libplacebo-shader" not in args_re
    # Missing x2 weight raises clearly
    with pytest.raises(EnvironmentError, match="Real-ESRGAN"):
        b_re.build_inference_args("in.nut", "out.nut", 2, resolve_paths=False)

    # 3. libplacebo uses -w/-h (NOT -s) and resolved shader path, including custom ArtCNN shader
    b_lp = _make_backend_for_model(tmp_path, models_dir, "ArtCNN_C4F16", noise=3)
    args_lp = b_lp.build_inference_args("in.nut", "out.nut", 3, input_size=(320, 180), resolve_paths=False)
    assert args_lp[args_lp.index("-p") + 1] == "libplacebo"
    assert args_lp[args_lp.index("-w") + 1] == "960"
    assert args_lp[args_lp.index("-h") + 1] == "540"
    assert "-s" not in args_lp
    assert args_lp[args_lp.index("--libplacebo-shader") + 1].endswith("ArtCNN_C4F16.glsl")
    assert not any(a.startswith("--realcugan-") for a in args_lp)
    assert "--realesrgan-model" not in args_lp
    assert "--noise-level" not in args_lp

    # libplacebo without input_size on non-existent path raises clearly
    with pytest.raises(EnvironmentError, match="libplacebo"):
        b_lp.build_inference_args(tmp_path / "missing.nut", "out.nut", 2, resolve_paths=True)


def test_check_uses_available_model_when_default_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])
    # Only realesrgan-plus (x4-only) exists
    models_dir = tmp_path / "re_only"
    re_dir = models_dir / "realesrgan"
    re_dir.mkdir(parents=True)
    (re_dir / "realesrgan-plus-x4.param").write_bytes(b"p")
    (re_dir / "realesrgan-plus-x4.bin").write_bytes(b"b")

    b = _make_backend_for_model(tmp_path, models_dir, "models-se")
    info = b.check(run_smoke_test=False)
    assert info["available"] is True
    assert info["checked_engine"] == "realesrgan"
    assert info["checked_model"] == "realesrgan-plus"
    assert info["model_fallback"]["requested_model"] == "models-se"
    assert info["model_fallback"]["selected_model"] == "realesrgan-plus"


def test_checkpoint_run_key_compatibility_and_engine_isolation():
    enc = media.Encoding(codec="libx264", crf=18, preset="ultrafast", gop_seconds=2)

    # Legacy 5-field Real-CUGAN payload hash must match new Real-CUGAN payload with engine="realcugan"
    legacy_payload = {
        "checkpoint_schema": 1,
        "analysis_id": "aid123",
        "scale": 2,
        "encoding": {"codec": "libx264", "preset": "ultrafast", "gop_seconds": 2, "b_frames": 0, "crf": 18, "refs": 4},
        "inference": {
            "backend": "Video2X/ncnn/Vulkan",
            "version": "6.4.0",
            "model": "models-se",
            "noise": -1,
            "syncgap": 3,
        },
    }
    expected_legacy_key = identity(legacy_payload)[:24]
    rc_key = checkpoint.compute_run_key(
        analysis_id="aid123",
        scale=2,
        encoding=enc,
        backend_spec={
            "backend": "Video2X/ncnn/Vulkan",
            "version": "6.4.0",
            "engine": "realcugan",
            "model": "models-se",
            "noise": -1,
            "syncgap": 3,
        },
    )
    assert rc_key == expected_legacy_key

    # Real-ESRGAN isolates from Real-CUGAN and ignores noise/syncgap
    re_key_1 = checkpoint.compute_run_key(
        analysis_id="aid123",
        scale=2,
        encoding=enc,
        backend_spec={
            "backend": "Video2X/ncnn/Vulkan",
            "version": "6.4.0",
            "engine": "realesrgan",
            "model": "realesr-animevideov3",
            "noise": -1,
            "syncgap": 3,
        },
    )
    re_key_2 = checkpoint.compute_run_key(
        analysis_id="aid123",
        scale=2,
        encoding=enc,
        backend_spec={
            "backend": "Video2X/ncnn/Vulkan",
            "version": "6.4.0",
            "engine": "realesrgan",
            "model": "realesr-animevideov3",
            "noise": 2,
            "syncgap": 0,
        },
    )
    assert re_key_1 == re_key_2
    assert re_key_1 != rc_key

    # libplacebo isolates between different shaders and ignores noise/syncgap
    lp_a = checkpoint.compute_run_key(
        analysis_id="aid123",
        scale=2,
        encoding=enc,
        backend_spec={
            "backend": "Video2X/ncnn/Vulkan",
            "version": "6.4.0",
            "engine": "libplacebo",
            "model": "anime4k-v4-a",
            "shader": "anime4k-v4-a",
            "noise": -1,
        },
    )
    lp_a_noise = checkpoint.compute_run_key(
        analysis_id="aid123",
        scale=2,
        encoding=enc,
        backend_spec={
            "backend": "Video2X/ncnn/Vulkan",
            "version": "6.4.0",
            "engine": "libplacebo",
            "model": "anime4k-v4-a",
            "shader": "anime4k-v4-a",
            "noise": 3,
        },
    )
    lp_b = checkpoint.compute_run_key(
        analysis_id="aid123",
        scale=2,
        encoding=enc,
        backend_spec={
            "backend": "Video2X/ncnn/Vulkan",
            "version": "6.4.0",
            "engine": "libplacebo",
            "model": "anime4k-v4-b",
            "shader": "anime4k-v4-b",
        },
    )
    assert lp_a == lp_a_noise
    assert lp_a != lp_b
    assert lp_a != rc_key
    assert lp_a != re_key_1

    # Direct run key follows same isolation
    dk_rc = checkpoint.compute_direct_run_key(
        source_sha256="sha",
        reuse_spec={"strategy": "reuse"},
        scale=2,
        encoding=enc,
        backend_spec={"backend": "Video2X/ncnn/Vulkan", "version": "6.4.0", "engine": "realcugan", "model": "models-se", "noise": 0, "syncgap": 3},
    )
    dk_lp = checkpoint.compute_direct_run_key(
        source_sha256="sha",
        reuse_spec={"strategy": "reuse"},
        scale=2,
        encoding=enc,
        backend_spec={"backend": "Video2X/ncnn/Vulkan", "version": "6.4.0", "engine": "libplacebo", "model": "anime4k-v4-a", "shader": "anime4k-v4-a"},
    )
    assert dk_rc != dk_lp


def test_api_accepts_multi_engine_models_and_exposes_model_groups(tmp_path: Path):
    models_dir = _populate_models_dir(tmp_path / "models")
    cfg_path = tmp_path / "framescale.config.json"
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        video2x_models_dir=str(models_dir),
    )
    svc = FrameScaleService(cfg=cfg, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))
    try:
        sc = client.get("/api/system/check")
        assert sc.status_code == 200
        data = sc.json()
        assert "realesr-animevideov3" in data["models"]
        assert "anime4k-v4-a" in data["models"]
        assert [g["engine"] for g in data["model_groups"]] == ["realcugan", "realesrgan", "libplacebo"]

        # Accept Real-ESRGAN and libplacebo model updates
        assert client.patch("/api/config", json={"model": "realesr-animevideov3"}).status_code == 200
        assert config.load_app_config(cfg_path).model == "realesr-animevideov3"
        assert client.patch("/api/config", json={"model": "ArtCNN_C4F16"}).status_code == 200
        assert config.load_app_config(cfg_path).model == "ArtCNN_C4F16"

        # Reject path traversal / unsafe model IDs
        assert client.patch("/api/config", json={"model": "../evil"}).status_code == 422
        assert client.patch("/api/config", json={"model": ""}).status_code == 422
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_frontend_grouped_model_picker_and_summary_contract():
    index_html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'id="optModelTrigger"' in index_html
    assert 'id="optModelValue"' in index_html
    assert 'id="optModel"' in index_html
    assert 'aria-labelledby="optModelLabel"' in index_html

    css = (REPO_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert ".model-picker-menu" in css
    assert ".model-picker-group" in css
    assert ".model-picker-option" in css
    assert ':root[data-theme="light"] .model-picker-menu' in css

    # Verify JS module logic with node when available
    node_check = subprocess.run(["node", "--version"], capture_output=True, text=True)
    if node_check.returncode == 0:
        script = r"""
import {
  buildParamSummary,
  modelLabel,
  modelShortLabel,
  modelSupportsNoise,
  setModelCatalog,
} from './frontend/js/utils.js';

setModelCatalog({
  'models-se': { engine: 'realcugan', label: 'models-se', supports_noise: true },
  'realesr-animevideov3': { engine: 'realesrgan', label: 'animevideov3', supports_noise: false },
  'ArtCNN_C4F16': { engine: 'libplacebo', label: 'ArtCNN_C4F16', supports_noise: false },
});

const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
assert(modelSupportsNoise('models-se') === true, 'realcugan noise');
assert(modelSupportsNoise('realesr-animevideov3') === false, 'realesrgan no noise');
assert(modelSupportsNoise('ArtCNN_C4F16') === false, 'custom glsl no noise');
assert(modelShortLabel('realesr-animevideov3') === 'animevideov3', 'short label');
assert(modelLabel('models-se') === 'Real-CUGAN · models-se', 'full label rc');
assert(modelLabel('realesr-animevideov3') === 'Real-ESRGAN · animevideov3', 'full label re');
assert(modelLabel('ArtCNN_C4F16') === 'libplacebo · ArtCNN_C4F16', 'full label lp');

const sRc = buildParamSummary({
  height: 720,
  media_type: 'video',
  config: { model: 'models-se', noise: -1, scale_mode: '2', strategy: 'off', encoder_codec: 'libx264' },
});
assert(sRc.includes('summary.denoise_off'), 'realcugan summary keeps denoise: ' + sRc);

const sRe = buildParamSummary({
  height: 720,
  media_type: 'video',
  config: { model: 'realesr-animevideov3', noise: -1, scale_mode: '2', strategy: 'off', encoder_codec: 'libx264' },
});
assert(!sRe.includes('denoise'), 'realesrgan summary omits denoise: ' + sRe);

const sLp = buildParamSummary({
  height: 720,
  media_type: 'image',
  config: { model: 'ArtCNN_C4F16', noise: 0, scale_mode: '2', output_format: 'png' },
});
assert(!sLp.includes('denoise'), 'libplacebo image summary omits denoise: ' + sLp);
assert(sLp.includes('ArtCNN_C4F16'), 'libplacebo image summary includes shader name: ' + sLp);
console.log('JS_OK');
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"node failed: {proc.stderr}"
        assert "JS_OK" in proc.stdout
