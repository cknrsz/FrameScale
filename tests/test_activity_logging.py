from __future__ import annotations

import json
import logging
import sys
import time
from fractions import Fraction
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from framescale import backend
from framescale import common
from framescale import config
from framescale import desktop
from framescale import media
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend, Video2XBackend
from framescale.common import EnvironmentError, MediaError, format_error_detail, format_user_error
from framescale.service import FrameScaleService


def _make_video(path: Path, cfg: config.AppConfig, *, frames: int = 24, size: tuple[int, int] = (160, 120)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    cw, ch = w // 2, h // 2
    frame = bytes([48]) * (w * h) + bytes([128]) * (cw * ch) + bytes([128]) * (cw * ch)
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
        pipe.write(frame * frames)
    return path


def test_format_user_error_covers_common_cases():
    # 磁盘空间不足并提取大小
    msg = format_user_error(MediaError("F:\\tmp 空间不足：当前 1,073,741,824 B，需要 3,221,225,472 B"))
    assert "磁盘空间不足" in msg
    assert "1.0 GiB" in msg
    assert "3.0 GiB" in msg

    # 输入文件不存在 / 权限 / 无效路径
    assert "不存在" in format_user_error(FileNotFoundError("no such file: demo.mp4"))
    assert "权限不足" in format_user_error(PermissionError("Access is denied"))
    assert "路径无效" in format_user_error(MediaError("无效路径：bad*path"))

    # 媒体规范不支持
    assert "可变帧率" in format_user_error(MediaError("帧率声明不兼容：avg=30，r=24"))
    assert "HDR" in format_user_error(MediaError("HDR 传输函数暂不支持"))
    assert "yuv420p" in format_user_error(MediaError("仅支持 8 位渐进 yuv420p 解码帧"))
    assert "旋转" in format_user_error(MediaError("显示旋转、HDR 或其他视频流 side data 暂不支持"))

    # 缺失依赖与 Video2X / Vulkan / 显存
    assert "FFmpeg" in format_user_error(EnvironmentError("命令启动或执行失败：ffmpeg：[Errno 2]"))
    assert "Video2X" in format_user_error(EnvironmentError("Video2X x2 推理失败 (exit=1)：vkQueueSubmit returned -4"))
    assert "显存不足" in format_user_error(EnvironmentError("CUDA/Vulkan out of memory"))

    # 封装与校验
    assert "封装失败" in format_user_error(MediaError("容器 标签无法在目标容器保持"), stage="最终媒体流封装")
    assert "校验未通过" in format_user_error(MediaError("实际帧数 23，预期 24"), stage="视频完整解码与时间戳校验")

    # 断点损坏
    assert "断点" in format_user_error(MediaError("任务包 mapping_sha256 校验失败"))

    # 兜底剔除命令行与堆栈
    raw = (
        "Traceback (most recent call last):\n"
        '  File "a.py", line 10, in foo\n'
        "ffmpeg -i a.mp4 -c:v libx264 b.mp4\n"
        "MediaError: 自定义可读错误说明。后续冗余说明"
    )
    fallback = format_user_error(raw)
    assert fallback == "自定义可读错误说明。"
    assert "Traceback" not in fallback
    assert "ffmpeg -i" not in fallback

    # 技术详情带阶段与退出码且长度受控
    err = EnvironmentError("X" * 2000)
    err.stage = "Video2X 推理"
    err.exit_code = 42
    detail = format_error_detail(err, max_chars=800)
    assert len(detail) <= 800
    assert "阶段: Video2X 推理" in detail
    assert "退出码: 42" in detail


def test_activity_jsonl_persistence_truncation_corrupt_skip_and_clear_preserves_dev_log(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    cfg.logs_path.mkdir(parents=True, exist_ok=True)
    dev_log = cfg.logs_path / "desktop.log"
    dev_log.write_text("DEV LOG KEEP ME\n", encoding="utf-8")

    # 预先写入坏行 + 超过 1000 条的有效记录
    activity_file = cfg.data_path / "activity.jsonl"
    activity_file.parent.mkdir(parents=True, exist_ok=True)
    lines = ["{not valid json", "123", '{"no_message": true}']
    for idx in range(1, 1051):
        lines.append(
            json.dumps(
                {
                    "id": idx,
                    "ts": "2026-12-18T12:00:00+08:00",
                    "level": "warn" if idx % 100 == 0 else "info",
                    "stage": "系统",
                    "message": f"历史条目 {idx}",
                },
                ensure_ascii=False,
            )
        )
    activity_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    res = svc.get_logs(limit=1000)
    assert res["total"] == 1000
    assert len(res["items"]) == 1000
    assert res["items"][0]["message"] == "历史条目 1050"
    assert res["items"][-1]["message"] == "历史条目 51"
    assert Path(res["log_dir"]) == cfg.logs_path

    # level 筛选
    warn_res = svc.get_logs(level="warn_error", limit=100)
    assert all(item["level"] in {"warn", "error"} for item in warn_res["items"])
    assert len(warn_res["items"]) == 10

    # 清空接口仅清除活动记录，严禁影响 desktop.log
    client = TestClient(create_app(svc))
    clr = client.delete("/api/logs")
    assert clr.status_code == 200
    assert clr.json()["cleared"] is True
    assert clr.json()["count"] == 1000
    assert not activity_file.exists()
    assert dev_log.read_text(encoding="utf-8") == "DEV LOG KEEP ME\n"

    # 重启回读确认已清空
    svc2 = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    assert svc2.get_logs()["items"] == []


def test_lifecycle_activity_logs_and_sse_events(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src = _make_video(tmp_path / "media_dir" / "clip.mp4", cfg, frames=24)
    bad = tmp_path / "media_dir" / "notes.txt"
    bad.write_text("bad", encoding="utf-8")

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    sub_q = svc.subscribe()
    client = TestClient(create_app(svc))

    # 1. 入队 + 跳过
    add_resp = client.post(
        "/api/videos",
        json={"paths": [str(src), str(bad)], "overrides": {"workflow_mode": "two_stage", "strategy": "off"}},
    )
    assert add_resp.status_code == 200
    vid = add_resp.json()["added"][0]["video_id"]

    # 2. 确认锁定
    assert client.post(f"/api/videos/{vid}/confirm").status_code == 200

    # 3. 修改预设解除锁定
    assert client.patch(f"/api/videos/{vid}/config", json={"crf": 20}).status_code == 200

    # 4. 取消（彻底清理断点与临时文件并移出队列）
    rc = client.post(f"/api/videos/{vid}/cancel")
    assert rc.status_code == 200
    assert rc.json()["removed"] is True
    assert client.get(f"/api/videos/{vid}/status").status_code == 404
    assert not svc.storage.task_dir(vid).exists()

    # 重新入队以测试失败场景
    vid = client.post(
        "/api/videos",
        json={"paths": [str(src)], "overrides": {"workflow_mode": "two_stage", "strategy": "off"}},
    ).json()["added"][0]["video_id"]

    # 5. 模拟执行失败 -> 人话原因 + stage + detail
    def _failing_backend(_c):
        class _FailBackend(MockUpscaleBackend):
            def upscale_nut(self, *args, **kwargs):
                raise EnvironmentError("Video2X x2 推理失败 (exit=1)：CUDA/Vulkan out of memory")

            def open_stream(self, *args, **kwargs):
                raise EnvironmentError("Video2X x2 推理失败 (exit=1)：CUDA/Vulkan out of memory")

        return _FailBackend(_c)

    svc_fail = FrameScaleService(cfg=cfg, backend_factory=_failing_backend)
    sub_fail = svc_fail.subscribe()
    client_fail = TestClient(create_app(svc_fail))
    assert client_fail.post(f"/api/videos/{vid}/confirm").status_code == 200
    assert client_fail.post(f"/api/videos/{vid}/start").status_code == 200
    deadline = time.monotonic() + 20
    st = {}
    while time.monotonic() < deadline:
        st = client_fail.get(f"/api/videos/{vid}/status").json()
        if st["status"] in {"failed", "completed"}:
            break
        time.sleep(0.05)
    assert st["status"] == "failed"
    assert "显存不足" in (st.get("error_reason") or "")
    assert st.get("error_stage")

    # 检查活动记录包含关键节点
    logs = client.get("/api/logs", params={"limit": 200}).json()["items"]
    msgs = [item["message"] for item in logs]
    assert any("已添加 1 个视频" in m for m in msgs)
    assert any("入队跳过" in m for m in msgs)
    assert any("确认锁定" in m for m in msgs)
    assert any("已解除确认锁定" in m for m in msgs)
    assert any("已取消任务并清理断点与临时文件" in m for m in msgs)

    # 检查 SSE 推送了 activity_log
    sse_events = []
    while not sub_q.empty():
        sse_events.append(sub_q.get_nowait())
    assert any(ev["event"] == "activity_log" for ev in sse_events)

    fail_sse = []
    while not sub_fail.empty():
        ev = sub_fail.get_nowait()
        if ev["event"] == "activity_log" and ev["data"].get("level") == "error":
            fail_sse.append(ev["data"])
    assert fail_sse
    assert "显存不足" in (fail_sse[0].get("reason") or "")


def test_non_frozen_configure_logging_rotating_and_dedup(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "stderr", sys.__stderr__)

    root = logging.getLogger()
    before_handlers = list(root.handlers)
    try:
        log_path1 = desktop._configure_logging(cfg)
        log_path2 = desktop._configure_logging(cfg)
        assert log_path1 == (cfg.logs_path / "desktop.log").resolve()
        assert log_path2 == log_path1

        matching = [
            h
            for h in root.handlers
            if isinstance(h, RotatingFileHandler)
            and Path(h.baseFilename).resolve() == log_path1
        ]
        assert len(matching) == 1
        assert matching[0].maxBytes == 5 * 1024 * 1024
        assert matching[0].backupCount == 4

        common.LOG.info("开发日志落盘验证消息")
        matching[0].flush()
        assert "开发日志落盘验证消息" in log_path1.read_text(encoding="utf-8")
    finally:
        for h in list(root.handlers):
            if h not in before_handlers:
                root.removeHandler(h)
                h.close()


def test_video2x_3221225477_safe_pass_does_not_log_user_error(tmp_path: Path, monkeypatch):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    monkeypatch.setattr(backend.os, "name", "nt")

    clean_summary = (
        "[2026-12-18 16:06:03] [info] Video processed successfully\n"
        "====== Video2X Processing summary ======\n"
        "Total frames processed: 24\n"
        "Output written to: out.nut\n"
    )
    Video2XBackend.check_inference(3221225477, clean_summary, 2)

    errors = svc.get_logs(level="error")["items"]
    assert errors == []


def test_default_output_dir_matches_input_video_folder(tmp_path: Path):
    input_dir = tmp_path / "input_folder"
    separate_out_dir = tmp_path / "unused_out_dir"
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(separate_out_dir),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src = _make_video(input_dir / "ep01.mp4", cfg, frames=24)

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    # 后端配置 API 仍保留 output_dir 读写能力
    assert client.patch("/api/config", json={"output_dir": str(separate_out_dir)}).status_code == 200
    assert Path(client.get("/api/config").json()["output_dir"]) == separate_out_dir

    # two_stage confirm 的 plan 输出目录默认为输入视频所在目录
    added = client.post(
        "/api/videos",
        json={"paths": [str(src)], "overrides": {"workflow_mode": "two_stage", "strategy": "off"}},
    ).json()["added"]
    vid = added[0]["video_id"]
    assert client.post(f"/api/videos/{vid}/confirm").status_code == 200
    plan = client.get(f"/api/videos/{vid}/plan").json()
    assert Path(plan["output_spec"]["output_dir"]).resolve() == input_dir.resolve()

    # direct_3stage 实际成片输出到输入视频所在目录
    assert client.patch(f"/api/videos/{vid}/config", json={"workflow_mode": "direct_3stage"}).status_code == 200
    assert client.post(f"/api/videos/{vid}/start").status_code == 200
    deadline = time.monotonic() + 30
    st = {}
    while time.monotonic() < deadline:
        st = client.get(f"/api/videos/{vid}/status").json()
        if st["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert st["status"] == "completed", st
    assert Path(st["output_path"]).resolve().parent == input_dir.resolve()
    assert Path(st["output_path"]).is_file()


def test_frontend_header_and_activity_drawer_markup(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    html = client.get("/").text
    assert "Real-CUGAN · 帧复用" not in html
    assert "btnOutputDir" not in html
    assert "btnActivityLogs" in html
    assert "activityDrawer" in html
    assert "btnOpenLogsDir" in html
    assert "btnErrorViewLogs" in html

    app_js = client.get("/static/js/app.js").text
    assert "环境正常" not in app_js
    assert "activity_log" in app_js


def test_user_cancel_logs_as_info_not_warn_or_error(tmp_path: Path):
    cfg = config.AppConfig(
        data_dir=str(tmp_path / "data"),
        output_dir=str(tmp_path / "out"),
        encoder_codec="libx264",
        x264_preset="ultrafast",
        gop_seconds=1,
    )
    src = _make_video(tmp_path / "cancel_info.mp4", cfg, frames=24)
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    added = client.post(
        "/api/videos",
        json={"paths": [str(src)], "overrides": {"workflow_mode": "two_stage", "strategy": "dual_rep"}},
    ).json()["added"]
    vid = added[0]["video_id"]

    # 用户主动取消应记录为 info，不得触发 warn/error（橙色未读点），并彻底清除队列条目
    r_cancel = client.post(f"/api/videos/{vid}/cancel")
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"
    assert r_cancel.json()["removed"] is True
    assert client.get(f"/api/videos/{vid}/status").status_code == 404
    assert not svc.storage.task_dir(vid).exists()

    logs = client.get("/api/logs", params={"video_id": vid}).json()["items"]
    cancel_logs = [item for item in logs if "已取消" in (item.get("message") or "")]
    assert cancel_logs, logs
    assert all(item["level"] == "info" for item in cancel_logs), cancel_logs


def test_activity_log_i18n_keys_persisted_and_reloaded(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    src = _make_video(tmp_path / "i18n_clip.mp4", cfg, frames=12)
    bad = tmp_path / "notes.txt"
    bad.write_text("bad", encoding="utf-8")

    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    client = TestClient(create_app(svc))

    add_resp = client.post(
        "/api/videos",
        json={"paths": [str(src), str(bad)], "overrides": {"workflow_mode": "two_stage", "strategy": "off"}},
    )
    assert add_resp.status_code == 200
    vid = add_resp.json()["added"][0]["video_id"]
    assert client.post(f"/api/videos/{vid}/confirm").status_code == 200

    # 重启服务验证 activity.jsonl 完整保留 i18n 字段
    svc2 = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    items = svc2.get_logs(limit=50)["items"]
    by_key = {item.get("message_key"): item for item in items if item.get("message_key")}

    assert "logs.msg.added_one_video" in by_key
    assert by_key["logs.msg.added_one_video"]["stage_key"] == "logs.stage.enqueue"

    assert "logs.msg.enqueue_skipped" in by_key
    assert by_key["logs.msg.enqueue_skipped"]["message_params"] == {"name": "notes.txt"}

    assert "logs.msg.review_confirmed" in by_key
    assert by_key["logs.msg.review_confirmed"]["stage_key"] == "logs.stage.review"


def test_classify_user_error_and_map_stage_key():
    key, params, text = common.classify_user_error(
        MediaError("F:\\tmp 空间不足：当前 1,073,741,824 B，需要 3,221,225,472 B")
    )
    assert key == "logs.error.disk_full_sized"
    assert params == {"free": "1.0 GiB", "need": "3.0 GiB"}
    assert "磁盘空间不足" in text

    assert common.classify_user_error(EnvironmentError("CUDA/Vulkan out of memory"))[0] == "logs.error.vram_oom"
    assert common.classify_user_error(FileNotFoundError("no such file"))[0] == "logs.error.file_not_found"
    assert common.classify_user_error(MediaError("HDR 传输函数暂不支持"))[0] == "logs.error.hdr_unsupported"
    assert common.classify_user_error(MediaError("完全自定义错误"))[0] is None

    assert common.map_stage_key("入队") == "logs.stage.enqueue"
    assert common.map_stage_key("媒体探测") == "logs.stage.probe"
    assert common.map_stage_key("预分析") == "logs.stage.analyze"
    assert common.map_stage_key("复查") == "logs.stage.review"
    assert common.map_stage_key("预设") == "logs.stage.preset"
    assert common.map_stage_key("超分") == "logs.stage.upscale"
    assert common.map_stage_key("封装校验") == "logs.stage.mux_verify"
    assert common.map_stage_key("系统") == "logs.stage.system"
