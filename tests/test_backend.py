from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from framescale import backend
from framescale import config
from framescale import media
from framescale import run as run_cli
from framescale.api import create_app
from framescale.backend import DeviceSelectionError, UpscaleBackend, Video2XBackend
from framescale.common import EnvironmentError
from framescale.service import FrameScaleService

CLEAN_SUMMARY = """
[2026-12-18 16:06:02] [info] Video2X version 6.4.0
[2026-12-18 16:06:03] [info] Video processed successfully
====== Video2X Processing summary ======
Video file processed: smoke_in.nut
Total frames processed: 2
Total time taken: 00:00:00
Average processing speed: 2.00 FPS
Output written to: smoke_out.nut
""".strip()

AMD_DISCRETE_OUT = """
0. AMD Radeon RX 7800 XT
\tType: Discrete GPU
\tDevice ID: 0x747e
\tVendor ID: 0x1002
""".strip()

INTEL_IGPU_OUT = """
0. Intel(R) Iris(R) Xe Graphics
\tType: Integrated GPU
\tDevice ID: 0x46a6
\tVendor ID: 0x8086
""".strip()

AMD_IGPU_OUT = """
0. AMD Radeon(TM) Graphics
\tType: Integrated GPU
\tDevice ID: 0x15bf
\tVendor ID: 0x1002
""".strip()

MIXED_DUAL_AND_SW_OUT = """
0. Intel(R) UHD Graphics 770
\tType: Integrated GPU
\tDevice ID: 0xa780
\tVendor ID: 0x8086
1. AMD Radeon RX 6700 XT
\tType: Discrete GPU
\tDevice ID: 0x73df
\tVendor ID: 0x1002
2. llvmpipe (LLVM 15.0.7, 256 bits)
\tType: CPU
\tDevice ID: 0x0000
\tVendor ID: 0x10005
""".strip()

DUAL_DISCRETE_OUT = """
0. AMD Radeon RX 7600
\tType: Discrete GPU
\tDevice ID: 0x7480
\tVendor ID: 0x1002
1. NVIDIA GeForce RTX 4060
\tType: Discrete GPU
\tDevice ID: 0x2882
\tVendor ID: 0x10de
""".strip()

ONLY_SW_OUT = """
0. llvmpipe (LLVM 17.0.6, 256 bits)
\tType: CPU
\tDevice ID: 0x0000
\tVendor ID: 0x10005
1. SwiftShader Device (Subzero)
\tType: Virtual GPU
\tDevice ID: 0xc0de
\tVendor ID: 0x1ae0
""".strip()


def _make_fake_backend(
    tmp_path: Path,
    list_devices_output: str,
    *,
    device: int | None = None,
    strict_vram: bool = False,
    min_free_vram_mib: int = 1536,
) -> Video2XBackend:
    v2x_bin = tmp_path / "video2x.exe"
    v2x_bin.write_bytes(b"fake")
    models_dir = tmp_path / "models"
    se_dir = models_dir / "realcugan" / "models-se"
    se_dir.mkdir(parents=True, exist_ok=True)
    for scale in (2, 4):
        (se_dir / f"up{scale}x-conservative.param").write_text("p", encoding="utf-8")
        (se_dir / f"up{scale}x-conservative.bin").write_bytes(b"b")
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        video2x_bin=str(v2x_bin),
        video2x_models_dir=str(models_dir),
        device=device,
        strict_vram_check=strict_vram,
        min_free_vram_mib=min_free_vram_mib,
    )
    b = Video2XBackend(cfg)

    def fake_run(*args, timeout=60):
        if args == ("--list-devices",):
            return list_devices_output
        if args == ("--version",):
            return "Video2X version 6.4.0"
        raise AssertionError(f"Unexpected video2x args: {args}")

    b._run_video2x = fake_run  # type: ignore[method-assign]
    return b


def test_check_inference_allows_zero_and_windows_teardown_only(monkeypatch):
    # returncode == 0 且无错误日志 -> 放行
    Video2XBackend.check_inference(0, CLEAN_SUMMARY, 2)

    # Windows + 3221225477 / -1073741819 + 完整成功摘要 + 无错误 -> 放行
    monkeypatch.setattr(backend.os, "name", "nt")
    Video2XBackend.check_inference(3221225477, CLEAN_SUMMARY, 2)
    Video2XBackend.check_inference(-1073741819, CLEAN_SUMMARY, 2)


