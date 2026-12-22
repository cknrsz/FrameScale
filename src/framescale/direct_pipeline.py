"""免人工确认的三异步直跑流水线（判重 ∥ 超分 ∥ 闭 GOP fMP4 编码与本地检查点）。

- 严格复用现有 reuse.py（reuse / off + strictness 0..100 + slow_ratio 0.1..1.0），使用 1 帧前瞻缓冲计算 min(prev, next)，
  保证与预分析结果逐帧完全一致；
- 独立于 pipeline.py（保持两阶段确认模式的 pipeline.py 第二阶段零判重红线）；
- 使用解耦双有界内存队列连接 判重 -> 超分 -> 编码，避免无谓临时磁盘帧 I/O：
  - infer_to_encode_q（超分后大图）：沿用 stream_queue_max_mib（上限 [2, 24] 帧）小容量策略；
  - detect_to_infer_q（原分辨率待超分帧）：按 direct_detect_queue_max_mib 与系统可用内存 25% 独立换算，不设 24 帧硬封顶；
- 复用 UpscaleBackend（Windows Named Pipe / chunked NUT）、闭 GOP fMP4 检查点（含 mapping.bin）、
  真暂停（终止超分进程释放显存）与原子发布（delete_source = False）。
"""
from __future__ import annotations

import os
import queue
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from framescale import checkpoint
from framescale import config
from framescale import fmp4
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale.backend import UpscaleBackend
from framescale.common import (
    DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    LOG,
    SUBPROCESS_FLAGS,
    CancelledError,
    DiskSpaceError,
    MediaError,
    PausedError,
    RateEstimator,
    compute_detect_queue_frames,
    compute_stream_queue_frames,
    ensure_disk_space,
    fast_file_hash,
    normalize_local_path,
    phase,
    safe_unlink,
)
from framescale.storage import publish_output, writer_lock


@dataclass(frozen=True)
class DirectExecutionResult:
    video_id: str
    output_path: Path
    total_frames: int
    infer_frames: int
    reuse_frames: int
    exact_frames: int
    approximate_frames: int
    reuse_rate: float
    strategy: str
    strictness: int | None
    slow_ratio: float
    elapsed_s: float
    execution_backend_spec: dict[str, Any]
    media_evidence: dict[str, Any]


class StageActivity:
    """记录单个异步阶段的工作/等待耗时，便于诊断流水线瓶颈。"""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.ended: float | None = None
        self.reason = ""
        self.since = self.started
        self.waits: dict[str, float] = {}
        self.lock = threading.Lock()

    @contextmanager
    def waiting(self, reason: str):
        with self.lock:
            self.reason = reason
            self.since = time.monotonic()
        try:
            yield
        finally:
            with self.lock:
                elapsed = time.monotonic() - self.since
                self.waits[reason] = self.waits.get(reason, 0.0) + elapsed
                self.reason = ""

    def reset(self) -> None:
        with self.lock:
            now = time.monotonic()
            self.started = now
            self.ended = None
            self.reason = ""
            self.since = now
            self.waits.clear()

    def active_elapsed(self) -> tuple[float, str]:
        with self.lock:
            now = self.ended if self.ended is not None else time.monotonic()
            elapsed = max(0.0, now - self.started)
            waits = dict(self.waits)
            if self.reason and self.ended is None:
                waits[self.reason] = waits.get(self.reason, 0.0) + max(0.0, now - self.since)
            state = "completed" if self.ended is not None else (self.reason or "running")
        wait_s = sum(waits.values())
        return max(0.0, elapsed - wait_s), state

    def finish(self) -> None:
        with self.lock:
            if self.ended is None:
                self.ended = time.monotonic()

    def stats(self, count: int) -> dict[str, Any]:
        with self.lock:
            now = self.ended if self.ended is not None else time.monotonic()
            elapsed = max(0.0, now - self.started)
            waits = dict(self.waits)
            if self.reason and self.ended is None:
                waits[self.reason] = waits.get(self.reason, 0.0) + max(0.0, now - self.since)
            state = "completed" if self.ended is not None else (self.reason or "running")
        wait_s = sum(waits.values())
        active_s = max(0.0, elapsed - wait_s)
        return {
            "count": count,
            "active_s": round(active_s, 3),
            "wait_s": round(wait_s, 3),
            "active_fps": round(count / max(active_s, 1e-3), 2),
            "wall_fps": round(count / max(elapsed, 1e-3), 2),
            "state": state,
        }


def _drain_queue(q: queue.Queue[Any]) -> int:
    """立即清空队列中未消费的对象引用，释放大帧缓冲内存。"""
    drained = 0
    while True:
        try:
            q.get_nowait()
            drained += 1
        except queue.Empty:
            break
    return drained


def compute_direct_eta(
    *,
    infer_total_provisional: bool,
    infer_total: int,
    infer_done: int,
    infer_fps: float | None,
    encode_done: int,
    total_frames: int,
    encode_fps: float | None,
    elapsed_run_s: float,
    start_frame: int,
    prev_eta_s: float | None = None,
) -> float | None:
    """计算 direct_3stage 剩余时间（秒）。

    - infer_total 已锁定（infer_total_provisional=False）后，直接基于
      (infer_total - infer_done) / infer_fps 平滑估算，排除静态段瞬时 encode_fps 飙升干扰；
    - infer_total 尚未锁定时，待启动稳定（>=2s 且编码前进 >4 帧）后暂按 encode_fps 估算。
    """
    if not infer_total_provisional:
        inf_rem = max(0, int(infer_total) - int(infer_done))
        if inf_rem == 0:
            return 0.0
        if infer_fps is not None and infer_fps > 0:
            return round(inf_rem / float(infer_fps), 1)
        return prev_eta_s
    if elapsed_run_s >= 2.0 and encode_done > start_frame + 4:
        enc_rem = max(0, int(total_frames) - int(encode_done))
        if encode_fps is not None and encode_fps > 0:
            return round(enc_rem / float(encode_fps), 1)
        return prev_eta_s
    return None


