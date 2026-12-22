"""极简非交互命令行入口，提供环境自检（check）、两阶段执行（execute）与免确认三异步直跑（direct）。"""
from __future__ import annotations

import argparse
import json
import logging
import platform
import shutil
import sys
from pathlib import Path

if __package__ in (None, ""):
    _src_root = str(Path(__file__).resolve().parent.parent)
    if _src_root not in sys.path:
        sys.path.insert(0, _src_root)

from framescale import config
from framescale import direct_pipeline
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale.backend import Video2XBackend, build_model_groups, discover_models, safe_query_nvidia_gpus
from framescale.common import LOG, MediaError, command, load_record, normalize_local_path
from framescale.storage import writer_lock


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="FrameScale 非交互后端 CLI（check / execute / direct）"
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_check = sub.add_parser("check", help="检查 FFmpeg/FFprobe、NVENC、GPU/Vulkan、Video2X 与模型目录")
    p_check.add_argument("--skip-smoke", action="store_true", help="跳过 2 帧 Video2X 最小超分冒烟测试")
    p_check.add_argument("--video2x", type=Path, help="显式指定 video2x 可执行文件路径")
    p_check.add_argument("--models-dir", type=Path, help="显式指定 models 目录路径")
    p_check.add_argument("--device", type=int, help="显式指定 Vulkan 设备索引")
    p_check.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")

    p_exec = sub.add_parser("execute", help="读取已确认并导出的 plan.json，无头执行第二阶段（超分 ∥ 编码）")
    p_exec.add_argument("--plan", type=Path, required=True, help="第一阶段导出锁定的 plan.json 路径")
    p_exec.add_argument("--input", type=Path, help="覆盖 plan.json 中的源视频路径（跨平台迁移执行时使用）")
    p_exec.add_argument("--output", type=Path, help="覆盖输出目录路径")
    p_exec.add_argument("--video2x", type=Path, help="显式指定 video2x 可执行文件路径")
    p_exec.add_argument("--models-dir", type=Path, help="显式指定 models 目录路径")
    p_exec.add_argument("--encoder", choices=("cpu", "gpu"), help="覆盖编码器（cpu=libx264, gpu=h264_nvenc）")
    p_exec.add_argument("--device", type=int, help="显式指定 Vulkan 设备索引")
    p_exec.add_argument("--chunk-frames", type=int, help="覆盖单次 Video2X 分块帧数")
    p_exec.add_argument("--transport", choices=("auto", "chunked", "pipe"), help="覆盖超分传输模式")
    p_exec.add_argument("--fresh", action="store_true", help="忽略已有本地检查点并从第 0 帧重新执行")
    p_exec.add_argument("--json", action="store_true", help="以 JSON 格式输出执行结果")

    p_direct = sub.add_parser("direct", help="免人工确认直接执行三异步并行流水线（判重 ∥ 超分 ∥ 编码）")
    p_direct.add_argument("--input", type=Path, required=True, help="源视频路径")
    p_direct.add_argument("--output", type=Path, help="覆盖输出目录路径")
    p_direct.add_argument(
        "--strategy",
        type=reuse.normalize_strategy,
        help="判重策略：reuse 或 off（旧值 dual_rep/adjacent 自动兼容为 reuse，默认使用全局配置）",
    )
    p_direct.add_argument("--strictness", type=int, help="宽松度 0..100（默认使用全局配置 30）")
    p_direct.add_argument("--slow-ratio", type=float, help="上下帧缓动系数 k，范围 0.1..1.0（默认使用全局配置 0.5）")
    p_direct.add_argument("--scale", choices=("auto", "2", "3", "4"), help="超分倍率（默认 2）")
    p_direct.add_argument("--video2x", type=Path, help="显式指定 video2x 可执行文件路径")
    p_direct.add_argument("--models-dir", type=Path, help="显式指定 models 目录路径")
    p_direct.add_argument("--encoder", choices=("cpu", "gpu"), help="覆盖编码器（cpu=libx264, gpu=h264_nvenc）")
    p_direct.add_argument("--device", type=int, help="显式指定 Vulkan 设备索引")
    p_direct.add_argument("--chunk-frames", type=int, help="覆盖单次 Video2X 分块帧数")
    p_direct.add_argument("--transport", choices=("auto", "chunked", "pipe"), help="覆盖超分传输模式")
    p_direct.add_argument("--fresh", action="store_true", help="忽略已有本地检查点并从第 0 帧重新执行")
    p_direct.add_argument("--json", action="store_true", help="以 JSON 格式输出执行结果")
    return parser