def test_check_inference_rejects_non_windows_even_with_3221225477(monkeypatch):
    monkeypatch.setattr(backend.os, "name", "posix")
    with pytest.raises(EnvironmentError, match="3221225477"):
        Video2XBackend.check_inference(3221225477, CLEAN_SUMMARY, 2)


@pytest.mark.parametrize("code", [1, 2, -1, 3221225478, 255])
def test_check_inference_rejects_other_nonzero_exit_codes(monkeypatch, code: int):
    monkeypatch.setattr(backend.os, "name", "nt")
    with pytest.raises(EnvironmentError, match=f"exit={code}"):
        Video2XBackend.check_inference(code, CLEAN_SUMMARY, 2)


@pytest.mark.parametrize(
    "bad_line",
    [
        "[2026-12-18] [error] Vulkan queue failed",
        "[2026-12-18] [critical] Abort",
        "vkQueueSubmit returned -4",
        "Using fallback software renderer",
        "Device: llvmpipe (LLVM 15.0)",
        "CUDA/Vulkan out of memory",
    ],
)
def test_check_inference_rejects_3221225477_with_error_or_fallback(monkeypatch, bad_line: str):
    monkeypatch.setattr(backend.os, "name", "nt")
    log = f"{CLEAN_SUMMARY}\n{bad_line}"
    with pytest.raises(EnvironmentError):
        Video2XBackend.check_inference(3221225477, log, 2)


@pytest.mark.parametrize(
    "missing_marker",
    [
        "Video processed successfully",
        "====== Video2X Processing summary ======",
        "Total frames processed:",
        "Output written to:",
    ],
)
def test_check_inference_rejects_3221225477_with_incomplete_summary(monkeypatch, missing_marker: str):
    monkeypatch.setattr(backend.os, "name", "nt")
    incomplete = CLEAN_SUMMARY.replace(missing_marker, "TRUNCATED")
    with pytest.raises(EnvironmentError):
        Video2XBackend.check_inference(3221225477, incomplete, 2)


def test_parse_vulkan_devices_vendors_types_and_software_filter():
    amd = Video2XBackend.parse_vulkan_devices(AMD_DISCRETE_OUT)
    assert len(amd) == 1
    assert amd[0]["vendor"] == "AMD"
    assert amd[0]["vendor_id"] == 0x1002
    assert amd[0]["is_discrete"] is True
    assert amd[0]["is_integrated"] is False
    assert amd[0]["is_software"] is False

    intel = Video2XBackend.parse_vulkan_devices(INTEL_IGPU_OUT)
    assert len(intel) == 1
    assert intel[0]["vendor"] == "Intel"
    assert intel[0]["is_integrated"] is True
    assert intel[0]["is_discrete"] is False

    amd_i = Video2XBackend.parse_vulkan_devices(AMD_IGPU_OUT)
    assert len(amd_i) == 1
    assert amd_i[0]["vendor"] == "AMD"
    assert amd_i[0]["is_integrated"] is True

    # 默认过滤 llvmpipe 等软渲染设备
    mixed_hw = Video2XBackend.parse_vulkan_devices(MIXED_DUAL_AND_SW_OUT)
    assert [d["index"] for d in mixed_hw] == [0, 1]
    assert mixed_hw[0]["vendor"] == "Intel" and mixed_hw[0]["is_integrated"] is True
    assert mixed_hw[1]["vendor"] == "AMD" and mixed_hw[1]["is_discrete"] is True

    # include_software=True 保留并标记软件设备
    mixed_all = Video2XBackend.parse_vulkan_devices(MIXED_DUAL_AND_SW_OUT, include_software=True)
    assert [d["index"] for d in mixed_all] == [0, 1, 2]
    assert mixed_all[2]["is_software"] is True

    # 无 Vendor ID 时回退到名称关键词识别，无 Device ID 时仍能解析
    no_vid_out = "0. NVIDIA GeForce RTX 3060\n\tType: Discrete GPU\n"
    parsed_no_vid = Video2XBackend.parse_vulkan_devices(no_vid_out)
    assert len(parsed_no_vid) == 1
    assert parsed_no_vid[0]["vendor"] == "NVIDIA"
    assert parsed_no_vid[0]["device_id"] is None
    assert parsed_no_vid[0]["is_discrete"] is True

    # 纯软件渲染输出被完全过滤
    assert Video2XBackend.parse_vulkan_devices(ONLY_SW_OUT) == []


