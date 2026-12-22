"""第二阶段（流式/分块超分 ∥ 闭 GOP fMP4 编码与本地检查点）执行流水线。

本模块严格不再调用任何判重逻辑，仅消费第一阶段确认并锁定的 plan.json：
- 生产者线程：从检查点断点帧号起精准 seek 解码源视频，按 mapping 中的 infer 帧号顺序
  通过 Named Pipe 流式会话或分块 NUT 送入 UpscaleBackend 超分，写入有界内存队列；
- 消费者线程：与超分并行运行，按 mapping 顺序消费超分帧并在内存中直接复用 reuse 帧，
  通过 FFmpeg 编码为无 B 帧闭 GOP fMP4 流；
- 碎片收集线程：逐个解析校验 moof+mdat 碎片、重基 sequence/DTS 并原子落盘检查点，
  同时缓存最近已超分代表帧，支持跨 GOP 暂停/恢复与硬崩溃截断续跑。
"""
from __future__ import annotations

import os
import queue
import subprocess
import tempfile
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from framescale import checkpoint
from framescale import config
from framescale import fmp4
from framescale import media
from framescale.backend import UpscaleBackend, Video2XBackend
from framescale.common import (
    DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    LOG,
    SUBPROCESS_FLAGS,
    CancelledError,
    DiskSpaceError,
    MediaError,
    PausedError,
    RateEstimator,
    compute_stream_queue_frames,
    ensure_disk_space,
    fast_file_hash,
    identity,
    normalize_local_path,
    phase,
    safe_unlink,
)
from framescale.reuse import validate_mapping
from framescale.storage import publish_output, writer_lock


@dataclass(frozen=True)
class ExecutionResult:
    video_id: str
    analysis_id: str
    output_path: Path
    total_frames: int
    infer_frames: int
    reuse_frames: int
    reuse_rate: float
    elapsed_s: float
    execution_backend_spec: dict[str, Any]
    media_evidence: dict[str, Any]


@dataclass(frozen=True)
class ImageExecutionResult:
    video_id: str
    output_path: Path
    input_size: tuple[int, int]
    output_size: tuple[int, int]
    scale: int
    output_format: str
    elapsed_s: float
    execution_backend_spec: dict[str, Any]
    media_evidence: dict[str, Any]


def execute_image(
    source_path: Path | str,
    backend: UpscaleBackend,
    *,
    video_id: str = "",
    scale: int = 2,
    output_format: str = config.DEFAULT_IMAGE_OUTPUT_FORMAT,
    output_dir_override: Path | str | None = None,
    cfg: config.AppConfig | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
) -> ImageExecutionResult:
    """执行单张图片的 RGB24 无损色彩超分并原子输出（默认 PNG，保留 Alpha 通道，不删原图）。"""
    eff_cfg = cfg or config.AppConfig()
    src = normalize_local_path(source_path)
    if not src.is_file():
        raise MediaError(f"输入图片不存在：{src}")
    if scale not in {2, 3, 4}:
        raise MediaError(f"不支持的图片放大倍率：{scale}")
    fmt = str(output_format or config.DEFAULT_IMAGE_OUTPUT_FORMAT).strip().lower().lstrip(".")
    if fmt not in config.SUPPORTED_IMAGE_OUTPUT_FORMATS:
        fmt = config.DEFAULT_IMAGE_OUTPUT_FORMAT
    out_dir = normalize_local_path(output_dir_override) if output_dir_override is not None else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    final_dest, _ = media.output_paths(src, out_dir, scale, output_format=fmt, media_type="image")

    def _check_control() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("图片超分已取消")
        if pause_event is not None and pause_event.is_set():
            raise PausedError("图片超分已暂停")

    def _emit(stage: str, **extra: Any) -> None:
        if on_progress is None:
            return
        payload = {
            "stage": stage,
            "phase": stage,
            "workflow_mode": "image",
            "total_frames": 1,
            "encode_total": 1,
            "infer_total": 1,
            **extra,
        }
        on_progress(payload)

    started = time.monotonic()
    _check_control()
    in_size, rgb_bytes, alpha_bytes, orig_mode = media.image_to_rgb_and_alpha(src)
    out_size = (in_size[0] * scale, in_size[1] * scale)
    reserve_bytes = int(eff_cfg.reserve_gib * 1024**3)
    temp_runtime = eff_cfg.temp_runtime_path
    temp_runtime.mkdir(parents=True, exist_ok=True)
    ensure_disk_space(
        temp_runtime,
        len(rgb_bytes) * scale * scale + 1024 * 1024,
        reserve_bytes,
        safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
        label="临时目录",
    )

    _emit("upscaling_encoding", infer_done=0, encode_done=0)
    with phase(f"图片超分 {src.name} ×{scale}"), tempfile.TemporaryDirectory(
        prefix="framescale-img-", dir=str(temp_runtime)
    ) as tmp:
        work = Path(tmp)
        in_nut = work / "img_in.nut"
        out_nut = work / "img_out.nut"
        staged = work / final_dest.name
        with media.rgb_nut_writer(in_nut, in_size, cfg=eff_cfg) as writer:
            writer.write(rgb_bytes)
        _check_control()
        backend.upscale_nut(
            in_nut,
            out_nut,
            scale,
            pix_fmt="rgb24",
            input_size=in_size,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )
        _check_control()
        _emit("validating", infer_done=1, encode_done=1)
        out_rgb = media.read_nut_rgb24_frame(out_nut, out_size, cfg=eff_cfg)
        media.save_upscaled_image(
            out_rgb,
            out_size,
            staged,
            alpha_bytes=alpha_bytes,
            in_size=in_size,
            output_format=fmt,
        )
        evidence = media.validate_upscaled_image(staged, out_size)
        evidence["orig_mode"] = orig_mode
        evidence["has_alpha"] = alpha_bytes is not None
        _emit("publishing", infer_done=1, encode_done=1)
        published = publish_output(staged, out_dir, final_dest.name, reserve_bytes=reserve_bytes)

    elapsed = round(time.monotonic() - started, 3)
    return ImageExecutionResult(
        video_id=video_id,
        output_path=published,
        input_size=in_size,
        output_size=out_size,
        scale=scale,
        output_format=fmt,
        elapsed_s=elapsed,
        execution_backend_spec=backend.runtime_spec(scale),
        media_evidence=evidence,
    )