def _probe_binary(exe: str) -> dict:
    resolved = shutil.which(exe) or (exe if Path(exe).is_file() else None)
    if not resolved:
        return {"available": False, "path": None, "version": None}
    try:
        first_line = command([resolved, "-version"], timeout=10).decode("utf-8", "replace").splitlines()[0]
        return {"available": True, "path": resolved, "version": first_line}
    except Exception as exc:
        return {"available": False, "path": resolved, "version": str(exc)}


def cmd_check(args: argparse.Namespace, cfg: config.AppConfig) -> int:
    if args.video2x:
        cfg.video2x_bin = str(normalize_local_path(args.video2x))
    if args.models_dir:
        cfg.video2x_models_dir = str(normalize_local_path(args.models_dir))
    if args.device is not None:
        cfg.device = args.device

    ffmpeg_info = _probe_binary(cfg.ffmpeg_bin)
    ffprobe_info = _probe_binary(cfg.ffprobe_bin)
    encoders = {
        "libx264": media.check_encoder("libx264", cfg),
        "h264_nvenc": media.check_encoder("h264_nvenc", cfg),
    }
    nvenc_available = bool(encoders["h264_nvenc"]["available"])
    gpus, _nvidia_err = safe_query_nvidia_gpus(cfg.nvidia_smi_bin)

    try:
        backend = Video2XBackend(cfg)
        v2x_info = backend.check(run_smoke_test=not args.skip_smoke)
    except Exception as exc:
        v2x_info = {"available": False, "error": str(exc)}

    vulkan_devices = list(v2x_info.get("vulkan_devices") or [])
    selected_device = v2x_info.get("selected_device_info")
    if selected_device is None and vulkan_devices:
        selected_device = next((d for d in vulkan_devices if d.get("selected")), None)

    ok = (
        bool(ffmpeg_info["available"])
        and bool(ffprobe_info["available"])
        and bool(encoders["libx264"]["available"])
        and bool(v2x_info.get("available"))
    )
    models_info = discover_models(cfg.resolved_models_dir())
    model_groups = build_model_groups(models_info)
    report = {
        "ok": ok,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "ffmpeg": ffmpeg_info,
        "ffprobe": ffprobe_info,
        "encoders": encoders,
        "gpus": gpus,
        "vulkan_devices": vulkan_devices,
        "selected_device": selected_device,
        "nvenc_available": nvenc_available,
        "video2x": v2x_info,
        "models": models_info,
        "model_groups": model_groups,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Python:   {report['python']} ({report['platform']})")
        print(f"FFmpeg:   {'OK' if ffmpeg_info['available'] else 'MISSING'} -> {ffmpeg_info.get('path')}")
        print(f"FFprobe:  {'OK' if ffprobe_info['available'] else 'MISSING'} -> {ffprobe_info.get('path')}")
        print(f"libx264:  {encoders['libx264']}")
        nvenc_text = encoders["h264_nvenc"] if nvenc_available else "不可用（将自动回退使用 CPU libx264 编码）"
        print(f"NVENC:    {nvenc_text}")
        if gpus:
            print(f"NVIDIA:   {gpus}")
        if vulkan_devices:
            dev_lines = []
            for d in vulkan_devices:
                kind = "独显" if d.get("is_discrete") else "核显" if d.get("is_integrated") else (d.get("type") or "Vulkan")
                mark = " *" if d.get("selected") else ""
                dev_lines.append(f"[{d['index']}] {d['name']} ({d.get('vendor', 'Other')}/{kind}){mark}")
            print(f"Vulkan:   {', '.join(dev_lines)}")
        if selected_device:
            kind = "独显" if selected_device.get("is_discrete") else "核显" if selected_device.get("is_integrated") else (selected_device.get("type") or "Vulkan")
            print(f"推理设备: [{selected_device['index']}] {selected_device['name']} ({kind})")
        print(f"Video2X:  {json.dumps(v2x_info, ensure_ascii=False)}")
        print(f"总体结果: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def cmd_execute(args: argparse.Namespace, cfg: config.AppConfig) -> int:
    plan_path = normalize_local_path(args.plan)
    plan = load_record(plan_path)
    if plan is None:
        raise MediaError(f"无法读取任务包：{plan_path}")

    if args.video2x:
        cfg.video2x_bin = str(normalize_local_path(args.video2x))
    if args.models_dir:
        cfg.video2x_models_dir = str(normalize_local_path(args.models_dir))
    if args.device is not None:
        cfg.device = args.device
    if args.chunk_frames is not None:
        cfg.chunk_frames = args.chunk_frames
    if args.transport is not None:
        cfg.transport_mode = args.transport
    exec_spec = dict(plan.get("execution_spec") or {})
    if exec_spec.get("model") and config.is_valid_model_id(exec_spec["model"]):
        cfg.model = str(exec_spec["model"]).strip()
    if exec_spec.get("noise") is not None:
        cfg.noise = int(exec_spec["noise"])
    if args.encoder is not None:
        exec_spec["encoder_codec"] = "h264_nvenc" if args.encoder == "gpu" else "libx264"
        exec_spec["preset"] = cfg.nvenc_preset if args.encoder == "gpu" else cfg.x264_preset
        plan["execution_spec"] = exec_spec

    backend = Video2XBackend(cfg)
    with writer_lock(cfg.runtime_path, str(plan_path)):
        def _progress(snap: dict) -> None:
            if not args.json:
                LOG.info(
                    "进度 [%s] 超分 %s/%s · 编码 %s/%s · 复用率 %.2f%%",
                    snap.get("stage"),
                    snap.get("infer_done"),
                    snap.get("infer_total"),
                    snap.get("encode_done"),
                    snap.get("encode_total"),
                    float(snap.get("reuse_rate", 0.0)) * 100,
                )

        result = pipeline.execute_plan(
            plan,
            backend,
            source_path_override=args.input,
            output_dir_override=args.output,
            cfg=cfg,
            on_progress=_progress,
            fresh=args.fresh,
        )

    payload = {
        "video_id": result.video_id,
        "analysis_id": result.analysis_id,
        "output_path": str(result.output_path),
        "total_frames": result.total_frames,
        "infer_frames": result.infer_frames,
        "reuse_frames": result.reuse_frames,
        "reuse_rate": result.reuse_rate,
        "elapsed_s": result.elapsed_s,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"执行完成：{result.output_path}（耗时 {result.elapsed_s:.2f}s，复用率 {result.reuse_rate:.2%}）")
    return 0


def cmd_direct(args: argparse.Namespace, cfg: config.AppConfig) -> int:
    src_path = normalize_local_path(args.input)
    if args.video2x:
        cfg.video2x_bin = str(normalize_local_path(args.video2x))
    if args.models_dir:
        cfg.video2x_models_dir = str(normalize_local_path(args.models_dir))
    if args.device is not None:
        cfg.device = args.device
    if args.chunk_frames is not None:
        cfg.chunk_frames = args.chunk_frames
    if args.transport is not None:
        cfg.transport_mode = args.transport
    if args.strategy is not None:
        cfg.strategy = args.strategy
    if args.strictness is not None:
        cfg.strictness = args.strictness
    if args.slow_ratio is not None:
        cfg.slow_ratio = args.slow_ratio
    if args.scale is not None:
        cfg.scale_mode = args.scale
    if args.encoder is not None:
        cfg.encoder_codec = "h264_nvenc" if args.encoder == "gpu" else "libx264"
    cfg.validate()

    reuse_cfg = reuse.ReuseConfig(
        strategy=cfg.strategy,
        strictness=cfg.strictness,
        slow_ratio=cfg.slow_ratio,
    )
    scale_override = None if cfg.scale_mode == "auto" else int(cfg.scale_mode)
    backend = Video2XBackend(cfg)
    with writer_lock(cfg.runtime_path, f"direct:{src_path}"):
        def _progress(snap: dict) -> None:
            if not args.json:
                wait_tag = " [等待 GPU 队列]" if snap.get("waiting_infer_queue") else ""
                LOG.info(
                    "进度 [%s] 判重 %s/%s%s · 超分 %s/%s%s · 编码 %s/%s · 复用率 %.2f%%",
                    snap.get("stage"),
                    snap.get("detect_done"),
                    snap.get("detect_total"),
                    wait_tag,
                    snap.get("infer_done"),
                    snap.get("infer_total"),
                    "*" if snap.get("infer_total_provisional") else "",
                    snap.get("encode_done"),
                    snap.get("encode_total"),
                    float(snap.get("reuse_rate", 0.0)) * 100,
                )

        result = direct_pipeline.execute_direct(
            src_path,
            backend,
            reuse_cfg=reuse_cfg,
            scale_override=scale_override,
            output_dir_override=args.output,
            cfg=cfg,
            on_progress=_progress,
            fresh=args.fresh,
        )

    payload = {
        "workflow_mode": "direct_3stage",
        "strategy": result.strategy,
        "strictness": result.strictness,
        "slow_ratio": result.slow_ratio,
        "output_path": str(result.output_path),
        "total_frames": result.total_frames,
        "infer_frames": result.infer_frames,
        "reuse_frames": result.reuse_frames,
        "exact_frames": result.exact_frames,
        "approximate_frames": result.approximate_frames,
        "reuse_rate": result.reuse_rate,
        "elapsed_s": result.elapsed_s,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"三异步直跑完成：{result.output_path}（耗时 {result.elapsed_s:.2f}s，复用率 {result.reuse_rate:.2%}）"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = config.load_app_config()
    if args.action == "check":
        return cmd_check(args, cfg)
    if args.action == "execute":
        return cmd_execute(args, cfg)
    if args.action == "direct":
        return cmd_direct(args, cfg)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