def test_select_device_and_check_vram_amd_discrete(tmp_path: Path, monkeypatch, caplog):
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])
    b = _make_fake_backend(tmp_path, AMD_DISCRETE_OUT)
    idx, hw = b.select_device()
    assert idx == 0
    assert hw["vendor"] == "AMD"
    assert hw["is_discrete"] is True

    with caplog.at_level(logging.INFO):
        assert b.check_vram() is None
    assert "非 NVIDIA" in caplog.text

    info = b.check(run_smoke_test=False)
    assert info["available"] is True
    assert info["selected_device"] == 0
    assert len(info["vulkan_devices"]) == 1
    assert info["vulkan_devices"][0]["selected"] is True
    assert info["vulkan_devices"][0]["vendor"] == "AMD"


@pytest.mark.parametrize("dev_out,vendor", [(INTEL_IGPU_OUT, "Intel"), (AMD_IGPU_OUT, "AMD")])
def test_select_device_and_check_vram_igpu_only(tmp_path: Path, monkeypatch, caplog, dev_out: str, vendor: str):
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])
    b = _make_fake_backend(tmp_path, dev_out)
    idx, hw = b.select_device()
    assert idx == 0
    assert hw["vendor"] == vendor
    assert hw["is_integrated"] is True

    with caplog.at_level(logging.INFO):
        assert b.check_vram() is None
    assert "核显" in caplog.text
    assert "共享内存" in caplog.text
    assert "较慢" in caplog.text


def test_select_device_dual_gpu_priority_and_manual_override(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])

    # 核显在前、AMD 独显在后：自动选独显 (index 1)
    auto_b = _make_fake_backend(tmp_path, MIXED_DUAL_AND_SW_OUT)
    idx, hw = auto_b.select_device()
    assert idx == 1
    assert hw["vendor"] == "AMD" and hw["is_discrete"] is True

    # 显式指定核显 (index 0)：允许切换
    igpu_b = _make_fake_backend(tmp_path, MIXED_DUAL_AND_SW_OUT, device=0)
    idx0, hw0 = igpu_b.select_device()
    assert idx0 == 0
    assert hw0["vendor"] == "Intel" and hw0["is_integrated"] is True

    # 双独显 (AMD 0 + NVIDIA 1)：自动优先 NVIDIA 兼容
    nv_b = _make_fake_backend(tmp_path, DUAL_DISCRETE_OUT)
    nv_idx, nv_hw = nv_b.select_device()
    assert nv_idx == 1
    assert nv_hw["vendor"] == "NVIDIA"

    # 显式指定软渲染器 (index 2 llvmpipe)：报错拦截
    sw_b = _make_fake_backend(tmp_path, MIXED_DUAL_AND_SW_OUT, device=2)
    with pytest.raises(DeviceSelectionError, match="软件渲染器"):
        sw_b.select_device()

    # 显式指定越界索引：报错拦截
    oob_b = _make_fake_backend(tmp_path, MIXED_DUAL_AND_SW_OUT, device=99)
    with pytest.raises(DeviceSelectionError, match="99"):
        oob_b.select_device()


def test_select_device_and_vram_survive_broken_nvidia_smi(tmp_path: Path, monkeypatch, caplog):
    def _boom(_bin: str):
        raise EnvironmentError("nvidia-smi corrupted or driver mismatch")

    monkeypatch.setattr(backend, "query_nvidia_gpus", _boom)
    b = _make_fake_backend(tmp_path, AMD_DISCRETE_OUT)
    with caplog.at_level(logging.WARNING):
        idx, hw = b.select_device()
    assert idx == 0
    assert hw["vendor"] == "AMD"
    assert "nvidia-smi" in caplog.text
    assert b.check_vram() is None