def resolve_transport(requested: str, backend: UpscaleBackend) -> str:
    """根据配置与后端能力解析实际传输模式（pipe 或 chunked）。"""
    if requested == "auto":
        return "pipe" if getattr(backend, "supports_pipe", False) else "chunked"
    if requested == "pipe":
        if os.name != "nt" and isinstance(backend, Video2XBackend):
            LOG.warning("当前平台非 Windows，Named Pipe 不可用，自动回退为 chunked")
            return "chunked"
        return "pipe"
    return "chunked"


def _validate_confirmed_plan(
    plan: dict[str, Any],
    source_path: Path,
    cfg: config.AppConfig,
    *,
    scale_override: int | None = None,
) -> tuple[media.Media, list[list[Any]], int, str]:
    if not isinstance(plan, dict) or plan.get("confirmed") is not True:
        raise MediaError("任务尚未确认锁定，禁止启动第二阶段超分与编码")
    analysis_spec = plan.get("analysis_spec")
    if not isinstance(analysis_spec, dict):
        raise MediaError("任务包缺少 analysis_spec")
    if identity(analysis_spec) != plan.get("analysis_id"):
        raise MediaError("任务包 analysis_id 与 analysis_spec 摘要不匹配")

    reuse_spec = analysis_spec.get("reuse") or {}
    strategy = reuse_spec.get("strategy")
    frames = analysis_spec.get("frames")
    mapping = plan.get("mapping")
    if not isinstance(frames, int) or frames <= 0:
        raise MediaError("任务包帧数无效")
    if not isinstance(mapping, list) or not validate_mapping(mapping, frames, strategy):
        raise MediaError("任务包逐帧映射拓扑无效或已损坏")
    if identity(mapping) != analysis_spec.get("mapping_sha256"):
        raise MediaError("任务包 mapping_sha256 校验失败")

    if not source_path.is_file():
        raise MediaError(f"源视频文件不存在：{source_path}")
    actual_hash = fast_file_hash(source_path)
    if actual_hash != analysis_spec.get("source_sha256"):
        raise MediaError("源视频文件内容已发生变化（快速指纹与分析阶段不符），请重新分析")

    output_spec = plan.get("output_spec") or {}
    scale = int(scale_override if scale_override is not None else output_spec.get("scale", 0))
    source = media.inspect_source(source_path, scale_override=scale if scale > 0 else None, cfg=cfg)
    if source.frames != frames:
        raise MediaError(f"源视频帧数 ({source.frames}) 与计划 ({frames}) 不符")
    if list(source.size) != analysis_spec.get("source_format", {}).get("size"):
        raise MediaError("源视频分辨率与分析记录不符")
    return source, mapping, source.scale, actual_hash