def iter_decisions_with_frames(
    frames: Iterable[bytes],
    size: tuple[int, int],
    reuse_cfg: reuse.ReuseConfig,
    *,
    start_frame: int = 0,
    ref: int | None = None,
    previous: bytes | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> Iterator[tuple[int, int, str, bool, bytes]]:
    """因果流式判重生成器（1 帧前瞻缓冲计算 min(prev, next)，与预分析完全一致）。

    Yields:
        (frame_index, rep_index, action["infer"|"reuse"], is_exact, frame_bytes)
    """
    strategy = reuse.normalize_strategy(reuse_cfg.strategy)
    thresholds = reuse_cfg.effective_thresholds()
    grid = reuse.compute_grid_spec(*size)

    previous_feat: reuse.FrameFeature | None = None
    if strategy == "reuse" and previous is not None:
        previous_feat = reuse.extract_frame_features(previous, grid)

    cur_rep = ref
    pending: tuple[int, bytes, float, bool] | None = None
    idx = start_frame

    for frame in frames:
        if cancel_check is not None and cancel_check():
            raise CancelledError("三异步判重已取消")

        if strategy == "off":
            yield idx, idx, "infer", False, frame
            idx += 1
            continue

        # strategy == "reuse"
        if previous is not None and previous_feat is not None and frame == previous:
            cur_feat = previous_feat
            pm = reuse.PairMetrics(block_mae=0.0, exact=True)
        else:
            cur_feat = reuse.extract_frame_features(frame, grid)
            if previous_feat is None:
                pm = reuse.PairMetrics(block_mae=0.0, exact=False)
            else:
                pm = reuse.pair_metrics_single(previous_feat, cur_feat)

        if idx == 0 or (start_frame == 0 and cur_rep is None):
            cur_rep = idx
            previous = frame
            previous_feat = cur_feat
            yield idx, idx, "infer", False, frame
            idx += 1
            continue

        if pending is None:
            pending = (idx, frame, float(pm.block_mae), bool(pm.exact))
        else:
            p_idx, p_raw, p_prev_b, p_prev_exact = pending
            if cur_rep is None or reuse.judge_frame_is_infer(
                p_prev_b, float(pm.block_mae), p_prev_exact, thresholds
            ):
                cur_rep = p_idx
                yield p_idx, p_idx, "infer", False, p_raw
            else:
                yield p_idx, cur_rep, "reuse", p_prev_exact, p_raw
            pending = (idx, frame, float(pm.block_mae), bool(pm.exact))

        previous = frame
        previous_feat = cur_feat
        idx += 1

    if strategy == "reuse" and pending is not None:
        if cancel_check is not None and cancel_check():
            raise CancelledError("三异步判重已取消")
        p_idx, p_raw, p_prev_b, p_prev_exact = pending
        if cur_rep is None or reuse.judge_frame_is_infer(
            p_prev_b, None, p_prev_exact, thresholds
        ):
            yield p_idx, p_idx, "infer", False, p_raw
        else:
            yield p_idx, cur_rep, "reuse", p_prev_exact, p_raw


def iter_decisions_from(
    frames: Iterable[bytes],
    size: tuple[int, int],
    reuse_cfg: reuse.ReuseConfig,
    *,
    start_frame: int = 0,
    ref: int | None = None,
    previous: bytes | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> Iterator[tuple[int, int, str, bool]]:
    """兼容封装：仅产出 (frame_index, rep_index, action, is_exact)。"""
    for idx, rep, action, is_exact, _raw in iter_decisions_with_frames(
        frames,
        size,
        reuse_cfg,
        start_frame=start_frame,
        ref=ref,
        previous=previous,
        cancel_check=cancel_check,
    ):
        yield idx, rep, action, is_exact


def _copy_exact_bytes(src_stream, target: bytearray, size: int) -> None:
    remaining = size
    while remaining > 0:
        chunk = src_stream.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise MediaError(f"fMP4 编码器输出截断，缺少 {remaining} B")
        target.extend(chunk)
        remaining -= len(chunk)


def execute_direct(
    source_path: str | Path,
    backend: UpscaleBackend,
    *,
    video_id: str = "",
    reuse_cfg: reuse.ReuseConfig | None = None,
    scale_override: int | None = None,
    encoding: media.Encoding | None = None,
    output_dir_override: str | Path | None = None,
    mux_source_path: str | Path | None = None,
    cfg: config.AppConfig | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
    fresh: bool = False,
    checkpoint_dir: Path | None = None,
    source: media.Media | None = None,
) -> DirectExecutionResult:
    """免人工确认执行三异步并行流水线（判重 ∥ 超分 ∥ 闭 GOP fMP4 编码）。"""
    cfg = cfg or config.AppConfig()
    started = time.monotonic()

    src_path = normalize_local_path(source_path)
    if not src_path.is_file():
        raise MediaError(f"源视频文件不存在：{src_path}")
    src_hash = fast_file_hash(src_path)

    effective_reuse = reuse_cfg or reuse.ReuseConfig(
        strategy=cfg.strategy,
        strictness=cfg.strictness,
        slow_ratio=cfg.slow_ratio,
    )
    reuse_spec = effective_reuse.spec_dict()

    if scale_override is None and cfg.scale_mode != "auto":
        scale_override = int(cfg.scale_mode)
    if source is None or not source.probed or source.scale_override != scale_override:
        source = media.inspect_source(src_path, scale_override=scale_override, cfg=cfg)
    scale = source.scale
    total_frames = source.frames
    if total_frames <= 0:
        raise MediaError("源视频帧数为 0")

    if encoding is None:
        codec = cfg.encoder_codec
        encoding = media.Encoding(
            codec=codec,
            crf=cfg.crf,
            cq=cfg.nvenc_cq,
            preset=cfg.nvenc_preset if codec == "h264_nvenc" else cfg.x264_preset,
            refs=cfg.reference_frames,
            b_frames=cfg.max_b_frames,
            gop_seconds=cfg.gop_seconds,
            threads=cfg.encoder_threads,
        )
    encoding, _fallback_reason = media.resolve_encoding_with_fallback(encoding, cfg)

    mux_src = normalize_local_path(mux_source_path) if mux_source_path is not None else src_path
    use_external_mux_source = mux_src != src_path
    output_dir = (
        normalize_local_path(output_dir_override)
        if output_dir_override is not None
        else cfg.output_path
    )
    preferred_name = media.output_paths(
        mux_src,
        output_dir,
        scale,
        output_format=cfg.output_format,
    )[0].name

    active_transport = pipeline.resolve_transport(cfg.transport_mode, backend)
    chunk_frames = max(1, int(cfg.chunk_frames))

    in_frame_bytes = media.frame_bytes(source.size)
    out_size = media.output_size(source.size, scale)
    out_frame_bytes = media.frame_bytes(out_size)
    infer_queue_capacity = compute_stream_queue_frames(
        in_frame_bytes,
        out_frame_bytes,
        max_mib=cfg.stream_queue_max_mib,
        fallback_frames=cfg.stream_queue_frames,
        two_queues=False,
    )
    detect_queue_capacity = compute_detect_queue_frames(
        in_frame_bytes,
        max_mib=cfg.direct_detect_queue_max_mib,
        fallback_frames=infer_queue_capacity,
        min_frames=max(2, infer_queue_capacity),
    )
    LOG.info(
        "direct_3stage 队列容量：detect_to_infer_q=%s 帧（模式=%s，单槽=%s B，估算峰值=%.1f MiB，预算上限=%s MiB），"
        "infer_to_encode_q=%s 帧（模式=%s，单槽=%s B，估算峰值=%.1f MiB，预算上限=%s MiB）",
        detect_queue_capacity,
        "adaptive" if cfg.direct_detect_queue_max_mib > 0 else "fallback",
        in_frame_bytes,
        detect_queue_capacity * in_frame_bytes / (1024 * 1024),
        cfg.direct_detect_queue_max_mib,
        infer_queue_capacity,
        "adaptive" if cfg.stream_queue_max_mib > 0 else "static",
        out_frame_bytes,
        infer_queue_capacity * out_frame_bytes / (1024 * 1024),
        cfg.stream_queue_max_mib,
    )

    run_key = checkpoint.compute_direct_run_key(
        source_sha256=src_hash,
        reuse_spec=reuse_spec,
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
        (in_frame_bytes + out_frame_bytes) * min(chunk_frames, max(1, total_frames)),
        reserve_bytes,
        safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
        label="临时目录",
    )

    activities = {
        "detect": StageActivity(),
        "infer": StageActivity(),
        "encode": StageActivity(),
    }

    with tempfile.TemporaryDirectory(prefix="framescale-direct-", dir=str(temp_runtime)) as tmp:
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
            lock_ctx = writer_lock(temp_runtime, f"direct-ckpt-{video_id}-{run_key}")
        else:
            ckpt_dir = work / "ephemeral_checkpoint"
            lock_ctx = nullcontext()

        with lock_ctx:
            ckpt = checkpoint.LocalCheckpoint(
                ckpt_dir,
                run_key=run_key,
                video_id=video_id,
                analysis_id=src_hash,
                fps=source.fps,
                workflow_mode="direct_3stage",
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

            committed_rows = ckpt.load_mapping_rows() if start_frame > 0 else []
            if len(committed_rows) != start_frame:
                raise MediaError(
                    f"检查点映射行数 ({len(committed_rows)}) 与恢复帧号 ({start_frame}) 不一致"
                )

            infer_before = sum(1 for _, is_inf in committed_rows if is_inf)
            reuse_before = start_frame - infer_before
            last_committed_rep: int | None = int(committed_rows[-1][0]) if committed_rows else None

            # 统计已提交映射中的 exact / approximate（approximate 为近似总数上限估计，未中断路径精确计数）
            exact_count = 0
            approx_count = 0
            if start_frame > 0 and effective_reuse.strategy != "off":
                # 仅在恢复时用轻量计数器作为基础（不影响判定结果）
                approx_count = reuse_before

            progress_lock = threading.Lock()
            detect_rate = RateEstimator(window_s=5.0, min_elapsed_s=0.35)
            infer_rate = RateEstimator(window_s=5.0, min_elapsed_s=0.35)
            encode_rate = RateEstimator(window_s=5.0, min_elapsed_s=0.35)
            run_started = time.monotonic()
            detect_rate.update(start_frame, now=0.0)
            infer_rate.update(infer_before, now=run_started)
            encode_rate.update(start_frame, now=run_started)
            state: dict[str, Any] = {
                "stage": "running",
                "phase": "running",
                "workflow_mode": "direct_3stage",
                "total_frames": total_frames,
                "detect_done": start_frame,
                "detect_total": total_frames,
                "detect_state": "completed" if start_frame >= total_frames else "running",
                "waiting_infer_queue": False,
                "detect_waiting": False,
                "infer_done": infer_before,
                "infer_total": infer_before,
                "infer_total_provisional": start_frame < total_frames,
                "encode_done": start_frame,
                "encode_total": total_frames,
                "detect_fps": None,
                "decode_fps": None,
                "infer_fps": None,
                "encode_fps": None,
                "eta_s": None,
                "committed_frames": start_frame,
                "committed_gops": init_gops,
                "resume_from_frame": start_frame,
                "resumable": cfg.checkpoint_enabled and start_frame > 0,
                "active_transport": active_transport,
                "checkpoint_bytes": init_ckpt_bytes,
                "reuse_rate": round(reuse_before / start_frame, 6) if start_frame > 0 else 0.0,
                "exact_frames": exact_count,
                "approximate_frames": approx_count,
                "speed": None,
            }

            def emit(**updates: Any) -> None:
                if on_progress is None:
                    return
                with progress_lock:
                    now = time.monotonic()
                    detect_active_s, detect_raw_state = activities["detect"].active_elapsed()
                    prev_detect_done = int(state["detect_done"])
                    prev_infer_done = int(state["infer_done"])
                    prev_encode_done = int(state["encode_done"])
                    prev_eta_s = state.get("eta_s")
                    state.update(updates)
                    if "detect_done" in updates and int(state["detect_done"]) > prev_detect_done:
                        d_fps = detect_rate.update(int(state["detect_done"]), now=detect_active_s)
                        state["detect_fps"] = d_fps
                        state["decode_fps"] = d_fps
                    if "infer_done" in updates and int(state["infer_done"]) > prev_infer_done:
                        state["infer_fps"] = infer_rate.update(int(state["infer_done"]), now=now)
                    if "encode_done" in updates and int(state["encode_done"]) > prev_encode_done:
                        enc_fps = encode_rate.update(int(state["encode_done"]), now=now)
                        state["encode_fps"] = enc_fps
                    detect_done_now = int(state["detect_done"])
                    if detect_done_now >= total_frames:
                        state["detect_state"] = "completed"
                        state["waiting_infer_queue"] = False
                        state["detect_waiting"] = False
                    else:
                        waiting_flag = (
                            detect_raw_state == "waiting_infer_queue"
                            or bool(updates.get("waiting_infer_queue"))
                        )
                        state["waiting_infer_queue"] = waiting_flag
                        state["detect_waiting"] = waiting_flag
                        state["detect_state"] = (
                            "waiting_infer_queue" if waiting_flag else detect_raw_state
                        )
                    state["eta_s"] = compute_direct_eta(
                        infer_total_provisional=bool(state.get("infer_total_provisional")),
                        infer_total=int(state["infer_total"]),
                        infer_done=int(state["infer_done"]),
                        infer_fps=state.get("infer_fps"),
                        encode_done=int(state["encode_done"]),
                        total_frames=total_frames,
                        encode_fps=state.get("encode_fps"),
                        elapsed_run_s=now - run_started,
                        start_frame=start_frame,
                        prev_eta_s=prev_eta_s,
                    )
                    snapshot = dict(state)
                on_progress(snapshot)

            if 0 < start_frame < total_frames:
                LOG.info(
                    "direct_3stage 从检查点恢复：已完成 %s/%s 帧（%s 个 GOP，传输=%s，策略=%s）",
                    start_frame,
                    total_frames,
                    init_gops,
                    active_transport,
                    effective_reuse.strategy,
                )

            # 恢复断点状态帧：仅需 previous（前一帧）；缺失 last_rep 缓存时前瞻至多 2 帧判断 start_frame
            resume_previous: bytes | None = None
            recovered_rep_idx: int | None = None
            recovered_rep_frame: bytes | None = None

            if 0 < start_frame < total_frames:
                if effective_reuse.strategy == "reuse":
                    resume_previous = media.extract_frame_raw(src_path, source, start_frame - 1, cfg=cfg)

                if last_committed_rep is not None:
                    cached_rep = ckpt.load_last_rep(last_committed_rep, out_frame_bytes)
                    if cached_rep is not None:
                        recovered_rep_idx = last_committed_rep
                        recovered_rep_frame = cached_rep
                    else:
                        # 仅当第 start_frame 帧确实判定为 reuse 时才单帧补算，避免浪费 GPU
                        # 若存在下一帧，需同时读取 [start_frame, start_frame + 1] 以计算 min(prev, next)
                        probe_count = min(2, total_frames - start_frame)
                        with media.raw_reader_from(
                            src_path,
                            source,
                            start_frame,
                            count=probe_count,
                            cfg=cfg,
                        ) as probe_pipe:
                            probe_frames = [
                                media.read_frame(probe_pipe, in_frame_bytes)
                                for _ in range(probe_count)
                            ]
                        probe_dec = next(
                            iter_decisions_from(
                                probe_frames,
                                source.size,
                                effective_reuse,
                                start_frame=start_frame,
                                ref=last_committed_rep,
                                previous=resume_previous,
                            )
                        )
                        if probe_dec[2] == "reuse":
                            LOG.info(
                                "direct_3stage 检查点参考帧缓存缺失，单帧补算第 %s 帧",
                                last_committed_rep,
                            )
                            raw_rep = (
                                resume_previous
                                if (resume_previous is not None and last_committed_rep == start_frame - 1)
                                else media.extract_frame_raw(src_path, source, last_committed_rep, cfg=cfg)
                            )
                            recovered_rep_frame = pipeline.upscale_single_frame(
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
                            recovered_rep_idx = last_committed_rep

            final_mapping: list[tuple[int, int]] = list(committed_rows)
            final_exact = exact_count
            final_approx = approx_count
            final_infer_total = infer_before

            if start_frame < total_frames:
                cond = threading.Condition()
                abort_event = threading.Event()
                errors: list[BaseException] = []
                error_lock = threading.Lock()
                rep_lock = threading.Lock()
                # 仅缓存闭合 GOP 边界帧（及暂停前最后一帧）的代表帧字节，避免高动态大分辨率 GOP 暂存全部 infer 帧
                rep_history: dict[int, tuple[int, bytes]] = {}
                gop_frames = int(encoding.parameters(source.fps)["gop"])

                detect_to_infer_q: queue.Queue[tuple[int, bytes] | None] = queue.Queue(maxsize=detect_queue_capacity)
                infer_to_encode_q: queue.Queue[tuple[int, bytes] | None] = queue.Queue(maxsize=infer_queue_capacity)

                pending_mapping: list[tuple[int, int]] = []
                detect_finished = False
                detected_total = start_frame
                discovered_infer_total = infer_before
                exact_running = exact_count
                approx_running = approx_count
                infer_done_running = infer_before

                def is_cancelled() -> bool:
                    return abort_event.is_set() or (cancel_event is not None and cancel_event.is_set())

                def is_paused() -> bool:
                    return pause_event is not None and pause_event.is_set()

                def is_stopped() -> bool:
                    return is_cancelled() or is_paused()

                def record_error(exc: BaseException) -> None:
                    with error_lock:
                        errors.append(exc)
                    if isinstance(exc, CancelledError) or not isinstance(exc, PausedError):
                        abort_event.set()
                    with cond:
                        cond.notify_all()

                def stop_exception(default_msg: str) -> BaseException:
                    if is_cancelled():
                        return CancelledError(default_msg)
                    return PausedError(default_msg)

                def put_bounded(
                    q: queue.Queue[Any],
                    item: Any,
                    stage_name: str,
                    wait_reason: str,
                    stop_msg: str,
                    on_wait_enter: Callable[[], None] | None = None,
                ) -> None:
                    if not is_stopped():
                        try:
                            q.put_nowait(item)
                            return
                        except queue.Full:
                            pass
                    with activities[stage_name].waiting(wait_reason):
                        wait_started = time.monotonic()
                        notified = False
                        while not is_stopped():
                            try:
                                q.put(item, timeout=0.05)
                                return
                            except queue.Full:
                                if (
                                    not notified
                                    and on_wait_enter is not None
                                    and (time.monotonic() - wait_started) >= 0.2
                                ):
                                    notified = True
                                    on_wait_enter()
                                continue
                    raise stop_exception(stop_msg)

                def get_bounded(
                    q: queue.Queue[Any],
                    stage_name: str,
                    wait_reason: str,
                    stop_msg: str,
                ) -> Any:
                    if not is_stopped():
                        try:
                            return q.get_nowait()
                        except queue.Empty:
                            pass
                    with activities[stage_name].waiting(wait_reason):
                        while not is_stopped():
                            try:
                                return q.get(timeout=0.05)
                            except queue.Empty:
                                continue
                    raise stop_exception(stop_msg)

                def detect_thread_fn() -> None:
                    nonlocal detect_finished, detected_total, discovered_infer_total
                    nonlocal exact_running, approx_running
                    try:
                        def _iter_frames() -> Iterator[bytes]:
                            with media.raw_reader_from(
                                src_path,
                                source,
                                start_frame,
                                count=total_frames - start_frame,
                                cfg=cfg,
                            ) as src_pipe:
                                for _ in range(start_frame, total_frames):
                                    if is_stopped():
                                        raise stop_exception("三异步判重已停止")
                                    yield media.read_frame(src_pipe, in_frame_bytes)
                                if not is_stopped() and src_pipe.read(1):
                                    raise MediaError("源视频解码产生了超出计划的帧")

                        for idx, rep, action, is_exact, frame_bytes in iter_decisions_with_frames(
                            _iter_frames(),
                            source.size,
                            effective_reuse,
                            start_frame=start_frame,
                            ref=last_committed_rep,
                            previous=resume_previous,
                            cancel_check=is_stopped,
                        ):
                            is_infer = action == "infer"
                            with cond:
                                pending_mapping.append((rep, 1 if is_infer else 0))
                                detected_total = idx + 1
                                if is_infer:
                                    discovered_infer_total += 1
                                elif is_exact:
                                    exact_running += 1
                                else:
                                    approx_running += 1
                                d_now = detected_total
                                inf_t = discovered_infer_total
                                ex_now = exact_running
                                ap_now = approx_running
                                cond.notify_all()

                            if is_infer:
                                put_bounded(
                                    detect_to_infer_q,
                                    (idx, frame_bytes),
                                    "detect",
                                    "waiting_infer_queue",
                                    "三异步判重供帧已停止",
                                    on_wait_enter=(
                                        lambda: emit(
                                            detect_state="waiting_infer_queue",
                                            waiting_infer_queue=True,
                                            detect_waiting=True,
                                        )
                                    )
                                    if d_now < total_frames
                                    else None,
                                )

                            if is_infer or d_now % 8 == 0 or d_now == total_frames:
                                reuse_now = (d_now - inf_t) / d_now if d_now else 0.0
                                emit(
                                    detect_done=d_now,
                                    infer_total=inf_t,
                                    infer_total_provisional=d_now < total_frames,
                                    reuse_rate=round(reuse_now, 6),
                                    exact_frames=ex_now,
                                    approximate_frames=ap_now,
                                )

                        with cond:
                            detect_finished = True
                            d_now = detected_total
                            inf_t = discovered_infer_total
                            ex_now = exact_running
                            ap_now = approx_running
                            cond.notify_all()
                        reuse_now = (d_now - inf_t) / d_now if d_now else 0.0
                        emit(
                            detect_done=d_now,
                            infer_total=inf_t,
                            infer_total_provisional=False,
                            detect_state="completed",
                            waiting_infer_queue=False,
                            detect_waiting=False,
                            reuse_rate=round(reuse_now, 6),
                            exact_frames=ex_now,
                            approximate_frames=ap_now,
                        )
                        put_bounded(
                            detect_to_infer_q,
                            None,
                            "detect",
                            "waiting_infer_queue",
                            "三异步判重收尾已停止",
                        )
                    except BaseException as exc:
                        record_error(exc)
                    finally:
                        with cond:
                            detect_finished = True
                            cond.notify_all()
                        activities["detect"].finish()

                def infer_thread_fn() -> None:
                    nonlocal infer_done_running
                    try:
                        # 惰性等待首帧待超分代表帧；若剩余全为复用帧则不拉起 Video2X
                        first_item = get_bounded(
                            detect_to_infer_q,
                            "infer",
                            "waiting_detect_rep",
                            "三异步超分已停止",
                        )
                        if first_item is None:
                            put_bounded(
                                infer_to_encode_q,
                                None,
                                "infer",
                                "waiting_encode_queue",
                                "三异步超分收尾已停止",
                            )
                            return

                        if active_transport == "pipe":
                            session = backend.open_stream(
                                source.size,
                                source.fps,
                                scale,
                                pause_event=pause_event,
                                cancel_event=cancel_event,
                            )
                            inflight_refs: queue.Queue[int | None] = queue.Queue(
                                maxsize=max(infer_queue_capacity * 2, 16)
                            )
                            feed_errors: list[BaseException] = []

                            def _feed() -> None:
                                try:
                                    cur = first_item
                                    while cur is not None:
                                        if is_stopped():
                                            return
                                        rep_idx, raw_frame = cur
                                        while not is_stopped():
                                            try:
                                                inflight_refs.put(rep_idx, timeout=0.05)
                                                break
                                            except queue.Full:
                                                continue
                                        if is_stopped():
                                            return
                                        session.write_frame(raw_frame)
                                        cur = get_bounded(
                                            detect_to_infer_q,
                                            "infer",
                                            "waiting_detect_rep",
                                            "三异步超分供帧已停止",
                                        )
                                    while not is_stopped():
                                        try:
                                            inflight_refs.put(None, timeout=0.05)
                                            break
                                        except queue.Full:
                                            continue
                                except BaseException as exc:
                                    if not is_stopped():
                                        feed_errors.append(exc)
                                        session.abort("feed_error")
                                    # 唤醒可能阻塞在 inflight_refs.get 上的读端
                                    try:
                                        inflight_refs.put_nowait(None)
                                    except queue.Full:
                                        pass
                                finally:
                                    if not is_stopped():
                                        try:
                                            session.finish_input()
                                        except Exception:
                                            pass

                            feeder = threading.Thread(target=_feed, daemon=True, name="direct-pipe-feeder")
                            try:
                                feeder.start()
                                while True:
                                    if is_stopped():
                                        session.abort("paused" if is_paused() else "cancelled")
                                        raise stop_exception("三异步流式超分已停止")
                                    expected_rep: int | None
                                    while True:
                                        if is_stopped():
                                            session.abort("paused" if is_paused() else "cancelled")
                                            raise stop_exception("三异步流式超分已停止")
                                        try:
                                            expected_rep = inflight_refs.get(timeout=0.05)
                                            break
                                        except queue.Empty:
                                            continue
                                    if expected_rep is None:
                                        break
                                    up_bytes = session.read_frame()
                                    if up_bytes is None:
                                        if is_stopped():
                                            raise stop_exception("三异步流式超分已停止")
                                        if feed_errors:
                                            raise feed_errors[0]
                                        raise MediaError(f"流式超分提前结束：缺少代表帧 {expected_rep}")
                                    put_bounded(
                                        infer_to_encode_q,
                                        (expected_rep, up_bytes),
                                        "infer",
                                        "waiting_encode_queue",
                                        "三异步超分输出已停止",
                                    )
                                    infer_done_running += 1
                                    emit(infer_done=infer_done_running)

                                if not is_stopped() and not feed_errors:
                                    extra = session.read_frame()
                                    if extra is not None:
                                        raise MediaError("流式超分返回了额外帧")
                            finally:
                                if is_stopped():
                                    session.abort("paused" if is_paused() else "cancelled")
                                feeder.join(timeout=5.0)
                                session.close()
                            if feed_errors:
                                raise feed_errors[0]
                            if is_stopped():
                                raise stop_exception("三异步流式超分已停止")
                            put_bounded(
                                infer_to_encode_q,
                                None,
                                "infer",
                                "waiting_encode_queue",
                                "三异步超分收尾已停止",
                            )
                            return

                        # chunked NUT 回退模式
                        chunk_id = 0

                        def _flush_chunk(chunk_in_path: Path, chunk_refs: list[int]) -> None:
                            nonlocal chunk_id, infer_done_running
                            chunk_out_path = work / f"direct_chunk_out_{chunk_id:05d}.nut"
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
                                            raise stop_exception("三异步分块超分输出读取已停止")
                                        up_bytes = media.read_frame(out_pipe, out_frame_bytes)
                                        put_bounded(
                                            infer_to_encode_q,
                                            (expected_rep, up_bytes),
                                            "infer",
                                            "waiting_encode_queue",
                                            "三异步分块超分输出已停止",
                                        )
                                        infer_done_running += 1
                                        emit(infer_done=infer_done_running)
                                    if out_pipe.read(1):
                                        raise MediaError("超分输出 NUT 包含额外帧")
                            finally:
                                safe_unlink(chunk_out_path)

                        eof_seen = False
                        cur: tuple[int, bytes] | None = first_item
                        while cur is not None:
                            if is_stopped():
                                raise stop_exception("三异步分块超分已停止")
                            chunk_refs: list[int] = []
                            chunk_in_path = work / f"direct_chunk_in_{chunk_id:05d}.nut"
                            try:
                                with media.raw_nut_writer(chunk_in_path, source.size, source.fps, cfg=cfg) as nut_writer:
                                    while cur is not None:
                                        if is_stopped():
                                            raise stop_exception("三异步分块超分写帧已停止")
                                        rep_idx, raw_frame = cur
                                        nut_writer.write(raw_frame)
                                        chunk_refs.append(rep_idx)
                                        if len(chunk_refs) >= chunk_frames:
                                            cur = None
                                            break
                                        nxt = get_bounded(
                                            detect_to_infer_q,
                                            "infer",
                                            "waiting_detect_rep",
                                            "三异步分块超分取帧已停止",
                                        )
                                        if nxt is None:
                                            eof_seen = True
                                            cur = None
                                            break
                                        cur = nxt
                                if chunk_refs:
                                    _flush_chunk(chunk_in_path, chunk_refs)
                            except BaseException:
                                safe_unlink(chunk_in_path)
                                raise
                            if eof_seen:
                                break
                            if cur is None:
                                cur = get_bounded(
                                    detect_to_infer_q,
                                    "infer",
                                    "waiting_detect_rep",
                                    "三异步分块超分取帧已停止",
                                )

                        put_bounded(
                            infer_to_encode_q,
                            None,
                            "infer",
                            "waiting_encode_queue",
                            "三异步分块超分收尾已停止",
                        )
                    except BaseException as exc:
                        record_error(exc)
                    finally:
                        activities["infer"].finish()

                def encode_thread_fn() -> None:
                    nonlocal final_mapping, final_exact, final_approx, final_infer_total
                    try:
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
                                        rel_start = encoded_so_far - start_frame
                                        rel_end = rel_start + samples
                                        with cond:
                                            mapping_delta = list(pending_mapping[rel_start:rel_end])
                                        if len(mapping_delta) != samples:
                                            raise MediaError(
                                                f"编码碎片帧数 ({samples}) 超出已判重映射 ({len(mapping_delta)})"
                                            )
                                        frag_end_frame = encoded_so_far + samples - 1
                                        rep_for_end = int(mapping_delta[-1][0])
                                        with rep_lock:
                                            rep_entry = rep_history.pop(frag_end_frame, None)
                                            for old_k in [k for k in rep_history if k < frag_end_frame]:
                                                del rep_history[old_k]
                                        rep_payload = (
                                            rep_entry[1]
                                            if (rep_entry is not None and rep_entry[0] == rep_for_end)
                                            else None
                                        )

                                        commit_info = ckpt.commit_fragment(
                                            init_bytes,
                                            frag_bytes,
                                            seq=seq,
                                            dts=expected_dts,
                                            frames=samples,
                                            last_rep_idx=rep_for_end,
                                            last_rep_bytes=rep_payload,
                                            mapping_delta=mapping_delta,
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

                            collector = threading.Thread(target=_collect, daemon=True, name="direct-fmp4-collect")
                            prog_watcher = threading.Thread(target=_watch_progress, daemon=True, name="direct-enc-prog")
                            collector.start()
                            prog_watcher.start()

                            frames_written = 0
                            last_written_idx: int | None = None
                            active_rep: int | None = recovered_rep_idx
                            active_frame: bytes | None = recovered_rep_frame
                            try:
                                assert proc.stdin is not None
                                for idx in range(start_frame, total_frames):
                                    if is_cancelled():
                                        raise CancelledError("编码写入已取消")
                                    if is_paused():
                                        break
                                    rel_idx = idx - start_frame
                                    with cond:
                                        if rel_idx >= len(pending_mapping) and not is_stopped():
                                            with activities["encode"].waiting("waiting_detect_mapping"):
                                                cond.wait_for(
                                                    lambda: rel_idx < len(pending_mapping)
                                                    or detect_finished
                                                    or is_stopped()
                                                )
                                        if is_cancelled():
                                            raise CancelledError("编码写入已取消")
                                        if is_paused():
                                            break
                                        if rel_idx >= len(pending_mapping):
                                            raise MediaError(f"判重映射提前结束：缺少第 {idx} 帧")
                                        rep, is_infer = pending_mapping[rel_idx]

                                    if is_infer:
                                        item = get_bounded(
                                            infer_to_encode_q,
                                            "encode",
                                            "waiting_infer_frame",
                                            "三异步编码取帧已停止",
                                        )
                                        if item is None:
                                            raise MediaError(f"超分队列提前结束：缺少第 {idx} 帧")
                                        got_rep, up_frame = item
                                        if got_rep != idx or rep != idx:
                                            raise MediaError(
                                                f"代表帧索引错位：got={got_rep}, mapping=[{rep}, infer] at {idx}"
                                            )
                                        active_rep = idx
                                        active_frame = up_frame
                                    else:
                                        if active_frame is None or active_rep != rep:
                                            raise MediaError(
                                                f"复用帧 {idx} 引用了无效代表帧 {rep} (当前 {active_rep})"
                                            )
                                    proc.stdin.write(active_frame)
                                    frames_written += 1
                                    last_written_idx = idx
                                    if (
                                        idx < total_frames - 1
                                        and rel_idx % gop_frames == gop_frames - 1
                                        and active_rep is not None
                                        and active_frame is not None
                                    ):
                                        with rep_lock:
                                            rep_history[idx] = (active_rep, active_frame)

                                if (
                                    is_paused()
                                    and last_written_idx is not None
                                    and last_written_idx < total_frames - 1
                                    and active_rep is not None
                                    and active_frame is not None
                                ):
                                    with rep_lock:
                                        rep_history[last_written_idx] = (active_rep, active_frame)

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
                                    with cond:
                                        final_mapping = list(committed_rows) + list(pending_mapping)
                                        final_exact = exact_running
                                        final_approx = approx_running
                                        final_infer_total = discovered_infer_total
                                if is_cancelled():
                                    raise CancelledError("三异步编码已取消")
                                if is_paused():
                                    raise PausedError("三异步流水线已暂停并保存检查点")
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
                    except BaseException as exc:
                        record_error(exc)
                    finally:
                        activities["encode"].finish()

                run_started = time.monotonic()
                for act in activities.values():
                    act.reset()
                with progress_lock:
                    detect_rate.update(start_frame, now=0.0)
                    infer_rate.update(infer_before, now=run_started)
                    encode_rate.update(start_frame, now=run_started)
                emit(stage="direct_running", phase="direct_running")
                with phase(
                    f"三异步直跑（{effective_reuse.strategy} ∥ {active_transport} 超分 ∥ fMP4 编码，起始帧 {start_frame}/{total_frames}）"
                ):
                    t_detect = threading.Thread(target=detect_thread_fn, name="direct-detect")
                    t_infer = threading.Thread(target=infer_thread_fn, name="direct-infer")
                    t_encode = threading.Thread(target=encode_thread_fn, name="direct-encode")
                    try:
                        t_detect.start()
                        t_infer.start()
                        t_encode.start()
                        while t_detect.is_alive() or t_infer.is_alive() or t_encode.is_alive():
                            if cancel_event is not None and cancel_event.is_set():
                                abort_event.set()
                                with cond:
                                    cond.notify_all()
                            if is_stopped() and not t_detect.is_alive():
                                drained = _drain_queue(detect_to_infer_q)
                                if drained > 0:
                                    LOG.info("direct_3stage 停止，提前释放 detect_to_infer_q 中 %s 帧缓冲", drained)
                            t_detect.join(timeout=0.1)
                            t_infer.join(timeout=0.1)
                            t_encode.join(timeout=0.1)
                    finally:
                        # 确保暂停/取消/异常退出时立即释放所有未消费的原始帧与超分帧引用
                        drained_detect = _drain_queue(detect_to_infer_q)
                        drained_infer = _drain_queue(infer_to_encode_q)
                        with rep_lock:
                            rep_history.clear()
                        if (errors or is_stopped()) and (drained_detect > 0 or drained_infer > 0):
                            LOG.info(
                                "direct_3stage 收尾释放队列缓冲：detect_to_infer_q=%s 帧，infer_to_encode_q=%s 帧",
                                drained_detect,
                                drained_infer,
                            )
                        if errors or is_stopped():
                            with cond:
                                pending_mapping.clear()

                if errors:
                    for err in errors:
                        if not isinstance(err, PausedError):
                            raise err
                    raise errors[0]
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError("三异步执行已取消")
                if pause_event is not None and pause_event.is_set():
                    raise PausedError("三异步执行已暂停")

            # 校验映射拓扑完整性
            mapping_pairs = [[rep, "infer" if is_inf else "reuse"] for rep, is_inf in final_mapping]
            if not reuse.validate_mapping(mapping_pairs, total_frames, effective_reuse.strategy):
                raise MediaError("三异步流水线生成的逐帧映射拓扑校验失败")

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

    reuse_frames = total_frames - final_infer_total
    reuse_rate = reuse_frames / total_frames if total_frames else 0.0
    elapsed = round(time.monotonic() - started, 3)
    stage_stats = {
        "detect": activities["detect"].stats(total_frames - start_frame),
        "infer": activities["infer"].stats(final_infer_total - infer_before),
        "encode": activities["encode"].stats(total_frames - start_frame),
    }
    emit(
        stage="completed",
        phase="completed",
        detect_done=total_frames,
        detect_state="completed",
        waiting_infer_queue=False,
        detect_waiting=False,
        infer_done=final_infer_total,
        infer_total=final_infer_total,
        infer_total_provisional=False,
        encode_done=total_frames,
        committed_frames=total_frames,
        resumable=False,
        checkpoint_bytes=0,
        reuse_rate=round(reuse_rate, 6),
        exact_frames=final_exact,
        approximate_frames=final_approx,
        stages=stage_stats,
    )
    return DirectExecutionResult(
        video_id=video_id,
        output_path=published,
        total_frames=total_frames,
        infer_frames=final_infer_total,
        reuse_frames=reuse_frames,
        exact_frames=final_exact,
        approximate_frames=final_approx,
        reuse_rate=round(reuse_rate, 6),
        strategy=effective_reuse.strategy,
        strictness=effective_reuse.strictness,
        slow_ratio=effective_reuse.slow_ratio,
        elapsed_s=elapsed,
        execution_backend_spec=backend.runtime_spec(scale)
        | {
            "encoding": encoding.parameters(source.fps),
            "active_transport": active_transport,
            "workflow_mode": "direct_3stage",
            "stages": stage_stats,
        },
        media_evidence=evidence,
    )