def test_select_device_errors_when_no_hardware_vulkan(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])
    b_sw = _make_fake_backend(tmp_path, ONLY_SW_OUT)
    with pytest.raises(DeviceSelectionError, match="未检测到支持 Vulkan"):
        b_sw.select_device()

    b_empty = _make_fake_backend(tmp_path, "")
    with pytest.raises(DeviceSelectionError, match="未检测到支持 Vulkan"):
        b_empty.select_device()


def test_check_vram_keeps_nvidia_low_vram_logic(tmp_path: Path, monkeypatch):
    fake_nv = [
        {
            "name": "NVIDIA GeForce RTX 4060",
            "driver": "560.0",
            "total_mib": 8192,
            "free_mib": 512,
            "pci_id": "288210DE",
            "device_id": 0x2882,
            "utilization": "10",
            "bus": "0000:01:00.0",
        }
    ]
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: fake_nv)
    strict_b = _make_fake_backend(tmp_path, DUAL_DISCRETE_OUT, strict_vram=True, min_free_vram_mib=1536)
    with pytest.raises(EnvironmentError, match="512 MiB"):
        strict_b.check_vram()

    warn_b = _make_fake_backend(tmp_path, DUAL_DISCRETE_OUT, strict_vram=False, min_free_vram_mib=1536)
    assert warn_b.check_vram() == fake_nv[0]


def test_system_check_amd_and_stale_device_fallback(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "framescale.config.json"
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        device=None,
    )

    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])
    monkeypatch.setattr(
        media,
        "check_encoder",
        lambda codec, _cfg=None: (
            {"available": True, "detail": "libx264 ok"}
            if codec == "libx264"
            else {"available": False, "detail": "no nvenc"}
        ),
    )

    class _FakeAmdBackend(UpscaleBackend):
        name = "Video2X/ncnn/Vulkan"

        def __init__(self, c: config.AppConfig) -> None:
            self.cfg = c

        def check(self, *, run_smoke_test: bool = False, scales: tuple[int, ...] = (2, 4)) -> dict:
            if self.cfg.device == 99:
                raise DeviceSelectionError("Video2X 未找到指定的 Vulkan 设备索引：99")
            devs = [
                {
                    "index": 0,
                    "name": "AMD Radeon RX 7800 XT",
                    "type": "Discrete GPU",
                    "vendor": "AMD",
                    "vendor_id": "0x1002",
                    "device_id": "0x747e",
                    "is_discrete": True,
                    "is_integrated": False,
                    "selected": True,
                }
            ]
            return {
                "available": True,
                "backend": self.name,
                "selected_device": 0,
                "selected_device_info": devs[0],
                "vulkan_devices": devs,
                "gpu": devs[0],
            }

        def runtime_spec(self, scale: int) -> dict:
            return {"backend": self.name, "scale": scale}

        def upscale_nut(self, *args, **kwargs) -> None:
            raise NotImplementedError

        def open_stream(self, *args, **kwargs):
            raise NotImplementedError

    svc = FrameScaleService(cfg=cfg, config_path=cfg_path, backend_factory=lambda c: _FakeAmdBackend(c))
    client = TestClient(create_app(svc))
    try:
        # 1. 纯 AMD + 无 NVENC：system_check 应 ok=True，vulkan_devices 非空，gpus=[]
        r = client.get("/api/system/check")
        assert r.status_code == 200
        sc = r.json()
        assert sc["ok"] is True
        assert sc["gpus"] == []
        assert sc["nvenc_available"] is False
        assert len(sc["vulkan_devices"]) == 1
        assert sc["selected_device"]["name"] == "AMD Radeon RX 7800 XT"
        assert sc["device_warning"] is None

        # 2. device 配置保存与重置（支持索引、"auto"、null，并拦截非法值）
        assert client.patch("/api/config", json={"device": 1}).json()["device"] == 1
        assert config.load_app_config(cfg_path).device == 1
        assert client.patch("/api/config", json={"device": "auto"}).json()["device"] is None
        assert config.load_app_config(cfg_path).device is None
        assert client.patch("/api/config", json={"device": 99}).json()["device"] == 99
        assert client.patch("/api/config", json={"device": -1}).status_code == 422
        assert client.patch("/api/config", json={"device": True}).status_code == 422
        assert client.patch("/api/config", json={"device": "gpu0"}).status_code == 422

        # 3. 已保存设备 99 失效时，system_check 自动回退并给出 device_warning
        sc_fb = client.get("/api/system/check").json()
        assert sc_fb["ok"] is True
        assert sc_fb["selected_device"]["index"] == 0
        assert sc_fb["device_warning"] is not None
        assert "99" in sc_fb["device_warning"]
        assert sc_fb["video2x"]["device_fallback"]["requested_device"] == 99

        # 4. 通过 null 重置回自动选择
        assert client.patch("/api/config", json={"device": None}).json()["device"] is None
        assert config.load_app_config(cfg_path).device is None

        # 5. 前端设置抽屉与提示文案存在
        html = client.get("/").text
        assert 'id="settingDevice"' in html
        assert 'id="settingDeviceStatus"' in html
        assert 'id="settingDeviceHint"' in html
        app_js = client.get("/static/js/app.js").text
        zh_locale = client.get("/static/locales/zh-CN.json").json()
        assert 't("settings.device_integrated_warn")' in app_js
        assert 't("preset.nvenc_fallback_hint")' in app_js
        assert "当前使用核显进行 AI 超分，处理速度可能较慢" in zh_locale["settings.device_integrated_warn"]
        assert "NVENC" in zh_locale["preset.nvenc_fallback_hint"]
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_encoder_fallback_to_libx264_when_nvenc_unavailable(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "output"),
        encoder_codec="h264_nvenc",
        crf=19,
        x264_preset="medium",
        nvenc_preset="p7",
    )

    def fake_check_available(self: media.Encoding, _cfg=None):
        if self.codec == "h264_nvenc":
            raise EnvironmentError("Cannot load nvcuda.dll")
        return None

    monkeypatch.setattr(media.Encoding, "check_available", fake_check_available)
    nv_enc = media.Encoding(codec="h264_nvenc", crf=19, cq=20, preset="p7", gop_seconds=2)
    eff, reason = media.resolve_encoding_with_fallback(nv_enc, cfg)
    assert eff.codec == "libx264"
    assert eff.crf == 19
    assert eff.preset == "medium"
    assert reason is not None and "nvcuda" in reason