def upscale_single_frame(
    backend: UpscaleBackend,
    raw_frame: bytes,
    source: media.Media,
    scale: int,
    work: Path,
    transport: str,
    cfg: config.AppConfig,
    *,
    pause_event: threading.Event | None = None,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """补算单个跨 GOP 复用所需代表帧的 yuv420p 字节。"""
    return _upscale_single_frame(
        backend,
        raw_frame,
        source,
        scale,
        work,
        transport,
        cfg,
        pause_event=pause_event,
        cancel_event=cancel_event,
    )


def _upscale_single_frame(
    backend: UpscaleBackend,
    raw_frame: bytes,
    source: media.Media,
    scale: int,
    work: Path,
    transport: str,
    cfg: config.AppConfig,
    *,
    pause_event: threading.Event | None = None,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """补算单个跨 GOP 复用所需代表帧的 yuv420p 字节。"""
    out_bytes = media.frame_bytes(media.output_size(source.size, scale))
    if transport == "pipe":
        with backend.open_stream(
            source.size,
            source.fps,
            scale,
            pause_event=pause_event,
            cancel_event=cancel_event,
        ) as session:
            session.write_frame(raw_frame)
            session.finish_input()
            up_frame = session.read_frame()
            if up_frame is None or len(up_frame) != out_bytes:
                raise MediaError("单帧代表帧流式补算结果不完整")
            extra = session.read_frame()
            if extra is not None:
                raise MediaError("单帧代表帧流式补算返回了多余帧")
            return up_frame

    in_nut = work / "rep_recover_in.nut"
    out_nut = work / "rep_recover_out.nut"
    try:
        with media.raw_nut_writer(in_nut, source.size, source.fps, cfg=cfg) as writer:
            writer.write(raw_frame)
        backend.upscale_nut(
            in_nut,
            out_nut,
            scale,
            input_size=source.size,
            cancel_event=cancel_event,
            pause_event=pause_event,
        )
        with media.raw_reader(out_nut, count=1, cfg=cfg) as out_pipe:
            up_frame = media.read_frame(out_pipe, out_bytes)
            if out_pipe.read(1):
                raise MediaError("单帧代表帧分块补算返回了多余帧")
        return up_frame
    finally:
        safe_unlink(in_nut)
        safe_unlink(out_nut)


def _copy_exact_bytes(src_stream, target: bytearray, size: int) -> None:
    remaining = size
    while remaining > 0:
        chunk = src_stream.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise MediaError(f"fMP4 编码器输出截断，缺少 {remaining} B")
        target.extend(chunk)
        remaining -= len(chunk)


def execute_plan(
    plan: dict[str, Any],
    backend: UpscaleBackend,
    *,
    source_path_override: str | Path | None = None,
    mux_source_path: str | Path | None = None,
    output_dir_override: str | Path | None = None,
    cfg: config.AppConfig | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
    fresh: bool = False,
    checkpoint_dir: Path | None = None,
) -> ExecutionResult:
    """执行已确认任务包的第二阶段（流式/分块超分 ∥ 闭 GOP fMP4 检查点编码）。"""
    cfg = cfg or config.AppConfig()
    started = time.monotonic()

    raw_source = source_path_override if source_path_override is not None else plan.get("source_path")
    if not raw_source:
        raise MediaError("任务包缺少源视频路径，请提供 --input 参数")
    source_path = normalize_local_path(raw_source)

    exec_spec = plan.get("execution_spec") or {}
    output_spec = plan.get("output_spec") or {}
    source, mapping, scale, _ = _validate_confirmed_plan(plan, source_path, cfg)

    codec = exec_spec.get("encoder_codec", cfg.encoder_codec)
    encoding = media.Encoding(
        codec=codec,
        crf=int(exec_spec.get("crf", cfg.crf)),
        cq=int(exec_spec.get("nvenc_cq", cfg.nvenc_cq)),
        preset=str(
            exec_spec.get("preset")
            or (cfg.nvenc_preset if codec == "h264_nvenc" else cfg.x264_preset)
        ),
        refs=int(exec_spec.get("refs", cfg.reference_frames)),
        b_frames=int(exec_spec.get("b_frames", cfg.max_b_frames)),
        gop_seconds=int(exec_spec.get("gop_seconds", cfg.gop_seconds)),
        threads=exec_spec.get("encoder_threads", cfg.encoder_threads),
    )
    encoding, _fallback_reason = media.resolve_encoding_with_fallback(encoding, cfg)

    output_dir = (
        normalize_local_path(output_dir_override)
        if output_dir_override is not None
        else normalize_local_path(output_spec.get("output_dir") or cfg.output_path)
    )
    output_format = str(output_spec.get("output_format") or cfg.output_format).strip().lower().lstrip(".")
    preferred_name = str(
        output_spec.get("filename")
        or media.output_paths(source_path, output_dir, scale, output_format=output_format)[0].name
    )

    video_id = str(plan.get("video_id", ""))
    analysis_id = str(plan.get("analysis_id", ""))
    active_transport = resolve_transport(cfg.transport_mode, backend)
    chunk_frames = max(1, int(cfg.chunk_frames))

    total_frames = len(mapping)
    infer_indices = [idx for idx, (_, action) in enumerate(mapping) if action == "infer"]
    infer_total = len(infer_indices)
    reuse_frames = total_frames - infer_total
    reuse_rate = reuse_frames / total_frames if total_frames else 0.0

    in_frame_bytes = media.frame_bytes(source.size)
    out_size = media.output_size(source.size, scale)
    out_frame_bytes = media.frame_bytes(out_size)
    queue_capacity = compute_stream_queue_frames(
        in_frame_bytes,
        out_frame_bytes,
        max_mib=cfg.stream_queue_max_mib,
        fallback_frames=cfg.stream_queue_frames,
        two_queues=False,
    )
    LOG.info(
        "流水线输出队列容量：%s 帧（模式=%s，单槽=%s B，估算峰值=%.1f MiB，预算上限=%s MiB）",
        queue_capacity,
        "adaptive" if cfg.stream_queue_max_mib > 0 else "static",
        out_frame_bytes,
        queue_capacity * out_frame_bytes / (1024 * 1024),
        cfg.stream_queue_max_mib,
    )

    run_key = checkpoint.compute_run_key(
        analysis_id=analysis_id,
        scale=scale,
        encoding=encoding,
        backend_spec=backend.checkpoint_spec(scale),
    )

    temp_runtime = cfg.temp_runtime_path
    temp_tasks = cfg.temp_tasks_path
    temp_runtime.mkdir(parents=True, exist_ok=True)
    temp_tasks.mkdir(parents=True, exist_ok=True)
    reserve_bytes = int(cfg.reserve_gib * (1024**3))
    safety_floor = max(reserve_bytes, DEFAULT_DISK_SAFETY_FLOOR_BYTES)
    ensure_disk_space(
        temp_runtime,
        (in_frame_bytes + out_frame_bytes) * min(chunk_frames, max(1, infer_total)),
        reserve_bytes,
        safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
        label="临时目录",
    )

    mux_src = normalize_local_path(mux_source_path) if mux_source_path is not None else source_path
    use_external_mux_source = mux_src != source_path
    if output_spec.get("filename") is None and use_external_mux_source:
        preferred_name = media.output_paths(mux_src, output_dir, scale, output_format=output_format)[0].name

    with tempfile.TemporaryDirectory(prefix="framescale-exec-", dir=str(temp_runtime)) as tmp:
        work = Path(tmp)
        encoded_video = work / "encoded_video.mp4"
        assembled_video = work / f"assembled{Path(preferred_name).suffix.lower()}"

        if cfg.checkpoint_enabled:
            if checkpoint_dir is not None:
                ckpt_dir = Path(checkpoint_dir)
            elif video_id:
                ckpt_dir = temp_tasks / video_id / "exec_checkpoint" / run_key
            else:
                ckpt_dir = temp_runtime / "exec_checkpoint" / run_key
            lock_ctx = writer_lock(temp_runtime, f"ckpt-{video_id}-{run_key}")
        else:
            ckpt_dir = work / "ephemeral_checkpoint"
            lock_ctx = nullcontext()

        with lock_ctx:
            ckpt = checkpoint.LocalCheckpoint(
                ckpt_dir,
                run_key=run_key,
                video_id=video_id,
                analysis_id=analysis_id,
                fps=source.fps,
                safety_floor=safety_floor,
            )
            if fresh or not cfg.checkpoint_enabled:
                ckpt.clear()
            recovered = ckpt.load_and_recover(total_frames)
            start_frame = int(recovered["next_frame_idx"])
            start_seq = int(recovered["next_seq_num"])
            start_dts = int(recovered["next_dts"])
            init_gops = int(recovered["fragment_count"])
            init_ckpt_bytes = int(recovered["checkpoint_bytes"])

            infer_completed_before = sum(1 for idx in range(start_frame) if mapping[idx][1] == "infer")
            infer_remaining = [idx for idx in range(start_frame, total_frames) if mapping[idx][1] == "infer"]

            progress_lock = threading.Lock()
            infer_rate = RateEstimator(window_s=5.0, min_elapsed_s=0.35)
            encode_rate = RateEstimator(window_s=5.0, min_elapsed_s=0.35)
            infer_rate.update(infer_completed_before)
            encode_rate.update(start_frame)
            state: dict[str, Any] = {
                "stage": "running",
                "phase": "running",
                "workflow_mode": "two_stage",
                "total_frames": total_frames,
                "infer_done": infer_completed_before,
                "infer_total": infer_total,
                "encode_done": start_frame,
                "encode_total": total_frames,
                "infer_fps": None,
                "encode_fps": None,
                "eta_s": None,
                "committed_frames": start_frame,
                "committed_gops": init_gops,
                "resume_from_frame": start_frame,
                "resumable": cfg.checkpoint_enabled and start_frame > 0,
                "active_transport": active_transport,
                "checkpoint_bytes": init_ckpt_bytes,
                "reuse_rate": round(reuse_rate, 6),
                "speed": None,
            }

            def emit(**updates: Any) -> None:
                if on_progress is None:
                    return
                with progress_lock:
                    now = time.monotonic()
                    state.update(updates)
                    if "infer_done" in updates:
                        inf_fps = infer_rate.update(int(state["infer_done"]), now=now)
                        state["infer_fps"] = inf_fps
                        state["eta_s"] = infer_rate.eta(
                            int(state["infer_total"]) - int(state["infer_done"]),
                            inf_fps,
                        )
                    if "encode_done" in updates:
                        enc_fps = encode_rate.update(int(state["encode_done"]), now=now)
                        state["encode_fps"] = enc_fps
                    snapshot = dict(state)
                on_progress(snapshot)

            if start_frame > 0 and start_frame < total_frames:
                LOG.info(
                    "从检查点恢复执行：已完成 %s/%s 帧（%s 个 GOP，传输=%s）",
                    start_frame,
                    total_frames,
                    init_gops,
                    active_transport,
                )

            # 若续跑起点落在一个复用帧上，先加载或单帧补算其引用的代表帧
            recovered_rep_idx: int | None = None
            recovered_rep_frame: bytes | None = None
            if 0 < start_frame < total_frames and mapping[start_frame][1] == "reuse":
                needed_rep = int(mapping[start_frame][0])
                cached_rep = ckpt.load_last_rep(needed_rep, out_frame_bytes)
                if cached_rep is None:
                    LOG.info("检查点代表帧缓存缺失或校验失败，单帧补算第 %s 帧", needed_rep)
                    raw_rep = media.extract_frame_raw(source_path, source, needed_rep, cfg=cfg)
                    cached_rep = _upscale_single_frame(
                        backend,
                        raw_rep,
                        source,
                        scale,
                        work,
                        active_transport,
                        cfg,
                        pause_event=pause_event,
                        cancel_event=cancel_event,
                    )
                recovered_rep_idx = needed_rep
                recovered_rep_frame = cached_rep

            if start_frame < total_frames:
                upscaled_queue: queue.Queue[tuple[int, bytes] | None] = queue.Queue(maxsize=queue_capacity)
                abort_event = threading.Event()
                errors: list[BaseException] = []
                error_lock = threading.Lock()
                rep_lock = threading.Lock()
                rep_history: dict[int, bytes] = {}
                if recovered_rep_idx is not None and recovered_rep_frame is not None:
                    rep_history[recovered_rep_idx] = recovered_rep_frame

                def record_error(exc: BaseException) -> None:
                    with error_lock:
                        errors.append(exc)
                    if isinstance(exc, CancelledError) or not isinstance(exc, PausedError):
                        abort_event.set()

                def is_cancelled() -> bool:
                    return abort_event.is_set() or (cancel_event is not None and cancel_event.is_set())

                def is_paused() -> bool:
                    return pause_event is not None and pause_event.is_set()

                def is_stopped() -> bool:
                    return is_cancelled() or is_paused()

                def put_item(item: tuple[int, bytes] | None) -> None:
                    while not is_stopped():
                        try:
                            upscaled_queue.put(item, timeout=0.1)
                            return
                        except queue.Full:
                            continue
                    if is_cancelled():
                        raise CancelledError("第二阶段流水线已取消")
                    raise PausedError("第二阶段流水线已暂停")

                def get_item() -> tuple[int, bytes] | None:
                    while not is_stopped():
                        try:
                            return upscaled_queue.get(timeout=0.1)
                        except queue.Empty:
                            continue
                    if is_cancelled():
                        raise CancelledError("第二阶段流水线已取消")
                    raise PausedError("第二阶段流水线已暂停")

                def producer() -> None:
                    try:
                        if not infer_remaining:
                            put_item(None)
                            return

                        if active_transport == "pipe":
                            session = backend.open_stream(
                                source.size,
                                source.fps,
                                scale,
                                pause_event=pause_event,
                                cancel_event=cancel_event,
                            )
                            feed_errors: list[BaseException] = []

                            def _feed() -> None:
                                try:
                                    infer_pos = 0
                                    next_infer = infer_remaining[0]
                                    decode_count = infer_remaining[-1] - start_frame + 1
                                    with media.raw_reader_from(
                                        source_path,
                                        source,
                                        start_frame,
                                        count=decode_count,
                                        cfg=cfg,
                                    ) as src_pipe:
                                        for src_idx in range(start_frame, start_frame + decode_count):
                                            if is_stopped():
                                                return
                                            raw = media.read_frame(src_pipe, in_frame_bytes)
                                            if next_infer is not None and src_idx == next_infer:
                                                session.write_frame(raw)
                                                infer_pos += 1
                                                next_infer = (
                                                    infer_remaining[infer_pos]
                                                    if infer_pos < len(infer_remaining)
                                                    else None
                                                )
                                        if not is_stopped() and src_pipe.read(1):
                                            raise MediaError("源视频解码产生了超出计划的帧")
                                except BaseException as exc:
                                    if not is_stopped():
                                        feed_errors.append(exc)
                                        session.abort("feed_error")
                                finally:
                                    try:
                                        session.finish_input()
                                    except Exception:
                                        pass

                            feeder = threading.Thread(target=_feed, daemon=True, name="stage2-pipe-feeder")
                            try:
                                feeder.start()
                                for expected_rep in infer_remaining:
                                    if is_stopped():
                                        session.abort("stopped")
                                        break
                                    up_bytes = session.read_frame()
                                    if up_bytes is None:
                                        if is_cancelled():
                                            raise CancelledError("流式超分已取消")
                                        if is_paused():
                                            raise PausedError("流式超分已暂停")
                                        raise MediaError(f"流式超分提前结束：缺少代表帧 {expected_rep}")
                                    put_item((expected_rep, up_bytes))
                                    with progress_lock:
                                        done_now = int(state["infer_done"]) + 1
                                    emit(infer_done=done_now)
                                if not is_stopped():
                                    extra = session.read_frame()
                                    if extra is not None:
                                        raise MediaError("流式超分返回了额外帧")
                            finally:
                                if is_stopped():
                                    session.abort("stopped")
                                feeder.join(timeout=5.0)
                                session.close()
                            if feed_errors:
                                raise feed_errors[0]
                            if is_cancelled():
                                raise CancelledError("流式超分已取消")
                            if is_paused():
                                raise PausedError("流式超分已暂停")
                            put_item(None)
                            return

                        # chunked 回退模式
                        infer_pos = 0
                        next_infer: int | None = infer_remaining[0]
                        chunk_id = 0

                        def _flush_chunk(chunk_in_path: Path, chunk_refs: list[int]) -> None:
                            nonlocal chunk_id
                            chunk_out_path = work / f"chunk_out_{chunk_id:05d}.nut"
                            chunk_id += 1
                            try:
                                backend.upscale_nut(
                                    chunk_in_path,
                                    chunk_out_path,
                                    scale,
                                    input_size=source.size,
                                    cancel_event=cancel_event if cancel_event is not None else abort_event,
                                    pause_event=pause_event,
                                )
                            finally:
                                safe_unlink(chunk_in_path)

                            try:
                                with media.raw_reader(chunk_out_path, count=len(chunk_refs), cfg=cfg) as out_pipe:
                                    for expected_rep in chunk_refs:
                                        if is_stopped():
                                            if is_cancelled():
                                                raise CancelledError("分块超分输出读取已取消")
                                            raise PausedError("分块超分输出读取已暂停")
                                        up_bytes = media.read_frame(out_pipe, out_frame_bytes)
                                        put_item((expected_rep, up_bytes))
                                        with progress_lock:
                                            done_now = int(state["infer_done"]) + 1
                                        emit(infer_done=done_now)
                                    if out_pipe.read(1):
                                        raise MediaError("超分输出 NUT 包含额外帧")
                            finally:
                                safe_unlink(chunk_out_path)

                        decode_count = infer_remaining[-1] - start_frame + 1
                        with media.raw_reader_from(
                            source_path,
                            source,
                            start_frame,
                            count=decode_count,
                            cfg=cfg,
                        ) as src_pipe:
                            chunk_refs: list[int] = []
                            chunk_in_path: Path | None = None
                            nut_ctx = None
                            nut_writer = None
                            try:
                                for src_idx in range(start_frame, start_frame + decode_count):
                                    if is_stopped():
                                        if is_cancelled():
                                            raise CancelledError("解码代表帧已取消")
                                        raise PausedError("解码代表帧已暂停")
                                    raw = media.read_frame(src_pipe, in_frame_bytes)
                                    if next_infer is not None and src_idx == next_infer:
                                        if nut_writer is None:
                                            chunk_in_path = work / f"chunk_in_{chunk_id:05d}.nut"
                                            nut_ctx = media.raw_nut_writer(
                                                chunk_in_path, source.size, source.fps, cfg=cfg
                                            )
                                            nut_writer = nut_ctx.__enter__()
                                        nut_writer.write(raw)
                                        chunk_refs.append(src_idx)
                                        infer_pos += 1
                                        next_infer = (
                                            infer_remaining[infer_pos] if infer_pos < len(infer_remaining) else None
                                        )
                                        if len(chunk_refs) >= chunk_frames or next_infer is None:
                                            nut_ctx.__exit__(None, None, None)
                                            nut_ctx = None
                                            nut_writer = None
                                            assert chunk_in_path is not None
                                            _flush_chunk(chunk_in_path, chunk_refs)
                                            chunk_refs = []
                                            chunk_in_path = None
                                if not is_stopped() and src_pipe.read(1):
                                    raise MediaError("源视频解码产生了超出计划的帧")
                            finally:
                                if nut_ctx is not None:
                                    nut_ctx.__exit__(None, None, None)
                                if chunk_in_path is not None:
                                    safe_unlink(chunk_in_path)
                        put_item(None)
                    except BaseException as exc:
                        record_error(exc)

                def consumer_and_collect() -> None:
                    progress_path = work / "encoder.progress"
                    enc_args = media.fmp4_encoder_args(
                        source,
                        scale,
                        encoding,
                        cfg=cfg,
                        progress_path=progress_path,
                    )
                    kwargs: dict[str, Any] = {"creationflags": SUBPROCESS_FLAGS} if os.name == "nt" else {}
                    with tempfile.TemporaryFile() as enc_err:
                        proc = subprocess.Popen(
                            enc_args,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=enc_err,
                            **kwargs,
                        )
                        collect_errors: list[BaseException] = []
                        stop_progress = threading.Event()

                        def _watch_progress() -> None:
                            last_frame = start_frame
                            while not stop_progress.is_set():
                                try:
                                    if progress_path.is_file():
                                        text = progress_path.read_text(encoding="ascii", errors="replace")
                                        frame_val = None
                                        speed_val = None
                                        for line in reversed(text.splitlines()):
                                            if frame_val is None and line.startswith("frame="):
                                                raw_f = line.partition("=")[2].strip()
                                                if raw_f.isdecimal():
                                                    frame_val = min(total_frames, start_frame + int(raw_f))
                                            elif speed_val is None and line.startswith("speed="):
                                                speed_val = line.partition("=")[2].strip()
                                            if frame_val is not None and speed_val is not None:
                                                break
                                        if frame_val is not None and frame_val > last_frame:
                                            last_frame = frame_val
                                            emit(encode_done=frame_val, speed=speed_val)
                                except OSError:
                                    pass
                                stop_progress.wait(0.25)

                        def _collect() -> None:
                            assert proc.stdout is not None
                            try:
                                first = fmp4.read_box(proc.stdout)
                                second = fmp4.read_box(proc.stdout)
                                if first is None or second is None:
                                    return
                                if (first[0], second[0]) != (b"ftyp", b"moov"):
                                    raise MediaError("编码器未输出完整 fMP4 初始化盒 (ftyp+moov)")
                                init_bytes = first[1] + second[1]
                                parsed_init = ckpt.ensure_init(init_bytes)
                                offset = start_dts
                                seq = start_seq
                                expected_dts = start_dts
                                encoded_so_far = start_frame

                                while True:
                                    if is_cancelled():
                                        raise CancelledError("fMP4 碎片收集已取消")
                                    frag = fmp4.read_box(proc.stdout)
                                    if frag is None:
                                        break
                                    mdat = fmp4.read_header(proc.stdout)
                                    if mdat is None or (frag[0], mdat[0]) != (b"moof", b"mdat"):
                                        raise MediaError("编码器未输出完整的 moof/mdat 碎片")
                                    _, mdat_header, mdat_size = mdat
                                    payload_len = mdat_size - len(mdat_header)
                                    mdat_body = bytearray()
                                    _copy_exact_bytes(proc.stdout, mdat_body, payload_len)
                                    mdat_body_bytes = bytes(mdat_body)

                                    moof_rebased, samples = fmp4.rewrite(
                                        frag[1],
                                        mdat_header,
                                        mdat_size,
                                        lambda size: mdat_body_bytes[:size],
                                        parsed_init,
                                        seq,
                                        offset,
                                        expected_dts,
                                        ckpt.step,
                                    )
                                    frag_bytes = moof_rebased + mdat_header + mdat_body_bytes
                                    frag_end_frame = encoded_so_far + samples - 1
                                    rep_for_end = int(mapping[frag_end_frame][0])
                                    with rep_lock:
                                        rep_payload = rep_history.get(rep_for_end)
                                        for old_k in [k for k in rep_history if k < rep_for_end]:
                                            del rep_history[old_k]

                                    commit_info = ckpt.commit_fragment(
                                        init_bytes,
                                        frag_bytes,
                                        seq=seq,
                                        dts=expected_dts,
                                        frames=samples,
                                        last_rep_idx=rep_for_end,
                                        last_rep_bytes=rep_payload,
                                    )
                                    seq += 1
                                    expected_dts += samples * ckpt.step
                                    encoded_so_far += samples
                                    emit(
                                        encode_done=encoded_so_far,
                                        committed_frames=commit_info["committed_frames"],
                                        committed_gops=commit_info["fragment_count"],
                                        resume_from_frame=commit_info["committed_frames"],
                                        resumable=cfg.checkpoint_enabled,
                                        checkpoint_bytes=commit_info["checkpoint_bytes"],
                                    )
                            except BaseException as exc:
                                collect_errors.append(exc)
                                try:
                                    proc.kill()
                                except OSError:
                                    pass

                        collector = threading.Thread(target=_collect, daemon=True, name="stage2-fmp4-collect")
                        prog_watcher = threading.Thread(target=_watch_progress, daemon=True, name="stage2-enc-prog")
                        collector.start()
                        prog_watcher.start()

                        frames_written = 0
                        active_rep: int | None = recovered_rep_idx
                        active_frame: bytes | None = recovered_rep_frame
                        try:
                            assert proc.stdin is not None
                            for idx in range(start_frame, total_frames):
                                if is_cancelled():
                                    raise CancelledError("编码写入已取消")
                                if is_paused():
                                    break
                                rep, action = mapping[idx]
                                if action == "infer":
                                    item = get_item()
                                    if item is None:
                                        raise MediaError(f"超分队列提前结束：缺少第 {idx} 帧")
                                    got_rep, up_frame = item
                                    if got_rep != idx or rep != idx:
                                        raise MediaError(
                                            f"代表帧索引错位：got={got_rep}, mapping=[{rep}, {action}] at {idx}"
                                        )
                                    active_rep = idx
                                    active_frame = up_frame
                                    with rep_lock:
                                        rep_history[idx] = up_frame
                                else:
                                    if active_frame is None or active_rep != rep:
                                        raise MediaError(
                                            f"复用帧 {idx} 引用了无效代表帧 {rep} (当前 {active_rep})"
                                        )
                                proc.stdin.write(active_frame)
                                frames_written += 1

                            proc.stdin.close()
                            if frames_written == 0 and is_paused():
                                proc.kill()
                            collector.join(timeout=30.0)
                            status = proc.wait()
                            if collect_errors:
                                raise collect_errors[0]
                            if not is_paused() and not is_cancelled():
                                enc_err.seek(0)
                                detail = enc_err.read().decode("utf-8", "replace")
                                if status or detail:
                                    raise MediaError(f"FFmpeg fMP4 编码器错误 ({status})：{detail[-4000:]}")
                                if ckpt.committed_frames != total_frames:
                                    raise MediaError(
                                        f"编码提交帧数不完整：{ckpt.committed_frames}/{total_frames}"
                                    )
                            if is_cancelled():
                                raise CancelledError("第二阶段编码已取消")
                            if is_paused():
                                raise PausedError("第二阶段已暂停并保存检查点")
                        except BaseException as exc:
                            if not isinstance(exc, PausedError):
                                proc.kill()
                            try:
                                if proc.stdin is not None:
                                    proc.stdin.close()
                            except Exception:
                                pass
                            proc.wait()
                            collector.join(timeout=5.0)
                            if isinstance(exc, BrokenPipeError):
                                enc_err.seek(0)
                                raise MediaError(enc_err.read().decode("utf-8", "replace")[-4000:]) from exc
                            raise
                        finally:
                            stop_progress.set()
                            prog_watcher.join(timeout=2.0)

                def consumer() -> None:
                    try:
                        consumer_and_collect()
                    except BaseException as exc:
                        record_error(exc)

                emit(stage="upscaling_encoding", phase="upscaling_encoding")
                with phase(
                    f"第二阶段并行（{active_transport} 超分 {len(infer_remaining)}/{infer_total} 帧 ∥ fMP4 编码 {total_frames - start_frame} 帧）"
                ):
                    prod_thread = threading.Thread(target=producer, name="stage2-upscale-producer")
                    cons_thread = threading.Thread(target=consumer, name="stage2-encode-consumer")
                    prod_thread.start()
                    cons_thread.start()
                    while prod_thread.is_alive() or cons_thread.is_alive():
                        if cancel_event is not None and cancel_event.is_set():
                            abort_event.set()
                        prod_thread.join(timeout=0.1)
                        cons_thread.join(timeout=0.1)

                if errors:
                    # 优先向上抛出 CancelledError / 真实故障，其次才是 PausedError
                    for err in errors:
                        if not isinstance(err, PausedError):
                            raise err
                    raise errors[0]
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError("第二阶段执行已取消")
                if pause_event is not None and pause_event.is_set():
                    raise PausedError("第二阶段已暂停")

            emit(stage="muxing", phase="muxing")
            ckpt.assemble_mp4(encoded_video)
            try:
                est_mux_bytes = encoded_video.stat().st_size + mux_src.stat().st_size
                ensure_disk_space(
                    assembled_video.parent,
                    est_mux_bytes,
                    reserve_bytes,
                    safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
                    label="封装临时目录",
                )
            except DiskSpaceError as exc:
                exc.progress_saved = ckpt.committed_frames > 0
                raise
            mux_media = media.describe_for_mux(mux_src, cfg=cfg) if use_external_mux_source else source
            media.mux_video(
                mux_src,
                ["-i", encoded_video],
                assembled_video,
                mux_media,
                video_fps=source.fps,
                cfg=cfg,
            )
            safe_unlink(encoded_video)

            emit(stage="validating", phase="validating")
            out_info, evidence, _ = media.validate_video(assembled_video, source, scale, total_frames, cfg=cfg)
            media.verify_mux(mux_src, assembled_video, mux_media, out_info, cfg=cfg)

            emit(stage="publishing", phase="publishing")
            try:
                published = publish_output(
                    assembled_video,
                    output_dir,
                    preferred_name,
                    reserve_bytes=reserve_bytes,
                )
            except DiskSpaceError as exc:
                exc.progress_saved = ckpt.committed_frames > 0
                raise
            ckpt.clear()

    elapsed = round(time.monotonic() - started, 3)
    emit(
        stage="completed",
        phase="completed",
        encode_done=total_frames,
        infer_done=infer_total,
        committed_frames=total_frames,
        resumable=False,
        checkpoint_bytes=0,
    )
    return ExecutionResult(
        video_id=video_id,
        analysis_id=analysis_id,
        output_path=published,
        total_frames=total_frames,
        infer_frames=infer_total,
        reuse_frames=reuse_frames,
        reuse_rate=round(reuse_rate, 6),
        elapsed_s=elapsed,
        execution_backend_spec=backend.runtime_spec(scale)
        | {"encoding": encoding.parameters(source.fps), "active_transport": active_transport},
        media_evidence=evidence,
    )