def test_cli_check_json_includes_vulkan_devices(tmp_path: Path, monkeypatch, capsys):
    fake_backend = _make_fake_backend(tmp_path, MIXED_DUAL_AND_SW_OUT)
    monkeypatch.setattr(backend, "query_nvidia_gpus", lambda _bin: [])
    monkeypatch.setattr(run_cli, "Video2XBackend", lambda _cfg: fake_backend)
    monkeypatch.setattr(
        media,
        "check_encoder",
        lambda codec, _cfg=None: (
            {"available": True, "detail": "ok"} if codec == "libx264" else {"available": False, "detail": "no nvenc"}
        ),
    )
    cfg = fake_backend.cfg
    args = run_cli.build_parser().parse_args(["check", "--skip-smoke", "--json"])
    rc = run_cli.cmd_check(args, cfg)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["gpus"] == []
    assert payload["nvenc_available"] is False
    assert [d["index"] for d in payload["vulkan_devices"]] == [0, 1]
    assert payload["selected_device"]["index"] == 1
    assert payload["selected_device"]["vendor"] == "AMD"


def test_app_config_device_auto_normalization(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    cfg_path.write_text(json.dumps({"device": "auto"}), encoding="utf-8")
    loaded = config.load_app_config(cfg_path)
    assert loaded.device is None

    cfg_path.write_text(json.dumps({"device": 0}), encoding="utf-8")
    assert config.load_app_config(cfg_path).device == 0

    with pytest.raises(ValueError, match="device"):
        config.AppConfig(device=-2)
    with pytest.raises(ValueError, match="device"):
        config.AppConfig(device=True)  # type: ignore[arg-type]
