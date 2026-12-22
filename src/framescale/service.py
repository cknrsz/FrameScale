"""与 CLI / HTTP 完全解耦的核心业务服务层。

负责：
- 队列管理与持久化（queue.json）
- 视频元数据探测与缩略图生成
- 第一阶段预分析、revision 版本控制与可中断重算（零 Video2X 依赖）
- 确认门禁（confirm / unconfirm / export plan）
- 第二阶段单 GPU 排队调度与实时 SSE 事件广播
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from framescale import analyzer
from framescale import checkpoint
from framescale import config
from framescale import direct_pipeline
from framescale import media
from framescale import pipeline
from framescale import reuse
from framescale import updater
from framescale import version
from framescale.backend import (
    DeviceSelectionError,
    UpscaleBackend,
    Video2XBackend,
    build_model_groups,
    create_backend,
    discover_models,
    resolve_available_model,
    safe_query_nvidia_gpus,
)
from framescale.common import (
    DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    LOG,
    CancelledError,
    DiskSpaceError,
    MediaError,
    PausedError,
    RateEstimator,
    VfrMediaError,
    atomic_record,
    classify_user_error,
    command,
    ensure_disk_space,
    fast_file_hash,
    format_error_detail,
    format_user_error,
    identity,
    is_enospc,
    is_image_path,
    list_supported_media,
    list_supported_videos,
    load_record,
    map_stage_key,
    map_stage_label,
    normalize_local_path,
    safe_replace,
    safe_unlink,
)
from framescale.storage import LocalStorage, build_analysis_spec, build_confirmed_plan


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
AFTER_COMPLETE_COUNTDOWN_S = 60
_RUNNING_POWER_STATUSES = frozenset({"analyzing", "running"})


def set_thread_execution_state(flags: int) -> bool:
    """在 Windows 下调用 SetThreadExecutionState；非 Windows 平台安全空操作。"""
    if os.name != "nt":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        result = kernel32.SetThreadExecutionState(int(flags))
        return bool(result)
    except Exception as exc:
        LOG.warning("调用 SetThreadExecutionState(0x%08X) 失败：%s", int(flags) & 0xFFFFFFFF, exc)
        return False


def perform_system_power_action(action: str) -> dict[str, Any]:
    """执行 Windows 系统睡眠或关机操作（非 Windows 或异常时安全兜底返回）。"""
    clean_action = str(action or "").strip().lower()
    if clean_action not in {"sleep", "shutdown"}:
        return {"ok": False, "action": clean_action, "executed": False, "error": f"不支持的系统电源动作：{action}"}
    if os.name != "nt":
        return {"ok": False, "action": clean_action, "executed": False, "error": "仅支持在 Windows 上执行系统电源操作"}
    try:
        if clean_action == "sleep":
            powrprof = ctypes.windll.powrprof
            ok = bool(powrprof.SetSuspendState(0, 0, 0))
            if not ok:
                return {"ok": False, "action": "sleep", "executed": False, "error": "SetSuspendState 返回失败"}
            return {"ok": True, "action": "sleep", "executed": True}
        subprocess.Popen(["shutdown", "/s", "/t", "0"])
        return {"ok": True, "action": "shutdown", "executed": True}
    except Exception as exc:
        LOG.exception("执行系统电源动作失败 (%s)：%s", clean_action, exc)
        return {"ok": False, "action": clean_action, "executed": False, "error": str(exc)}


class _SleepInhibitor:
    """在单一专用线程上管理 Windows SetThreadExecutionState，避免跨线程释放残留防休眠锁。"""

    def __init__(self, setter: Callable[[int], bool] | None = None) -> None:
        self._setter = setter
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active = False
        self._applied_active = False
        self._desired_active = False
        self._generation = 0
        self._applied_generation = 0
        self._stop = False
        self._thread: threading.Thread | None = None

    def _call_setter(self, flags: int) -> bool:
        fn = self._setter if self._setter is not None else set_thread_execution_state
        try:
            return bool(fn(flags))
        except Exception as exc:
            LOG.warning("防休眠状态更新异常：%s", exc)
            return False

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop = False
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="framescale-sleep-inhibitor",
        )
        self._thread.start()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop and self._applied_generation == self._generation:
                    self._cond.wait()
                if self._stop:
                    should_release = self._applied_active
                    break
                target = self._desired_active
                gen = self._generation
                need_call = target != self._applied_active
            if need_call:
                flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if target else ES_CONTINUOUS
                self._call_setter(flags)
            with self._cond:
                if gen >= self._applied_generation:
                    self._applied_active = target
                    self._applied_generation = gen
                self._cond.notify_all()
        if should_release:
            self._call_setter(ES_CONTINUOUS)
        with self._cond:
            self._applied_active = False
            self._cond.notify_all()

    def set_active(self, active: bool) -> bool:
        desired = bool(active)
        with self._cond:
            if desired == self._active and self._applied_active == desired:
                return self._active
            self._active = desired
            self._desired_active = desired
            self._generation += 1
            target_gen = self._generation
            if desired or (self._thread is not None and self._thread.is_alive()):
                self._ensure_thread_locked()
                self._cond.notify_all()
                deadline = time.monotonic() + 2.0
                while self._applied_generation < target_gen and not self._stop:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._cond.wait(timeout=rem)
            else:
                self._applied_active = False
                self._applied_generation = target_gen
            return self._active

    def release(self) -> None:
        self.set_active(False)

    def close(self) -> None:
        thread: threading.Thread | None = None
        with self._cond:
            self._active = False
            self._desired_active = False
            self._stop = True
            self._cond.notify_all()
            thread = self._thread
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)


class ConflictError(MediaError):
    """状态机冲突（例如未确认即启动第二阶段、或任务正在运行中）。"""


class NotFoundError(MediaError):
    """队列中不存在指定视频或资源。"""


class FrameScaleService:
    """本地视频超分队列与两阶段调度服务。"""

    def __init__(
        self,
        cfg: config.AppConfig | None = None,
        *,
        config_path: Path | None = None,
        backend_factory: Callable[[config.AppConfig], UpscaleBackend] | None = None,
    ) -> None:
        self.config_path = config_path
        self.cfg = cfg or config.load_app_config(config_path)
        self.storage = LocalStorage(
            self.cfg.data_path,
            self.cfg.output_path,
            temp_dir=self.cfg.temp_path,
        )
        self.cache_manager = analyzer.FrameCacheManager(self.storage, self.cfg.max_frame_cache_gib)
        self.decoder_pool = media.ResidentFrameDecoderPool(
            idle_timeout_s=self.cfg.preview_decoder_idle_s,
            max_open=self.cfg.preview_decoder_max_open,
        )
        self.frame_images = analyzer.FrameImageServer(
            self.cache_manager,
            self.cfg,
            decoder_pool=self.decoder_pool,
        )
        self.backend_factory = backend_factory or (lambda c: create_backend(c, use_mock=False))

        self._lock = threading.RLock()
        self._queue_path = self.storage.data_dir / "queue.json"
        self._entries: dict[str, dict[str, Any]] = {}
        self._media_cache: dict[str, media.Media] = {}

        # 第一阶段可中断重算控制（按 video_id）
        self._recalc_tokens: dict[str, tuple[int, threading.Event]] = {}
        # 第一阶段批量串行预分析队列与控制（仅接管 two_stage 且 strategy != "off"）
        # 使用 Condition 基于 self._entries 最新顺序动态捞取，支持拖拽排序与插队让位
        self._shutdown_requested = False
        self._analyze_cond = threading.Condition(self._lock)
        self._analyze_worker_started = False
        self._analyze_cancel_events: dict[str, threading.Event] = {}
        self._analyze_pause_events: dict[str, threading.Event] = {}
        self._analyze_discard_checkpoint: dict[str, bool] = {}
        self._analyze_done_events: dict[str, threading.Event] = {}
        self._analyze_preempt_ids: set[str] = set()
        self._analyze_user_pause_ids: set[str] = set()
        # 第二阶段执行控制
        self._exec_cond = threading.Condition(self._lock)
        self._exec_cancel_events: dict[str, threading.Event] = {}
        self._exec_pause_events: dict[str, threading.Event] = {}
        self._exec_discard_checkpoint: dict[str, bool] = {}
        self._exec_done_events: dict[str, threading.Event] = {}
        self._exec_preempt_ids: set[str] = set()
        self._exec_user_pause_ids: set[str] = set()
        self._exec_worker_started = False

        # 防休眠与完成后自动行为状态
        self._sleep_inhibitor = _SleepInhibitor()
        self._had_active_exec = False
        self._pending_after_complete: dict[str, Any] | None = None
        self._after_complete_token = 0

        # 应用内更新管理器
        self.update_manager = updater.UpdateManager(
            on_progress=self._on_update_progress,
            has_active_tasks_fn=self.has_active_tasks,
        )

        # SSE 事件订阅者
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._sub_lock = threading.Lock()

        # 面向用户的活动记录（环形缓冲 + JSONL 持久化，上限 1000 条）
        self._activity_max = 1000
        self._activity_path = self.storage.data_dir / "activity.jsonl"
        self._activity_lock = threading.Lock()
        self._activity_logs: deque[dict[str, Any]] = deque(maxlen=self._activity_max)
        self._next_activity_id = 1
        self._activity_appends_since_compact = 0
        self._load_activity_logs()

        self._load_queue()

    def _load_activity_logs(self) -> None:
        if not self._activity_path.is_file():
            return
        loaded: list[dict[str, Any]] = []
        valid_total = 0
        corrupt_count = 0
        max_id = 0
        try:
            with self._activity_path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        corrupt_count += 1
                        continue
                    if not isinstance(obj, dict) or "message" not in obj:
                        corrupt_count += 1
                        continue
                    level = obj.get("level")
                    if level not in {"info", "warn", "error"}:
                        level = "info"
                    raw_id = obj.get("id")
                    if isinstance(raw_id, int) and raw_id > 0:
                        entry_id = raw_id
                    else:
                        max_id += 1
                        entry_id = max_id
                    if entry_id > max_id:
                        max_id = entry_id
                    detail = obj.get("detail")
                    if detail is not None:
                        detail = str(detail)[:800]
                    raw_msg_params = obj.get("message_params")
                    raw_reason_params = obj.get("reason_params")
                    raw_stage = obj.get("stage")
                    item = {
                        "id": entry_id,
                        "ts": str(obj.get("ts") or datetime.now().astimezone().isoformat(timespec="seconds")),
                        "level": level,
                        "kind": obj.get("kind"),
                        "stage": raw_stage,
                        "stage_key": obj.get("stage_key") or (map_stage_key(raw_stage) if raw_stage else None),
                        "video_id": obj.get("video_id"),
                        "video_name": obj.get("video_name"),
                        "message": str(obj.get("message")),
                        "message_key": str(obj["message_key"]) if obj.get("message_key") else None,
                        "message_params": raw_msg_params if isinstance(raw_msg_params, dict) and raw_msg_params else None,
                        "reason": str(obj["reason"]) if obj.get("reason") is not None else None,
                        "reason_key": str(obj["reason_key"]) if obj.get("reason_key") else None,
                        "reason_params": raw_reason_params if isinstance(raw_reason_params, dict) and raw_reason_params else None,
                        "detail": detail,
                    }
                    valid_total += 1
                    loaded.append(item)
        except OSError:
            return
        if corrupt_count:
            LOG.warning("加载 activity.jsonl 时跳过 %d 条损坏记录", corrupt_count)
        trimmed = loaded[-self._activity_max :]
        with self._activity_lock:
            self._activity_logs = deque(trimmed, maxlen=self._activity_max)
            self._next_activity_id = max_id + 1
            needs_compact = valid_total > self._activity_max or corrupt_count > 0
            if needs_compact:
                self._compact_activity_logs_locked()

    def _compact_activity_logs_locked(self) -> None:
        self._activity_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._activity_path.with_name(f".activity.{uuid.uuid4().hex}.tmp")
        try:
            payload = "".join(
                json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
                for item in self._activity_logs
            )
            temp.write_text(payload, encoding="utf-8")
            safe_replace(temp, self._activity_path)
            self._activity_appends_since_compact = 0
        except OSError as exc:
            LOG.warning("压缩写入 activity.jsonl 失败：%s", exc)
        finally:
            safe_unlink(temp)

    def _record_activity(
        self,
        level: str,
        message: str,
        *,
        kind: str | None = None,
        stage: str | None = None,
        stage_key: str | None = None,
        video_id: str | None = None,
        video_name: str | None = None,
        message_key: str | None = None,
        message_params: dict[str, Any] | None = None,
        reason: str | None = None,
        reason_key: str | None = None,
        reason_params: dict[str, Any] | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        eff_level = level if level in {"info", "warn", "error"} else "info"
        clean_detail = str(detail)[:800] if detail else None
        eff_stage_key = stage_key or (map_stage_key(stage) if stage else None)
        clean_msg_params = dict(message_params) if message_params else None
        clean_reason_params = dict(reason_params) if reason_params else None
        with self._activity_lock:
            entry = {
                "id": self._next_activity_id,
                "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                "level": eff_level,
                "kind": kind,
                "stage": stage,
                "stage_key": eff_stage_key,
                "video_id": video_id,
                "video_name": video_name,
                "message": str(message),
                "message_key": message_key,
                "message_params": clean_msg_params,
                "reason": str(reason) if reason else None,
                "reason_key": reason_key,
                "reason_params": clean_reason_params,
                "detail": clean_detail,
            }
            self._next_activity_id += 1
            self._activity_logs.append(entry)
            try:
                self._activity_path.parent.mkdir(parents=True, exist_ok=True)
                with self._activity_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
                self._activity_appends_since_compact += 1
                if self._activity_appends_since_compact >= 200:
                    self._compact_activity_logs_locked()
            except OSError as exc:
                LOG.warning("写入 activity.jsonl 失败：%s", exc)
        self._emit_event("activity_log", entry)
        return entry

    def get_logs(
        self,
        *,
        level: str | None = None,
        video_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        clamped_limit = max(1, min(self._activity_max, int(limit)))
        with self._activity_lock:
            snapshot = list(reversed(self._activity_logs))
            total = len(snapshot)
        level_filter = (level or "").strip().lower()
        if level_filter in {"warn_error", "warn,error", "issues"}:
            snapshot = [x for x in snapshot if x["level"] in {"warn", "error"}]
        elif level_filter in {"info", "warn", "error"}:
            snapshot = [x for x in snapshot if x["level"] == level_filter]
        if video_id:
            snapshot = [x for x in snapshot if x.get("video_id") == video_id]
        return {
            "items": snapshot[:clamped_limit],
            "log_dir": str(self.cfg.logs_path),
            "total": total,
        }

    def clear_logs(self) -> dict[str, Any]:
        """仅清空面向用户的活动记录与 activity.jsonl，严禁删除或清空开发日志 desktop.log。"""
        with self._activity_lock:
            count = len(self._activity_logs)
            self._activity_logs.clear()
            self._activity_appends_since_compact = 0
            try:
                safe_unlink(self._activity_path)
            except OSError as exc:
                LOG.warning("清理 activity.jsonl 失败：%s", exc)
        return {"cleared": True, "count": count, "log_dir": str(self.cfg.logs_path)}

    def _error_fields(self, entry: dict[str, Any]) -> dict[str, Any]:
        raw_err = entry.get("error")
        if not raw_err:
            return {
                "error_reason": None,
                "error_reason_key": None,
                "error_reason_params": None,
                "error_stage": None,
                "error_stage_key": None,
                "error_detail": None,
            }
        stage = entry.get("error_stage")
        stage_key = entry.get("error_stage_key") or (map_stage_key(stage) if stage else None)
        reason_key = entry.get("error_reason_key")
        reason_params = entry.get("error_reason_params")
        reason = entry.get("error_reason")
        if reason is None or (reason_key is None and reason_params is None):
            cls_key, cls_params, cls_reason = classify_user_error(raw_err, stage=stage)
            if reason is None:
                reason = cls_reason
            if reason_key is None:
                reason_key = cls_key
            if reason_params is None and cls_params:
                reason_params = cls_params
        detail = entry.get("error_detail") or format_error_detail(raw_err, stage=stage)
        return {
            "error_reason": reason,
            "error_reason_key": reason_key,
            "error_reason_params": reason_params or None,
            "error_stage": stage,
            "error_stage_key": stage_key,
            "error_detail": detail,
        }

    def _video_name_of(self, video_id: str) -> str | None:
        with self._lock:
            entry = self._entries.get(video_id)
            return entry.get("name") if entry else None

    def _load_queue(self) -> None:
        data = load_record(self._queue_path)
        if not data or not isinstance(data.get("items"), list):
            return
        resumable_loaded: list[tuple[str, str, str, str, int]] = []
        cleared_completed_items: list[tuple[str, dict[str, Any]]] = []
        for item in data["items"]:
            vid = item.get("video_id")
            if not vid:
                continue
            if item.get("temp_dir"):
                self.storage.bind_task_temp_dir(vid, item["temp_dir"])
            # 再次启动时自动清除已完成任务（仅清理队列记录与临时目录，不删原片与成片）
            if item.get("status") == "completed":
                cleared_completed_items.append((vid, item))
                continue
            # 向后兼容迁移旧队列中的 "adjacent" / "dual_rep" 策略为 "reuse"
            ov = item.get("overrides")
            if isinstance(ov, dict):
                if ov.get("strategy") in {"adjacent", "dual_rep"}:
                    ov["strategy"] = "reuse"
                for legacy_k in (
                    "global_mae_threshold",
                    "strict_global_mae",
                    "strict_block_mae",
                    "loose_global_mae",
                    "loose_block_mae",
                ):
                    ov.pop(legacy_k, None)
            a_sum_legacy = item.get("analysis_summary")
            if isinstance(a_sum_legacy, dict) and a_sum_legacy.get("strategy") in {"adjacent", "dual_rep"}:
                a_sum_legacy["strategy"] = "reuse"

            # 校验已有 analysis.json 是否属于当前算法版本（避免加载旧版 dual_rep 分析）
            existing_analysis = self.storage.load_analysis(vid)
            analysis_is_current = False
            if existing_analysis is not None:
                a_spec = existing_analysis.get("analysis_spec") or {}
                a_algo = (a_spec.get("reuse") or {}).get("algorithm")
                a_schema = int(a_spec.get("schema_version") or 0)
                if a_algo in set(reuse.ALGORITHM_VERSIONS.values()) and a_schema >= 4:
                    analysis_is_current = True
                else:
                    # 旧版代表帧分析产物不兼容，重置任务状态回到 queued（不删原片与成片）
                    item["analysis_summary"] = None
                    item["confirmed"] = False
                    self.storage.invalidate_plan(vid)
                    if item.get("status") in {"analyzed", "confirmed"}:
                        item["status"] = "queued"
                        item["progress"] = {}

            # 若上次进程异常退出，将遗留的运行中状态回退为安全可重试/可续跑状态
            if item.get("status") in {"queued_analyze", "analyzing", "paused_analyze", "recalculating"}:
                a_summary = self._inspect_analysis_ckpt(vid)
                if a_summary is not None:
                    item["status"] = "paused_analyze"
                    prog = dict(item.get("progress") or {})
                    prog.update(
                        {
                            "phase": "paused_analyze",
                            "stage": "paused_analyze",
                            "done": a_summary["committed_frames"],
                            "total": a_summary["total_frames"],
                            "analysis_committed_frames": a_summary["committed_frames"],
                            "analysis_resumable": True,
                            "analysis_checkpoint_bytes": a_summary["checkpoint_bytes"],
                        }
                    )
                    item["progress"] = prog
                    resumable_loaded.append((vid, str(item.get("name") or vid), f"预分析断点（已存 {a_summary['committed_frames']} 帧）", "logs.msg.resumable_analyze_detected", int(a_summary["committed_frames"])))
                else:
                    item["status"] = "analyzed" if analysis_is_current else "queued"
            elif item.get("status") in {"queued_exec", "running", "paused"}:
                wf_mode = self._effective_video_config(item)["workflow_mode"]
                summary = self._find_exec_ckpt(vid, workflow_mode=wf_mode)
                can_resume = summary is not None and (wf_mode == "direct_3stage" or item.get("confirmed"))
                if can_resume and summary is not None:
                    item["status"] = "paused"
                    prog = dict(item.get("progress") or {})
                    prog.update(
                        {
                            "stage": "paused",
                            "committed_frames": summary["committed_frames"],
                            "committed_gops": summary["committed_gops"],
                            "resume_from_frame": summary["resume_from_frame"],
                            "resumable": True,
                            "checkpoint_bytes": summary["checkpoint_bytes"],
                        }
                    )
                    item["progress"] = prog
                    resumable_loaded.append((vid, str(item.get("name") or vid), f"超分断点（已存 {summary['committed_frames']} 帧）", "logs.msg.resumable_exec_detected", int(summary["committed_frames"])))
                else:
                    if item.get("confirmed"):
                        item["status"] = "confirmed"
                    else:
                        item["status"] = "analyzed" if analysis_is_current else "queued"
            self._entries[vid] = item
        if cleared_completed_items:
            self._save_queue_locked()
            for vid, item in cleared_completed_items:
                self._cleanup_task_temp(vid, keep_thumbnail=False, entry=item)
        for vid, vname, desc, msg_key, saved_frames in resumable_loaded:
            self._record_activity(
                "warn",
                f"检测到上次中断的可续跑任务：{desc}",
                stage="系统",
                video_id=vid,
                video_name=vname,
                message_key=msg_key,
                message_params={"frames": saved_frames},
            )

    def _save_queue_locked(self) -> None:
        atomic_record(self._queue_path, {"version": 1, "items": list(self._entries.values())})

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._sub_lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._sub_lock:
            self._subscribers.discard(q)

    def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {"event": event_type, "timestamp": time.time(), "data": payload}
        with self._sub_lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except queue.Empty:
                    pass

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            out = self.cfg.to_dict()
            out["default_temp_dir"] = str(self.cfg.default_temp_dir)
            return out

    def _has_temp_dir_blocking_tasks_locked(self) -> bool:
        return any(
            entry.get("status") in {"running", "queued_exec", "analyzing", "queued_analyze", "recalculating"}
            for entry in self._entries.values()
        )

    def _has_running_tasks_locked(self) -> bool:
        return any(entry.get("status") in _RUNNING_POWER_STATUSES for entry in self._entries.values())

    def _has_exec_active_locked(self) -> bool:
        return any(entry.get("status") in {"running", "queued_exec"} for entry in self._entries.values())

    def _all_tasks_completed_locked(self) -> bool:
        return bool(self._entries) and all(entry.get("status") == "completed" for entry in self._entries.values())

    def _sync_sleep_inhibition(self) -> bool:
        with self._lock:
            desired = bool(
                self.cfg.prevent_sleep
                and not self._shutdown_requested
                and self._has_running_tasks_locked()
            )
        return self._sleep_inhibitor.set_active(desired)

    def _cancel_after_complete_locked(self, reason: str = "cancelled") -> dict[str, Any] | None:
        pending = self._pending_after_complete
        if pending is None:
            return None
        self._pending_after_complete = None
        return {
            "action": pending["action"],
            "token": pending["token"],
            "reason": reason,
        }

    def _check_after_complete_locked(self) -> dict[str, Any] | None:
        if not self._had_active_exec or self._shutdown_requested:
            return None
        if not self._all_tasks_completed_locked():
            return None
        self._had_active_exec = False
        action = str(self.cfg.after_complete_action or "none").strip().lower()
        if action not in {"exit", "sleep", "shutdown"}:
            return None
        self._after_complete_token += 1
        pending = {
            "action": action,
            "countdown_s": AFTER_COMPLETE_COUNTDOWN_S,
            "token": self._after_complete_token,
        }
        self._pending_after_complete = pending
        return dict(pending)

    def cancel_after_complete(self, reason: str = "user_cancelled") -> dict[str, Any]:
        with self._lock:
            cancelled = self._cancel_after_complete_locked(reason)
        if cancelled is not None:
            self._emit_event("after_complete_cancelled", cancelled)
            return {"cancelled": True, **cancelled}
        return {"cancelled": False, "reason": reason}

    def prepare_after_complete_action(self, action: str, *, token: int | None = None) -> dict[str, Any]:
        clean_action = str(action or "").strip().lower()
        if clean_action not in {"exit", "sleep", "shutdown"}:
            raise ValueError(f"不支持的完成后动作：{action!r}")
        with self._lock:
            pending = self._pending_after_complete
            if token is not None:
                if pending is None or pending.get("token") != token:
                    return {"ok": False, "cancelled": True, "action": clean_action, "error": "倒计时已取消"}
            if self._has_running_tasks_locked() or self._has_exec_active_locked():
                self._cancel_after_complete_locked("new_task_started")
                return {"ok": False, "cancelled": True, "action": clean_action, "error": "仍有活动任务，已中止自动动作"}
            self._pending_after_complete = None
        # 执行任何退出/睡眠/关机动作前，务必先释放防休眠锁
        self._sleep_inhibitor.release()
        return {"ok": True, "cancelled": False, "action": clean_action}

    def execute_after_complete_action(self, action: str, *, token: int | None = None) -> dict[str, Any]:
        prep = self.prepare_after_complete_action(action, token=token)
        if not prep.get("ok"):
            return {**prep, "executed": False}
        clean_action = prep["action"]
        if clean_action == "exit":
            self.shutdown(mode="pause", timeout=5.0)
            return {"ok": True, "action": "exit", "executed": True}
        return perform_system_power_action(clean_action)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        cancelled_ac: dict[str, Any] | None = None
        with self._lock:
            if "temp_dir" in patch and self._has_temp_dir_blocking_tasks_locked():
                raise ConflictError("队列存在运行中或排队中任务，暂不支持修改临时目录")
            current = self.cfg.to_dict()
            for key, value in patch.items():
                if key not in current:
                    continue
                if key == "device":
                    current[key] = None if (value is None or value == "auto") else value
                elif key == "temp_dir":
                    if value is None or str(value).strip() == "":
                        current[key] = None
                    else:
                        target_tmp = normalize_local_path(value)
                        try:
                            target_tmp.mkdir(parents=True, exist_ok=True)
                            probe_file = target_tmp / f".framescale_write_test_{uuid.uuid4().hex}"
                            probe_file.write_bytes(b"ok")
                            safe_unlink(probe_file)
                        except OSError as exc:
                            raise MediaError(f"临时目录不可写或无法创建：{target_tmp}（{exc}）") from exc
                        current[key] = str(target_tmp)
                elif key == "skipped_update_version":
                    current[key] = None if (value is None or value == "") else value
                elif value is not None:
                    current[key] = value
            new_cfg = config.AppConfig.from_dict(current)
            prev_bindings = self.storage.copy_task_temp_bindings()
            self.cfg = new_cfg
            self.storage = LocalStorage(
                new_cfg.data_path,
                new_cfg.output_path,
                temp_dir=new_cfg.temp_path,
                task_temp_roots=prev_bindings,
            )
            self._activity_path = self.storage.data_dir / "activity.jsonl"
            self.cache_manager = analyzer.FrameCacheManager(self.storage, new_cfg.max_frame_cache_gib)
            old_frame_images = self.frame_images
            self.decoder_pool.configure(
                idle_timeout_s=new_cfg.preview_decoder_idle_s,
                max_open=new_cfg.preview_decoder_max_open,
            )
            self.frame_images = analyzer.FrameImageServer(
                self.cache_manager,
                new_cfg,
                decoder_pool=self.decoder_pool,
            )
            old_frame_images.close(release_pool=False)
            if self.config_path is not None:
                config.save_app_config(new_cfg, self.config_path)
            if (
                self._pending_after_complete is not None
                and new_cfg.after_complete_action != self._pending_after_complete.get("action")
            ):
                cancelled_ac = self._cancel_after_complete_locked("config_changed")
            result = new_cfg.to_dict()
            result["default_temp_dir"] = str(new_cfg.default_temp_dir)
        self._sync_sleep_inhibition()
        if cancelled_ac is not None:
            self._emit_event("after_complete_cancelled", cancelled_ac)
        return result

    def _on_update_progress(self, payload: dict[str, Any]) -> None:
        self._emit_event("update_progress", payload)

    def get_update_status(self) -> dict[str, Any]:
        return self.update_manager.get_status()

    def check_for_update(
        self,
        *,
        mode: str = "manual",
        manifest_url: str | None = None,
    ) -> dict[str, Any]:
        clean_mode = "auto" if str(mode).strip().lower() == "auto" else "manual"
        with self._lock:
            skipped = self.cfg.skipped_update_version
        return self.update_manager.check(
            mode=clean_mode,  # type: ignore[arg-type]
            manifest_url=manifest_url,
            skipped_version=skipped,
        )

    def start_update(
        self,
        *,
        manifest_url: str | None = None,
        ui_texts: dict[str, str] | None = None,
        icon_path: Path | None = None,
    ) -> dict[str, Any]:
        return self.update_manager.start_download(
            manifest_url=manifest_url,
            ui_texts=ui_texts,
            icon_path=icon_path,
        )

    def cancel_update(self) -> dict[str, Any]:
        return self.update_manager.cancel()

    def apply_prepared_update(self) -> dict[str, Any]:
        return self.update_manager.launch_prepared_apply()

    def _is_entry_yielding_locked(self, video_id: str) -> bool:
        return video_id in self._exec_preempt_ids or video_id in self._analyze_preempt_ids

    def _entry_or_raise(self, video_id: str) -> dict[str, Any]:
        entry = self._entries.get(video_id)
        if entry is None:
            raise NotFoundError(f"未找到视频任务：{video_id}")
        return entry

    def _entry_media_type(self, entry: dict[str, Any]) -> str:
        mt = entry.get("media_type")
        if mt in {"video", "image"}:
            return mt
        meta_mt = (entry.get("meta") or {}).get("media_type")
        if meta_mt in {"video", "image"}:
            return meta_mt
        src = entry.get("source_path") or entry.get("name") or ""
        return "image" if src and is_image_path(src) else "video"

    def _effective_video_config(self, entry: dict[str, Any]) -> dict[str, Any]:
        ov = entry.get("overrides") or {}
        if self._entry_media_type(entry) == "image":
            raw_fmt = str(ov.get("output_format") or config.DEFAULT_IMAGE_OUTPUT_FORMAT).strip().lower().lstrip(".")
            img_fmt = raw_fmt if raw_fmt in config.SUPPORTED_IMAGE_OUTPUT_FORMATS else config.DEFAULT_IMAGE_OUTPUT_FORMAT
            return {
                "workflow_mode": "direct_3stage",
                "strategy": "off",
                "strictness": self.cfg.strictness,
                "slow_ratio": float(self.cfg.slow_ratio),
                "block_mae_threshold": None,
                "scale_mode": ov.get("scale_mode", self.cfg.scale_mode),
                "model": ov.get("model", self.cfg.model),
                "noise": ov.get("noise", self.cfg.noise),
                "output_format": img_fmt,
                "encoder_codec": self.cfg.encoder_codec,
                "crf": self.cfg.crf,
                "nvenc_cq": self.cfg.nvenc_cq,
                "preset": None,
            }
        raw_strategy = ov.get("strategy", self.cfg.strategy)
        strategy = reuse.normalize_strategy(raw_strategy)
        return {
            "workflow_mode": ov.get("workflow_mode", self.cfg.workflow_mode),
            "strategy": strategy,
            "strictness": ov.get("strictness", self.cfg.strictness)
            if ov.get("block_mae_threshold") is None
            else ov.get("strictness"),
            "slow_ratio": float(ov.get("slow_ratio", self.cfg.slow_ratio)),
            "block_mae_threshold": ov.get("block_mae_threshold"),
            "scale_mode": ov.get("scale_mode", self.cfg.scale_mode),
            "model": ov.get("model", self.cfg.model),
            "noise": ov.get("noise", self.cfg.noise),
            "output_format": ov.get("output_format", self.cfg.output_format),
            "encoder_codec": ov.get("encoder_codec", self.cfg.encoder_codec),
            "crf": ov.get("crf", self.cfg.crf),
            "nvenc_cq": ov.get("nvenc_cq", self.cfg.nvenc_cq),
            "preset": ov.get("preset"),
        }

    def _build_reuse_config(self, entry: dict[str, Any]) -> reuse.ReuseConfig:
        vc = self._effective_video_config(entry)
        return reuse.ReuseConfig(
            strategy=vc["strategy"],
            strictness=vc["strictness"],
            slow_ratio=vc["slow_ratio"],
            block_mae_threshold=vc["block_mae_threshold"],
        )

    def _task_temp_root(self, entry_or_vid: dict[str, Any] | str) -> Path:
        if isinstance(entry_or_vid, dict):
            raw = entry_or_vid.get("temp_dir")
            if raw:
                return Path(str(raw)).expanduser().resolve()
            return self.storage.task_temp_root(str(entry_or_vid.get("video_id") or ""))
        return self.storage.task_temp_root(str(entry_or_vid))

    def _task_run_cfg(
        self,
        entry: dict[str, Any],
        base_cfg: config.AppConfig | None = None,
    ) -> config.AppConfig:
        src_cfg = base_cfg if base_cfg is not None else self.cfg
        data = src_cfg.to_dict()
        data["temp_dir"] = str(self._task_temp_root(entry))
        return config.AppConfig.from_dict(data)

    def _working_video_path(self, entry: dict[str, Any]) -> tuple[Path, bool]:
        raw_cfr = entry.get("cfr_path")
        if raw_cfr:
            cfr = Path(str(raw_cfr))
            if cfr.is_file():
                return cfr, True
        return Path(entry["source_path"]), False

    def _working_sha256(self, entry: dict[str, Any]) -> str:
        work_path, is_cfr = self._working_video_path(entry)
        if is_cfr:
            cached = entry.get("cfr_sha256")
            if cached:
                return str(cached)
            return fast_file_hash(work_path)
        return str(entry["source_sha256"])

    @staticmethod
    def _cfr_extra_paths(entry: dict[str, Any] | None) -> list[Path]:
        if not entry or not entry.get("cfr_path"):
            return []
        return [Path(str(entry["cfr_path"]))]

    def _inspect_analysis_ckpt(self, video_id: str) -> dict[str, Any] | None:
        summary = analyzer.inspect_analysis_checkpoint(self.storage.task_temp_dir(video_id))
        if summary is not None:
            return summary
        return analyzer.inspect_analysis_checkpoint(self.storage.task_dir(video_id))

    def _clear_analysis_ckpt_all(self, video_id: str) -> None:
        analyzer.clear_analysis_checkpoint(self.storage.task_temp_dir(video_id))
        analyzer.clear_analysis_checkpoint(self.storage.task_dir(video_id))

    def _find_exec_ckpt(self, video_id: str, *, workflow_mode: str | None = None) -> dict[str, Any] | None:
        summary = checkpoint.find_latest_checkpoint(
            self.storage.task_temp_dir(video_id), workflow_mode=workflow_mode
        )
        if summary is not None:
            return summary
        return checkpoint.find_latest_checkpoint(
            self.storage.task_dir(video_id), workflow_mode=workflow_mode
        )

    def _clear_task_checkpoints(self, video_id: str) -> None:
        for base in (self.storage.task_temp_dir(video_id), self.storage.task_dir(video_id)):
            ckpt_root = base / "exec_checkpoint"
            if ckpt_root.exists():
                shutil.rmtree(ckpt_root, ignore_errors=True)

    def _cleanup_task_temp(
        self,
        video_id: str,
        *,
        keep_thumbnail: bool = True,
        entry: dict[str, Any] | None = None,
    ) -> None:
        """清理指定任务的全部重型临时文件与中间产物（完成态默认保留队列缩略图）。"""
        if not keep_thumbnail:
            self.frame_images.invalidate_video(video_id)
        else:
            self.frame_images.release_video(video_id)
        self.cache_manager.evict_video(video_id)
        self.storage.delete_task_temp(
            video_id,
            keep_thumbnail=keep_thumbnail,
            extra_paths=self._cfr_extra_paths(entry),
        )
        if keep_thumbnail and entry is not None:
            for key in ("cfr_path", "cfr_sha256", "cfr_fps"):
                entry.pop(key, None)

    def _halt_queue_for_disk_space(
        self,
        failed_video_id: str,
        *,
        stage_label: str,
        stage_key: str,
        video_name: str,
        exc: BaseException,
        progress_saved: bool,
        wf_mode: str | None = None,
    ) -> None:
        """磁盘空间不足熔断：保留已提交断点、标记当前任务失败，并停止/暂停后续全部排队任务。"""
        if isinstance(exc, DiskSpaceError):
            disk_exc = exc
            if progress_saved:
                disk_exc.progress_saved = True
        else:
            disk_exc = DiskSpaceError(str(exc), progress_saved=progress_saved)
        reason_key, reason_params, reason = classify_user_error(disk_exc, stage=stage_label)
        detail = format_error_detail(disk_exc, stage=stage_label)

        paused_analyze_payloads: list[dict[str, Any]] = []
        paused_exec_payloads: list[dict[str, Any]] = []
        with self._lock:
            cur = self._entries.get(failed_video_id)
            if cur is not None:
                cur["status"] = "failed"
                cur["error"] = str(disk_exc)
                cur["error_reason"] = reason
                cur["error_reason_key"] = reason_key
                cur["error_reason_params"] = reason_params or None
                cur["error_stage"] = stage_label
                cur["error_stage_key"] = stage_key
                cur["error_detail"] = detail
                prog = dict(cur.get("progress") or {})
                prog.pop("yielding", None)
                if progress_saved:
                    prog["resumable"] = True
                cur["progress"] = prog

            for other_id, other in self._entries.items():
                if other_id == failed_video_id:
                    continue
                if other.get("status") == "queued_analyze":
                    self._analyze_preempt_ids.discard(other_id)
                    self._analyze_user_pause_ids.add(other_id)
                    ev = self._analyze_pause_events.get(other_id)
                    if ev is not None:
                        ev.set()
                    other["status"] = "paused_analyze"
                    oprog = dict(other.get("progress") or {})
                    oprog["phase"] = "paused_analyze"
                    oprog.pop("yielding", None)
                    other["progress"] = oprog
                    paused_analyze_payloads.append({"video_id": other_id, **self._checkpoint_fields(other)})
                elif other.get("status") == "queued_exec":
                    self._exec_preempt_ids.discard(other_id)
                    self._exec_user_pause_ids.add(other_id)
                    ev = self._exec_pause_events.get(other_id)
                    if ev is not None:
                        ev.set()
                    other["status"] = "paused"
                    oprog = dict(other.get("progress") or {})
                    oprog["stage"] = "paused"
                    oprog.pop("yielding", None)
                    other["progress"] = oprog
                    paused_exec_payloads.append({"video_id": other_id, **self._checkpoint_fields(other)})
            self._had_active_exec = False
            self._save_queue_locked()

        self._emit_event(
            "error",
            {
                "video_id": failed_video_id,
                "stage": stage_label,
                "error": str(disk_exc),
                "reason": reason,
                "disk_full": True,
                "progress_saved": progress_saved,
            },
        )
        for p in paused_analyze_payloads:
            self._emit_event("analysis_paused", p)
        for p in paused_exec_payloads:
            self._emit_event("video_paused", p)
        stopped_count = len(paused_analyze_payloads) + len(paused_exec_payloads)
        self._record_activity(
            "error",
            reason,
            stage=stage_label,
            stage_key=stage_key,
            video_id=failed_video_id,
            video_name=video_name,
            message_key="logs.msg.disk_full_halted_queue" if stopped_count > 0 else "logs.msg.exec_failed",
            message_params={"count": stopped_count} if stopped_count > 0 else None,
            reason=reason,
            reason_key=reason_key,
            reason_params=reason_params or None,
            detail=detail,
        )

    def _checkpoint_fields(self, entry: dict[str, Any]) -> dict[str, Any]:
        vid = entry["video_id"]
        status = entry.get("status")
        progress = entry.get("progress") or {}
        wf_mode = self._effective_video_config(entry)["workflow_mode"]
        if status == "completed":
            return {
                "committed_frames": entry["meta"]["frames"],
                "committed_gops": progress.get("committed_gops"),
                "resume_from_frame": None,
                "resumable": False,
                "active_transport": progress.get("active_transport"),
                "checkpoint_bytes": 0,
            }
        summary = (
            self._find_exec_ckpt(vid, workflow_mode=wf_mode)
            if status in {"paused", "confirmed", "queued", "analyzed", "cancelled", "failed", "queued_exec", "running"}
            else None
        )
        committed_frames = progress.get("committed_frames")
        if committed_frames is None and summary is not None:
            committed_frames = summary["committed_frames"]
        committed_gops = progress.get("committed_gops")
        if committed_gops is None and summary is not None:
            committed_gops = summary["committed_gops"]
        resume_from_frame = progress.get("resume_from_frame")
        if resume_from_frame is None and summary is not None:
            resume_from_frame = summary["resume_from_frame"]
        checkpoint_bytes = progress.get("checkpoint_bytes")
        if checkpoint_bytes is None and summary is not None:
            checkpoint_bytes = summary["checkpoint_bytes"]
        mode_ready = wf_mode == "direct_3stage" or bool(entry.get("confirmed"))
        exec_resumable = bool(
            summary is not None
            and mode_ready
            and status in {"paused", "queued_exec", "confirmed", "queued", "analyzed", "failed", "cancelled"}
        )
        a_summary = (
            self._inspect_analysis_ckpt(vid)
            if status in {"queued_analyze", "analyzing", "paused_analyze", "queued", "cancelled", "failed"}
            else None
        )
        analysis_committed = progress.get("analysis_committed_frames")
        if analysis_committed is None and a_summary is not None:
            analysis_committed = a_summary["committed_frames"]
        analysis_ckpt_bytes = progress.get("analysis_checkpoint_bytes")
        if analysis_ckpt_bytes is None and a_summary is not None:
            analysis_ckpt_bytes = a_summary["checkpoint_bytes"]
        analysis_resumable = bool(
            a_summary is not None and status in {"paused_analyze", "queued_analyze", "cancelled", "failed", "queued"}
        )
        paused_stage: str | None = None
        if status == "paused_analyze":
            paused_stage = "analyze"
        elif status == "paused":
            paused_stage = "execute"
        return {
            "committed_frames": committed_frames,
            "committed_gops": committed_gops,
            "resume_from_frame": resume_from_frame,
            "resumable": exec_resumable or analysis_resumable,
            "paused_stage": paused_stage,
            "analysis_committed_frames": analysis_committed,
            "analysis_resumable": analysis_resumable,
            "analysis_checkpoint_bytes": analysis_ckpt_bytes,
            "active_transport": progress.get("active_transport"),
            "checkpoint_bytes": checkpoint_bytes,
        }

    def _to_item_response(self, entry: dict[str, Any]) -> dict[str, Any]:
        meta = entry["meta"]
        vc = self._effective_video_config(entry)
        eff_scale = media.resolve_scale(meta["height"], vc["scale_mode"])
        analysis = entry.get("analysis_summary") or {}
        stats = analysis.get("stats") or {}
        progress = entry.get("progress") or {}
        reuse_rate = stats.get("reuse_rate")
        infer_frames = stats.get("infer_frames")
        reuse_frames = stats.get("reuse_frames")
        if reuse_rate is None and vc["workflow_mode"] == "direct_3stage":
            reuse_rate = progress.get("reuse_rate")
            if infer_frames is None and progress.get("infer_total") is not None:
                infer_frames = int(progress["infer_total"])
                if entry["status"] == "completed":
                    reuse_frames = meta["frames"] - infer_frames
        ckpt_fields = self._checkpoint_fields(entry)
        thumb_ready = bool(entry.get("thumb_ready", True))
        thumb_version = int(entry.get("thumb_version", 0))
        thumb_url = f"/api/videos/{entry['video_id']}/thumbnail"
        if thumb_version > 0:
            thumb_url = f"{thumb_url}?v={thumb_version}"
        return {
            "video_id": entry["video_id"],
            "name": entry["name"],
            "path": entry["source_path"],
            "media_type": self._entry_media_type(entry),
            "size_bytes": entry["size_bytes"],
            "width": meta["width"],
            "height": meta["height"],
            "fps": meta["fps"],
            "frames": meta["frames"],
            "duration_s": meta["duration_s"],
            "default_scale": meta["default_scale"],
            "effective_scale": eff_scale,
            "status": entry["status"],
            "confirmed": bool(entry.get("confirmed", False)),
            "revision": int(entry.get("revision", 0)),
            "workflow_mode": vc["workflow_mode"],
            "strategy": vc["strategy"],
            "strictness": vc["strictness"],
            "slow_ratio": vc["slow_ratio"],
            "reuse_rate": reuse_rate,
            "infer_frames": infer_frames,
            "reuse_frames": reuse_frames,
            "thumbnail_url": thumb_url,
            "thumb_ready": thumb_ready,
            "probed": bool(entry.get("probed", True)),
            "output_path": entry.get("output_path"),
            "error": entry.get("error"),
            **self._error_fields(entry),
            **ckpt_fields,
            "yielding": self._is_entry_yielding_locked(entry["video_id"]),
            "progress": entry.get("progress") or {},
            "config": vc,
        }

    @staticmethod
    def _media_meta_dict(source: media.Media) -> dict[str, Any]:
        return {
            "media_type": source.media_type,
            "width": source.size[0],
            "height": source.size[1],
            "fps": str(source.fps),
            "frames": source.frames,
            "duration_s": round(source.duration_s, 3),
            "default_scale": source.default_scale,
            "colors": source.colors,
            "sar": source.stream.get("sample_aspect_ratio"),
        }

    def _is_entry_probed(self, entry: dict[str, Any]) -> bool:
        return bool(entry.get("probed", True))

    def _get_media(self, entry: dict[str, Any]) -> media.Media:
        vid = entry["video_id"]
        vc = self._effective_video_config(entry)
        scale_override = None if vc["scale_mode"] == "auto" else int(vc["scale_mode"])
        work_path, _ = self._working_video_path(entry)
        cached = self._media_cache.get(vid)
        if cached is not None and cached.probed and cached.scale_override == scale_override:
            return cached
        source = media.inspect_source(work_path, scale_override=scale_override, cfg=self._task_run_cfg(entry))
        self._media_cache[vid] = source
        if not self._is_entry_probed(entry):
            entry["probed"] = True
            entry["meta"] = self._media_meta_dict(source)
            self.storage.save_meta(vid, entry)
        return source

    def _ensure_probed(
        self,
        video_id: str,
        *,
        emit_progress: bool = True,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        auto_convert_vfr: bool = True,
    ) -> media.Media:
        """确保视频已完成包级 CFR/帧索引深度探测；检出真实 VFR 时自动转为纯视频 CFR 中间文件。"""
        with self._lock:
            entry = self._entry_or_raise(video_id)
            vc = self._effective_video_config(entry)
            scale_override = None if vc["scale_mode"] == "auto" else int(vc["scale_mode"])
            is_probed = self._is_entry_probed(entry)
            cached = self._media_cache.get(video_id)
            if cached is not None and cached.probed and cached.scale_override == scale_override and is_probed:
                return cached
            orig_path = Path(entry["source_path"])
            work_path, is_cfr = self._working_video_path(entry)
            run_cfg = self._task_run_cfg(entry)
            video_name = entry.get("name") or video_id
            entry_status = entry.get("status")
            est_frames = int((entry.get("meta") or {}).get("frames") or 0)
            resp_probing: dict[str, Any] | None = None
            if not is_probed and emit_progress:
                prog = dict(entry.get("progress") or {})
                prog.update(
                    {
                        "stage": "probing",
                        "phase": "probing",
                        "done": 0,
                        "total": est_frames,
                    }
                )
                entry["progress"] = prog
                resp_probing = self._to_item_response(entry)

        if resp_probing is not None:
            self._emit_event("video_updated", resp_probing)
            self._record_activity(
                "info",
                "正在校验 CFR 与帧索引…",
                stage="媒体探测",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.probing_media",
            )

        try:
            source = media.inspect_source(work_path, scale_override=scale_override, cfg=run_cfg)
        except VfrMediaError:
            if not auto_convert_vfr or is_cfr:
                raise
            orig_info = media.describe(orig_path, cfg=run_cfg)
            orig_stream, _ = media.classify_video_streams(orig_info)
            target_fps, cfr_est_frames = media.probe_vfr_target_fps(
                orig_path, orig_info, orig_stream, cfg=run_cfg
            )
            cfr_target = self.storage.cfr_video_path(video_id)
            cfr_target.parent.mkdir(parents=True, exist_ok=True)
            self._record_activity(
                "info",
                f"检测到可变帧率，正在转为恒定帧率（目标 {float(target_fps):.3g} fps）…",
                stage="帧率转换",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.cfr_convert_started",
                message_params={"fps": f"{float(target_fps):.3g}"},
            )

            def _on_cfr_progress(prog_payload: dict[str, Any]) -> None:
                live = dict(prog_payload)
                with self._lock:
                    cur_e = self._entries.get(video_id)
                    if cur_e is not None:
                        cur_e["progress"] = live
                        cur_status = cur_e.get("status")
                    else:
                        cur_status = entry_status
                ev_name = "analysis_progress" if cur_status == "analyzing" else "execution_progress"
                self._emit_event(ev_name, {"video_id": video_id, **live})

            def _cfr_disk_check() -> None:
                reserve_bytes = int(run_cfg.reserve_gib * (1024**3))
                ensure_disk_space(
                    cfr_target.parent,
                    0,
                    reserve_bytes,
                    safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
                    label="帧率转换临时目录",
                )

            try:
                media.convert_vfr_to_cfr(
                    orig_path,
                    cfr_target,
                    stream=orig_stream,
                    target_fps=target_fps,
                    estimated_frames=cfr_est_frames,
                    cfg=run_cfg,
                    on_progress=_on_cfr_progress if emit_progress else None,
                    cancel_event=cancel_event,
                    pause_event=pause_event,
                    disk_check=_cfr_disk_check,
                )
            except (CancelledError, PausedError):
                raise
            except DiskSpaceError as exc:
                exc.progress_saved = False
                if not hasattr(exc, "stage"):
                    setattr(exc, "stage", "帧率转换")
                raise
            except Exception as exc:
                if not hasattr(exc, "stage"):
                    try:
                        setattr(exc, "stage", "帧率转换")
                    except Exception:
                        pass
                raise

            cfr_sha = fast_file_hash(cfr_target)
            source = media.inspect_source(cfr_target, scale_override=scale_override, cfg=run_cfg)
            with self._lock:
                cur_e = self._entries.get(video_id)
                if cur_e is not None:
                    cur_e["cfr_path"] = str(cfr_target)
                    cur_e["cfr_sha256"] = cfr_sha
                    cur_e["cfr_fps"] = str(target_fps)
                    self.storage.save_meta(video_id, cur_e)
                    self._save_queue_locked()
            self._record_activity(
                "info",
                f"帧率转换完成（{source.frames} 帧 · {float(source.fps):.3g} fps）",
                kind="success",
                stage="帧率转换",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.cfr_convert_completed",
                message_params={"frames": int(source.frames), "fps": f"{float(source.fps):.3g}"},
            )
        except Exception as exc:
            if not hasattr(exc, "stage"):
                try:
                    setattr(exc, "stage", "媒体探测")
                except Exception:
                    pass
            raise

        with self._lock:
            cur = self._entries.get(video_id)
            if cur is not None:
                cur["probed"] = True
                cur["meta"] = self._media_meta_dict(source)
                prog = dict(cur.get("progress") or {})
                if prog.get("stage") in {"probing", "converting_cfr"}:
                    prog.pop("stage", None)
                if prog.get("phase") in {"probing", "converting_cfr"}:
                    prog.pop("phase", None)
                cur["progress"] = prog
                self._media_cache[video_id] = source
                self.storage.save_meta(video_id, cur)
                self._save_queue_locked()
                resp_done = self._to_item_response(cur)
            else:
                resp_done = None

        if resp_done is not None and not is_probed:
            self._emit_event("video_updated", resp_done)
        return source

    def _generate_thumbnail_async(self, video_id: str, path: Path, source: media.Media) -> None:
        """后台异步生成缩略图，完成后通过 SSE video_updated 刷新前端卡片封面。"""
        try:
            thumb_path = self.storage.thumbnail_path(video_id)
            media.generate_thumbnail(path, source, thumb_path, width=240, cfg=self.cfg)
        except Exception as exc:
            LOG.warning("异步生成缩略图失败（%s）：%s", video_id, exc)
            return
        resp: dict[str, Any] | None = None
        with self._lock:
            cur = self._entries.get(video_id)
            if cur is None:
                return
            cur["thumb_ready"] = True
            cur["thumb_version"] = int(cur.get("thumb_version", 0)) + 1
            self.storage.save_meta(video_id, cur)
            self._save_queue_locked()
            resp = self._to_item_response(cur)
        self._emit_event("video_updated", resp)

    def list_videos(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._to_item_response(entry) for entry in self._entries.values()]

    def get_video(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            return self._to_item_response(self._entry_or_raise(video_id))

    def _build_validated_overrides(
        self,
        raw_overrides: dict[str, Any] | None,
        *,
        media_type: str = "video",
        allow_image_formats: bool = False,
    ) -> dict[str, Any]:
        if not raw_overrides:
            return {}
        clean: dict[str, Any] = {k: v for k, v in raw_overrides.items() if v is not None}
        if not clean:
            return {}
        wf_mode = clean.get("workflow_mode", self.cfg.workflow_mode)
        if wf_mode not in {"two_stage", "direct_3stage"}:
            raise ValueError(f"workflow_mode 必须为 two_stage 或 direct_3stage，收到：{wf_mode!r}")
        scale_mode = clean.get("scale_mode", self.cfg.scale_mode)
        if scale_mode not in {"auto", "2", "3", "4"}:
            raise ValueError(f"scale_mode 必须为 auto/2/3/4，收到：{scale_mode!r}")
        model = clean.get("model", self.cfg.model)
        if not config.is_valid_model_id(model):
            raise ValueError(f"不支持或非法的模型标识：{model!r}")
        model = str(model).strip()
        if "model" in clean:
            discovered = discover_models(self.cfg.resolved_models_dir())
            allowed_models = set(discovered.keys()) if discovered else set(config.KNOWN_BUILTIN_MODELS)
            if model not in allowed_models:
                raise ValueError(f"不支持或未安装的模型：{model}")
            clean["model"] = model
        noise = clean.get("noise", self.cfg.noise)
        if not -1 <= int(noise) <= 3:
            raise ValueError("noise 必须位于 -1..3")
        if media_type == "image":
            img_fmt = str(clean.get("output_format") or config.DEFAULT_IMAGE_OUTPUT_FORMAT).strip().lower().lstrip(".")
            if img_fmt in config.SUPPORTED_OUTPUT_FORMATS:
                img_fmt = config.DEFAULT_IMAGE_OUTPUT_FORMAT
            if img_fmt not in config.SUPPORTED_IMAGE_OUTPUT_FORMATS:
                raise ValueError(f"不支持的输出图片格式：{img_fmt}")
            return {
                "model": model,
                "scale_mode": scale_mode,
                "noise": int(noise),
                "output_format": img_fmt,
                "strategy": "off",
                "workflow_mode": "direct_3stage",
            }
        output_format = clean.get("output_format", self.cfg.output_format)
        if isinstance(output_format, str):
            output_format = output_format.strip().lower().lstrip(".")
        allowed_formats = (
            set(config.SUPPORTED_OUTPUT_FORMATS) | set(config.SUPPORTED_IMAGE_OUTPUT_FORMATS)
            if allow_image_formats
            else set(config.SUPPORTED_OUTPUT_FORMATS)
        )
        if output_format not in allowed_formats:
            raise ValueError(f"不支持的输出视频格式：{output_format}")
        if "output_format" in clean:
            clean["output_format"] = output_format
        codec = clean.get("encoder_codec", self.cfg.encoder_codec)
        if codec not in {"libx264", "h264_nvenc"}:
            raise ValueError(f"不支持的编码器：{codec}")
        rc = reuse.ReuseConfig(
            strategy=clean.get("strategy", self.cfg.strategy),
            strictness=clean.get("strictness", self.cfg.strictness),
            slow_ratio=clean.get("slow_ratio", self.cfg.slow_ratio),
            block_mae_threshold=clean.get("block_mae_threshold"),
        )
        if "strategy" in clean:
            clean["strategy"] = rc.strategy
        return clean

    def probe_videos(self, raw_paths: list[str]) -> dict[str, Any]:
        """批量轻量探测待添加视频的容器/流级元数据（不做包级扫描或抽帧）。"""
        items: list[dict[str, Any]] = []
        for raw in raw_paths:
            fallback_name = Path(raw).name or raw
            try:
                p = normalize_local_path(raw)
            except MediaError as exc:
                items.append({
                    "path": raw,
                    "name": fallback_name,
                    "ok": False,
                    "is_dir": False,
                    "error": str(exc),
                })
                continue
            if p.is_dir():
                items.append({
                    "path": raw,
                    "name": p.name or fallback_name,
                    "ok": True,
                    "is_dir": True,
                })
                continue
            if not p.is_file():
                items.append({
                    "path": raw,
                    "name": p.name or fallback_name,
                    "ok": False,
                    "is_dir": False,
                    "error": "路径不存在",
                })
                continue
            if p.suffix.lower() not in config.SUPPORTED_MEDIA_EXTENSIONS:
                items.append({
                    "path": raw,
                    "name": p.name or fallback_name,
                    "ok": False,
                    "is_dir": False,
                    "media_type": "video",
                    "error": f"不支持的文件扩展名：{p.suffix}",
                })
                continue
            try:
                if is_image_path(p):
                    source = media.inspect_image(p)
                    items.append({
                        "path": raw,
                        "name": p.name,
                        "ok": True,
                        "is_dir": False,
                        "media_type": "image",
                        "duration": None,
                        "fps": None,
                        "width": int(source.size[0]),
                        "height": int(source.size[1]),
                        "default_scale": int(source.default_scale),
                    })
                else:
                    source = media.inspect_source_light(p, cfg=self.cfg)
                    dur = round(source.duration_s, 3) if source.duration_s > 0 else None
                    items.append({
                        "path": raw,
                        "name": p.name,
                        "ok": True,
                        "is_dir": False,
                        "media_type": "video",
                        "duration": dur,
                        "fps": str(source.fps) if source.fps > 0 else None,
                        "width": int(source.size[0]),
                        "height": int(source.size[1]),
                        "default_scale": int(source.default_scale),
                    })
            except Exception as exc:
                items.append({
                    "path": raw,
                    "name": p.name,
                    "ok": False,
                    "is_dir": False,
                    "media_type": "image" if is_image_path(p) else "video",
                    "error": str(exc) or exc.__class__.__name__,
                })
        return {"items": items}

    def add_videos(
        self,
        raw_paths: list[str],
        *,
        recursive: bool = False,
        overrides: dict[str, Any] | None = None,
        per_path_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        validated_overrides = self._build_validated_overrides(overrides, allow_image_formats=True)
        validated_per_path: dict[str, dict[str, Any]] = {}
        if per_path_overrides:
            for key, raw_ov in per_path_overrides.items():
                if not key or raw_ov is None:
                    continue
                target_type = "image" if is_image_path(key) else "video"
                ov = self._build_validated_overrides(
                    raw_ov,
                    media_type=target_type,
                    allow_image_formats=(target_type == "image"),
                )
                if not ov:
                    continue
                norm_key = os.path.normcase(os.path.normpath(key))
                validated_per_path[norm_key] = ov
                try:
                    resolved_key = os.path.normcase(os.path.normpath(str(normalize_local_path(key))))
                    validated_per_path[resolved_key] = ov
                except MediaError:
                    pass

        discovered: list[tuple[Path, dict[str, Any]]] = []
        skipped: list[dict[str, str]] = []
        for raw in raw_paths:
            try:
                p = normalize_local_path(raw)
            except MediaError as exc:
                skipped.append({"path": raw, "reason": str(exc)})
                continue
            item_ov = (
                validated_per_path.get(os.path.normcase(os.path.normpath(str(p))))
                or validated_per_path.get(os.path.normcase(os.path.normpath(raw)))
                or validated_overrides
            )
            if p.is_dir():
                files = list_supported_media(p, recursive=recursive)
                if not files:
                    skipped.append({"path": str(p), "reason": "目录中未找到受支持的视频或图片文件"})
                discovered.extend((f, item_ov) for f in files)
            elif p.is_file():
                if p.suffix.lower() not in config.SUPPORTED_MEDIA_EXTENSIONS:
                    skipped.append({"path": str(p), "reason": f"不支持的文件扩展名：{p.suffix}"})
                else:
                    discovered.append((p, item_ov))
            else:
                skipped.append({"path": str(p), "reason": "路径不存在"})

        added: list[dict[str, Any]] = []
        for path, raw_item_overrides in discovered:
            try:
                item_is_image = is_image_path(path)
                item_media_type = "image" if item_is_image else "video"
                item_overrides = self._build_validated_overrides(raw_item_overrides, media_type=item_media_type)
                src_hash = fast_file_hash(path)
                vid = identity({"path": str(path), "sha256": src_hash})[:16]
                with self._lock:
                    if vid in self._entries:
                        added.append(self._to_item_response(self._entries[vid]))
                        continue
                scale_override = None
                if item_overrides.get("scale_mode") in {"2", "3", "4"}:
                    scale_override = int(item_overrides["scale_mode"])
                if item_is_image:
                    source = media.inspect_image(path, scale_override=scale_override)
                else:
                    source = media.inspect_source_light(path, scale_override=scale_override, cfg=self.cfg)
                self.storage.ensure_task_dir(vid)
                bound_temp_dir = str(self.cfg.temp_path)
                self.storage.bind_task_temp_dir(vid, bound_temp_dir)
                thumb_path = self.storage.thumbnail_path(vid)
                thumb_ready = thumb_path.is_file()
                entry = {
                    "video_id": vid,
                    "name": path.name,
                    "media_type": item_media_type,
                    "source_path": str(path),
                    "source_sha256": src_hash,
                    "temp_dir": bound_temp_dir,
                    "size_bytes": path.stat().st_size,
                    "probed": item_is_image,
                    "thumb_ready": thumb_ready,
                    "thumb_version": 1 if thumb_ready else 0,
                    "meta": self._media_meta_dict(source),
                    "overrides": dict(item_overrides),
                    "status": "queued",
                    "confirmed": False,
                    "revision": 0,
                    "analysis_summary": None,
                    "output_path": None,
                    "error": None,
                    "progress": {},
                }
                self.storage.save_meta(vid, entry)
                with self._lock:
                    self._entries[vid] = entry
                    self._save_queue_locked()
                    resp = self._to_item_response(entry)
                added.append(resp)
                self._emit_event("video_added", resp)
                if not thumb_ready:
                    threading.Thread(
                        target=self._generate_thumbnail_async,
                        args=(vid, path, source),
                        daemon=True,
                        name=f"thumb-{vid}",
                    ).start()
            except Exception as exc:
                skipped.append({"path": str(path), "reason": str(exc)})
        if added:
            with self._lock:
                cancelled_ac = self._cancel_after_complete_locked("new_task_added")
            if cancelled_ac is not None:
                self._emit_event("after_complete_cancelled", cancelled_ac)
            img_count = sum(1 for item in added if item.get("media_type") == "image")
            vid_count = len(added) - img_count
            if len(added) == 1:
                unit = "图片" if img_count == 1 else "视频"
                self._record_activity(
                    "info",
                    f"已添加 1 个{unit}到队列",
                    stage="入队",
                    video_id=added[0]["video_id"],
                    video_name=added[0]["name"],
                    message_key="logs.msg.added_one_image" if img_count == 1 else "logs.msg.added_one_video",
                )
            elif img_count == len(added):
                self._record_activity(
                    "info",
                    f"已添加 {len(added)} 张图片到队列",
                    stage="入队",
                    message_key="logs.msg.added_images",
                    message_params={"count": len(added)},
                )
            elif vid_count == len(added):
                self._record_activity(
                    "info",
                    f"已添加 {len(added)} 个视频到队列",
                    stage="入队",
                    message_key="logs.msg.added_videos",
                    message_params={"count": len(added)},
                )
            else:
                self._record_activity(
                    "info",
                    f"已添加 {vid_count} 个视频、{img_count} 张图片到队列",
                    stage="入队",
                    message_key="logs.msg.added_mixed",
                    message_params={"videos": vid_count, "images": img_count},
                )
        for sk in skipped:
            sk_name = Path(sk["path"]).name or sk["path"]
            sk_reason_key, sk_reason_params, sk_reason = classify_user_error(sk["reason"], stage="入队")
            self._record_activity(
                "warn",
                f"入队跳过：{sk_name}",
                stage="入队",
                video_name=sk_name,
                message_key="logs.msg.enqueue_skipped",
                message_params={"name": sk_name},
                reason=sk_reason,
                reason_key=sk_reason_key,
                reason_params=sk_reason_params or None,
                detail=format_error_detail(sk["reason"], stage="入队") if sk_reason != sk["reason"] else None,
            )
        return {"added": added, "skipped": skipped}

    def remove_video(self, video_id: str) -> None:
        wait_events: list[threading.Event] = []
        with self._lock:
            entry = self._entry_or_raise(video_id)
            status = entry.get("status")
            removed_name = entry.get("name") or video_id
            self._cancel_recalc_locked(video_id)
            self._analyze_preempt_ids.discard(video_id)
            self._analyze_user_pause_ids.discard(video_id)
            if video_id in self._analyze_cancel_events:
                self._analyze_discard_checkpoint[video_id] = True
                self._analyze_cancel_events[video_id].set()
                if status == "analyzing":
                    done_ev = self._analyze_done_events.get(video_id)
                    if done_ev is not None:
                        wait_events.append(done_ev)
            self._exec_preempt_ids.discard(video_id)
            self._exec_user_pause_ids.discard(video_id)
            if video_id in self._exec_cancel_events:
                self._exec_discard_checkpoint[video_id] = True
                self._exec_cancel_events[video_id].set()
                if status == "running":
                    done_ev = self._exec_done_events.get(video_id)
                    if done_ev is not None:
                        wait_events.append(done_ev)
            self._entries.pop(video_id, None)
            self._media_cache.pop(video_id, None)
            self._save_queue_locked()
            self._analyze_cond.notify_all()
            self._exec_cond.notify_all()
        for done_ev in wait_events:
            done_ev.wait(timeout=5.0)
        self._cleanup_task_temp(video_id, keep_thumbnail=False, entry=entry)
        self._emit_event("video_removed", {"video_id": video_id})
        self._sync_sleep_inhibition()
        self._record_activity(
            "info",
            "已从队列移除任务（未删原片与成片）",
            stage="入队",
            video_id=video_id,
            video_name=removed_name,
            message_key="logs.msg.removed_from_queue",
        )

    def update_video_config(self, video_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("任务正在执行第二阶段，无法修改参数")
            if entry["status"] in {"analyzing", "queued_analyze"}:
                raise ConflictError("任务正在预分析中，请先暂停或取消后再修改参数")
            prev_vc = self._effective_video_config(entry)
            is_image = self._entry_media_type(entry) == "image"
            if is_image:
                merged_raw = dict(entry.get("overrides") or {})
                for k, v in patch.items():
                    if v is not None:
                        merged_raw[k] = v
                validated = self._build_validated_overrides(merged_raw, media_type="image")
                entry["overrides"] = validated
                if entry["status"] == "completed":
                    entry["confirmed"] = False
                    entry["status"] = "queued"
                    entry["output_path"] = None
                    entry["error"] = None
                    entry["error_reason"] = None
                    entry["error_stage"] = None
                    entry["error_detail"] = None
                    entry["progress"] = {}
                elif entry["status"] == "paused":
                    entry["status"] = "queued"
                    entry["progress"] = {}
                video_name = entry.get("name") or video_id
                self._save_queue_locked()
                resp = self._to_item_response(entry)
                self._emit_event("video_updated", resp)
                self._record_activity(
                    "info",
                    "已修改图片模型预设",
                    stage="预设",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.image_preset_updated",
                )
                return resp
            prev_reuse_spec = self._build_reuse_config(entry).spec_dict()
            overrides = dict(entry.get("overrides") or {})
            explicit_keys = {
                "block_mae_threshold",
            }
            for k, v in patch.items():
                if v is not None:
                    if k == "strategy":
                        overrides[k] = reuse.normalize_strategy(v)
                    else:
                        overrides[k] = v
            if patch.get("strictness") is not None and not any(patch.get(k) is not None for k in explicit_keys):
                # 传入新的 strictness 滑条值时，清除旧显式阈值覆盖
                for k in explicit_keys:
                    overrides.pop(k, None)
            entry["overrides"] = overrides
            # 校验配置合法性
            wf_mode = self._effective_video_config(entry)["workflow_mode"]
            if wf_mode not in {"two_stage", "direct_3stage"}:
                raise ValueError(f"workflow_mode 必须为 two_stage 或 direct_3stage，收到：{wf_mode!r}")
            new_reuse_spec = self._build_reuse_config(entry).spec_dict()
            invalidated_analyze_ckpt = False
            unlocked_confirmed = False
            invalidated_exec_ckpt = False
            if (new_reuse_spec != prev_reuse_spec or wf_mode != prev_vc["workflow_mode"]) and (
                entry["status"] == "paused_analyze"
                or self._inspect_analysis_ckpt(video_id) is not None
            ):
                self._clear_analysis_ckpt_all(video_id)
                invalidated_analyze_ckpt = True
                if entry["status"] == "paused_analyze":
                    entry["status"] = "queued"
                    prog = dict(entry.get("progress") or {})
                    prog.update(
                        {
                            "phase": "queued",
                            "analysis_committed_frames": 0,
                            "analysis_resumable": False,
                            "analysis_checkpoint_bytes": 0,
                        }
                    )
                    entry["progress"] = prog
            if entry.get("confirmed"):
                entry["confirmed"] = False
                unlocked_confirmed = True
                self.storage.invalidate_plan(video_id)
                if entry["status"] == "confirmed":
                    entry["status"] = "analyzed" if self.storage.load_analysis(video_id) else "queued"
            if entry["status"] == "completed":
                entry["confirmed"] = False
                self.storage.invalidate_plan(video_id)
                entry["status"] = "queued"
                entry["output_path"] = None
                entry["error"] = None
                entry["error_reason"] = None
                entry["error_stage"] = None
                entry["error_detail"] = None
                entry["progress"] = {}
                if new_reuse_spec != prev_reuse_spec:
                    entry["analysis_summary"] = None
            elif (
                entry["status"] == "paused"
                and (
                    new_reuse_spec != prev_reuse_spec
                    or wf_mode != prev_vc["workflow_mode"]
                    or self._effective_video_config(entry)["scale_mode"] != prev_vc["scale_mode"]
                    or self._effective_video_config(entry)["model"] != prev_vc["model"]
                    or self._effective_video_config(entry)["noise"] != prev_vc["noise"]
                    or self._effective_video_config(entry)["encoder_codec"] != prev_vc["encoder_codec"]
                )
            ):
                # 关键参数变动可能使既有检查点 run_key 失效，仅清理状态标识以便重新运行（绝不删原片与成片）
                invalidated_exec_ckpt = True
                entry["status"] = "queued" if wf_mode == "direct_3stage" else (
                    "analyzed" if self.storage.load_analysis(video_id) and new_reuse_spec == prev_reuse_spec else "queued"
                )
                entry["progress"] = {}
            video_name = entry.get("name") or video_id
            self._save_queue_locked()
            resp = self._to_item_response(entry)
        self._emit_event("video_updated", resp)
        notes: list[str] = []
        if unlocked_confirmed:
            notes.append("已解除确认锁定")
        has_reset = bool(invalidated_analyze_ckpt or invalidated_exec_ckpt)
        if has_reset:
            notes.append("原断点已失效")
        suffix = f"（{'，'.join(notes)}）" if notes else ""
        if unlocked_confirmed and has_reset:
            preset_msg_key = "logs.msg.preset_updated_unlocked_and_reset"
        elif unlocked_confirmed:
            preset_msg_key = "logs.msg.preset_updated_unlocked"
        elif has_reset:
            preset_msg_key = "logs.msg.preset_updated_progress_reset"
        else:
            preset_msg_key = "logs.msg.preset_updated"
        self._record_activity(
            "warn" if notes else "info",
            f"已修改任务预设{suffix}",
            stage="预设",
            video_id=video_id,
            video_name=video_name,
            message_key=preset_msg_key,
        )
        return resp

    def _cancel_recalc_locked(self, video_id: str) -> None:
        token = self._recalc_tokens.get(video_id)
        if token is not None:
            token[1].set()

    def _new_recalc_token(self, video_id: str, requested_revision: int | None = None) -> tuple[int, threading.Event]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            self._cancel_recalc_locked(video_id)
            rev = max(int(entry.get("revision", 0)) + 1, requested_revision or 0)
            entry["revision"] = rev
            ev = threading.Event()
            self._recalc_tokens[video_id] = (rev, ev)
            return rev, ev

    def _eligible_for_batch_analyze(self, entry: dict[str, Any]) -> bool:
        if self._entry_media_type(entry) == "image":
            return False
        vc = self._effective_video_config(entry)
        return (
            vc["workflow_mode"] == "two_stage"
            and vc["strategy"] != "off"
            and not entry.get("confirmed")
            and entry["status"] in {"queued", "paused_analyze", "cancelled", "failed"}
        )

    def _ensure_analyze_worker(self) -> None:
        if not self._analyze_worker_started and not self._shutdown_requested:
            self._analyze_worker_started = True
            threading.Thread(target=self._analyze_loop, daemon=True, name="stage1-analyze-worker").start()

    def _pick_and_claim_analyze_locked(self) -> tuple[str, dict[str, Any]] | None:
        for vid in list(self._entries.keys()):
            entry = self._entries.get(vid)
            if entry is None or entry.get("status") != "queued_analyze":
                continue
            cancel_ev = self._analyze_cancel_events.get(vid)
            pause_ev = self._analyze_pause_events.get(vid)
            done_ev = self._analyze_done_events.get(vid)
            if cancel_ev is not None and cancel_ev.is_set():
                discard = self._analyze_discard_checkpoint.get(vid, True)
                if discard:
                    self._clear_analysis_ckpt_all(vid)
                entry["status"] = "cancelled"
                self._save_queue_locked()
                self._analyze_cancel_events.pop(vid, None)
                self._analyze_pause_events.pop(vid, None)
                self._analyze_discard_checkpoint.pop(vid, None)
                self._analyze_done_events.pop(vid, None)
                self._analyze_preempt_ids.discard(vid)
                self._analyze_user_pause_ids.discard(vid)
                if done_ev is not None:
                    done_ev.set()
                continue
            if pause_ev is not None and pause_ev.is_set():
                entry["status"] = "paused_analyze"
                self._save_queue_locked()
                self._analyze_cancel_events.pop(vid, None)
                self._analyze_pause_events.pop(vid, None)
                self._analyze_discard_checkpoint.pop(vid, None)
                self._analyze_done_events.pop(vid, None)
                self._analyze_preempt_ids.discard(vid)
                self._analyze_user_pause_ids.discard(vid)
                if done_ev is not None:
                    done_ev.set()
                continue
            rev = int(entry.get("revision", 0)) + 1
            entry["revision"] = rev
            entry["status"] = "analyzing"
            entry["error"] = None
            entry["confirmed"] = False
            self._analyze_preempt_ids.discard(vid)
            self._analyze_user_pause_ids.discard(vid)
            prog = dict(entry.get("progress") or {})
            prog.pop("yielding", None)
            entry["progress"] = prog
            self.storage.invalidate_plan(vid)
            self._save_queue_locked()
            a_ckpt_before = self._inspect_analysis_ckpt(vid)
            ctx = {
                "rev": rev,
                "cancel_ev": cancel_ev,
                "pause_ev": pause_ev,
                "done_ev": done_ev,
                "source_path": Path(entry["source_path"]),
                "source_sha256": entry["source_sha256"],
                "reuse_cfg": self._build_reuse_config(entry),
                "video_name": entry.get("name") or vid,
                "resumed_from": a_ckpt_before["committed_frames"] if a_ckpt_before else 0,
            }
            return vid, ctx
        return None

    def _analyze_loop(self) -> None:
        try:
            while True:
                with self._analyze_cond:
                    while True:
                        if self._shutdown_requested:
                            return
                        claimed = self._pick_and_claim_analyze_locked()
                        if claimed is not None:
                            break
                        self._analyze_cond.wait(timeout=0.5)
                video_id, ctx = claimed
                try:
                    self._run_analyze_one(video_id, claimed_ctx=ctx)
                except Exception:
                    LOG.exception("预分析队列任务异常：%s", video_id)
        finally:
            with self._lock:
                self._analyze_worker_started = False

    def _run_analyze_one(self, video_id: str, *, claimed_ctx: dict[str, Any] | None = None) -> None:
        done_ev: threading.Event | None = None
        requeued = False
        if claimed_ctx is not None:
            rev = claimed_ctx["rev"]
            cancel_ev = claimed_ctx["cancel_ev"]
            pause_ev = claimed_ctx["pause_ev"]
            done_ev = claimed_ctx["done_ev"]
            source_path = claimed_ctx["source_path"]
            source_sha256 = claimed_ctx["source_sha256"]
            reuse_cfg = claimed_ctx["reuse_cfg"]
            video_name = claimed_ctx["video_name"]
            resumed_from = claimed_ctx["resumed_from"]
        else:
            with self._lock:
                entry = self._entries.get(video_id)
                if entry is None:
                    done_ev = self._analyze_done_events.pop(video_id, None)
                    self._analyze_cancel_events.pop(video_id, None)
                    self._analyze_pause_events.pop(video_id, None)
                    self._analyze_discard_checkpoint.pop(video_id, None)
                    self._analyze_preempt_ids.discard(video_id)
                    self._analyze_user_pause_ids.discard(video_id)
                    if done_ev is not None:
                        done_ev.set()
                    return
                if entry["status"] != "queued_analyze":
                    if entry["status"] != "analyzing":
                        done_ev = self._analyze_done_events.pop(video_id, None)
                        self._analyze_cancel_events.pop(video_id, None)
                        self._analyze_pause_events.pop(video_id, None)
                        self._analyze_discard_checkpoint.pop(video_id, None)
                        self._analyze_preempt_ids.discard(video_id)
                        self._analyze_user_pause_ids.discard(video_id)
                        if done_ev is not None:
                            done_ev.set()
                    return
                cancel_ev = self._analyze_cancel_events.get(video_id)
                pause_ev = self._analyze_pause_events.get(video_id)
                done_ev = self._analyze_done_events.get(video_id)
                if cancel_ev is not None and cancel_ev.is_set():
                    discard = self._analyze_discard_checkpoint.get(video_id, True)
                    if discard:
                        self._clear_analysis_ckpt_all(video_id)
                    entry["status"] = "cancelled"
                    self._save_queue_locked()
                    self._analyze_cancel_events.pop(video_id, None)
                    self._analyze_pause_events.pop(video_id, None)
                    self._analyze_discard_checkpoint.pop(video_id, None)
                    self._analyze_done_events.pop(video_id, None)
                    self._analyze_preempt_ids.discard(video_id)
                    self._analyze_user_pause_ids.discard(video_id)
                    if done_ev is not None:
                        done_ev.set()
                    return
                if pause_ev is not None and pause_ev.is_set():
                    entry["status"] = "paused_analyze"
                    self._save_queue_locked()
                    self._analyze_cancel_events.pop(video_id, None)
                    self._analyze_pause_events.pop(video_id, None)
                    self._analyze_discard_checkpoint.pop(video_id, None)
                    self._analyze_done_events.pop(video_id, None)
                    self._analyze_preempt_ids.discard(video_id)
                    self._analyze_user_pause_ids.discard(video_id)
                    if done_ev is not None:
                        done_ev.set()
                    return
                rev = int(entry.get("revision", 0)) + 1
                entry["revision"] = rev
                entry["status"] = "analyzing"
                entry["error"] = None
                entry["confirmed"] = False
                self._analyze_preempt_ids.discard(video_id)
                self._analyze_user_pause_ids.discard(video_id)
                self.storage.invalidate_plan(video_id)
                self._save_queue_locked()
                source_path = Path(entry["source_path"])
                source_sha256 = entry["source_sha256"]
                reuse_cfg = self._build_reuse_config(entry)
                video_name = entry.get("name") or video_id
                a_ckpt_before = self._inspect_analysis_ckpt(video_id)
                resumed_from = a_ckpt_before["committed_frames"] if a_ckpt_before else 0

        analyze_started_at = time.monotonic()
        self._sync_sleep_inhibition()
        self._emit_event("analysis_started", {"video_id": video_id, "revision": rev})
        mae_rate = RateEstimator(window_s=4.0, min_elapsed_s=0.25)
        try:
            source = self._ensure_probed(
                video_id,
                cancel_event=cancel_ev,
                pause_event=pause_ev,
            )
            with self._lock:
                cur_entry = self._entries.get(video_id)
                if cur_entry is not None:
                    work_path, _ = self._working_video_path(cur_entry)
                    work_sha = self._working_sha256(cur_entry)
                    run_cfg = self._task_run_cfg(cur_entry)
                else:
                    work_path = source_path
                    work_sha = source_sha256
                    run_cfg = self.cfg
            if resumed_from > 0:
                self._record_activity(
                    "info",
                    f"从断点续扫预分析（已存 {resumed_from} / {source.frames} 帧）",
                    stage="预分析",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.analyze_resumed",
                    message_params={"done": int(resumed_from), "total": int(source.frames)},
                )
            else:
                self._record_activity(
                    "info",
                    f"开始预分析（{source.frames} 帧，策略 {reuse_cfg.strategy}）",
                    stage="预分析",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.analyze_started",
                    message_params={"total": int(source.frames), "strategy": str(reuse_cfg.strategy)},
                )
            def _on_prog(done: int, total: int) -> None:
                a_sum = self._inspect_analysis_ckpt(video_id)
                committed = a_sum["committed_frames"] if a_sum else None
                ckpt_bytes = a_sum["checkpoint_bytes"] if a_sum else None
                fps_val = mae_rate.update(done)
                eta_val = mae_rate.eta(total - done, fps_val)
                prog_payload = {
                    "stage": "analyzing",
                    "phase": "analyzing",
                    "done": done,
                    "total": total,
                    "decode_fps": fps_val,
                    "mae_fps": fps_val,
                    "eta_s": eta_val,
                    "analysis_committed_frames": committed,
                    "analysis_resumable": committed is not None,
                    "analysis_checkpoint_bytes": ckpt_bytes,
                }
                with self._lock:
                    is_yielding = video_id in self._analyze_preempt_ids
                    if is_yielding:
                        prog_payload["yielding"] = True
                    if video_id in self._entries:
                        self._entries[video_id]["progress"] = prog_payload
                self._emit_event(
                    "analysis_progress",
                    {
                        "video_id": video_id,
                        "revision": rev,
                        **prog_payload,
                    },
                )

            summary = analyzer.analyze_video(
                video_id=video_id,
                source_path=work_path,
                source_sha256=work_sha,
                source=source,
                reuse_cfg=reuse_cfg,
                storage=self.storage,
                cache_manager=self.cache_manager,
                cfg=run_cfg,
                revision=rev,
                on_progress=_on_prog,
                cancel_event=cancel_ev,
                pause_event=pause_ev,
            )
            with self._lock:
                cur = self._entries.get(video_id)
                if cur is not None and cur.get("revision") == rev:
                    cur["status"] = "analyzed"
                    cur["analysis_summary"] = summary
                    cur["progress"] = {
                        "phase": "analyzed",
                        "done": source.frames,
                        "total": source.frames,
                        "analysis_committed_frames": 0,
                        "analysis_resumable": False,
                        "analysis_checkpoint_bytes": 0,
                    }
                    self._save_queue_locked()
            self._emit_event(
                "analysis_completed",
                {"video_id": video_id, "revision": rev, "stats": summary["stats"]},
            )
            stats = summary["stats"]
            elapsed = time.monotonic() - analyze_started_at
            self._record_activity(
                "info",
                f"预分析完成（复用率 {stats['reuse_rate'] * 100:.1f}%，超分 {stats['infer_frames']} / 复用 {stats['reuse_frames']} 帧，耗时 {elapsed:.1f}s）",
                kind="success",
                stage="预分析",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.analyze_completed_elapsed",
                message_params={
                    "rate": f"{stats['reuse_rate'] * 100:.1f}",
                    "infer": int(stats["infer_frames"]),
                    "reuse": int(stats["reuse_frames"]),
                    "elapsed": f"{elapsed:.1f}",
                },
            )
        except PausedError:
            a_sum = self._inspect_analysis_ckpt(video_id)
            saved_frames = a_sum["committed_frames"] if a_sum else 0
            old_done_ev: threading.Event | None = None
            with self._lock:
                cur = self._entries.get(video_id)
                is_preempt = video_id in self._analyze_preempt_ids
                is_user_pause = video_id in self._analyze_user_pause_ids or self._shutdown_requested
                cur_cancel_ev = self._analyze_cancel_events.get(video_id)
                is_cancelled = cur_cancel_ev is not None and cur_cancel_ev.is_set()
                self._analyze_preempt_ids.discard(video_id)
                self._analyze_user_pause_ids.discard(video_id)
                if cur is not None:
                    prog = dict(cur.get("progress") or {})
                    prog.pop("yielding", None)
                    if a_sum is not None:
                        prog.update(
                            {
                                "done": a_sum["committed_frames"],
                                "total": a_sum["total_frames"],
                                "analysis_committed_frames": a_sum["committed_frames"],
                                "analysis_resumable": True,
                                "analysis_checkpoint_bytes": a_sum["checkpoint_bytes"],
                            }
                        )
                    if is_preempt and not is_user_pause and not is_cancelled:
                        cur["status"] = "queued_analyze"
                        prog["phase"] = "queued_analyze"
                        prog["stage"] = "queued_analyze"
                        cur["progress"] = prog
                        old_done_ev = self._analyze_done_events.get(video_id)
                        self._analyze_cancel_events[video_id] = threading.Event()
                        self._analyze_pause_events[video_id] = threading.Event()
                        self._analyze_discard_checkpoint[video_id] = False
                        self._analyze_done_events[video_id] = threading.Event()
                        requeued = True
                        self._save_queue_locked()
                        self._analyze_cond.notify_all()
                        payload = self._to_item_response(cur)
                    else:
                        cur["status"] = "paused_analyze"
                        prog["phase"] = "paused_analyze"
                        cur["progress"] = prog
                        self._save_queue_locked()
                        payload = {"video_id": video_id, **self._checkpoint_fields(cur)}
                else:
                    payload = {"video_id": video_id}
            if requeued:
                if old_done_ev is not None:
                    old_done_ev.set()
                self._emit_event("video_updated", payload)
                self._record_activity(
                    "warn",
                    f"预分析已保存 {saved_frames} 帧断点并让位，等待插队任务完成后自动续扫",
                    stage="预分析",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.analyze_yielded",
                    message_params={"frames": int(saved_frames)},
                )
            else:
                self._emit_event("analysis_paused", payload)
                self._record_activity(
                    "warn",
                    f"预分析已暂停（已保存 {saved_frames} 帧断点）",
                    stage="预分析",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.analyze_paused",
                    message_params={"frames": int(saved_frames)},
                )
        except CancelledError:
            discard = self._analyze_discard_checkpoint.get(video_id, True)
            if discard:
                self._clear_analysis_ckpt_all(video_id)
            was_present = False
            with self._lock:
                cur = self._entries.get(video_id)
                if cur is not None:
                    was_present = True
                    cur["status"] = "cancelled"
                    if discard:
                        prog = dict(cur.get("progress") or {})
                        prog.update(
                            {
                                "phase": "cancelled",
                                "analysis_committed_frames": 0,
                                "analysis_resumable": False,
                                "analysis_checkpoint_bytes": 0,
                            }
                        )
                        cur["progress"] = prog
                    self._save_queue_locked()
            if was_present:
                self._emit_event(
                    "analysis_cancelled",
                    {"video_id": video_id, "discarded_checkpoint": discard},
                )
                self._record_activity(
                    "info",
                    "已取消预分析（已清理断点）" if discard else "已取消预分析（已保留断点）",
                    stage="预分析",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.analyze_cancelled_cleared" if discard else "logs.msg.analyze_cancelled_kept",
                )
        except Exception as exc:
            raw_stage = getattr(exc, "stage", None)
            stage_label = map_stage_label(raw_stage, fallback="预分析")
            stage_key = map_stage_key(raw_stage, fallback="logs.stage.analyze")
            if isinstance(exc, DiskSpaceError) or is_enospc(exc):
                a_sum = self._inspect_analysis_ckpt(video_id)
                has_saved = (a_sum is not None and int(a_sum.get("committed_frames") or 0) > 0) or (
                    isinstance(exc, DiskSpaceError) and bool(exc.progress_saved)
                )
                self._halt_queue_for_disk_space(
                    video_id,
                    stage_label=stage_label,
                    stage_key=stage_key,
                    video_name=video_name,
                    exc=exc,
                    progress_saved=has_saved,
                    wf_mode="two_stage",
                )
                return
            reason_key, reason_params, reason = classify_user_error(exc, stage=stage_label)
            detail = format_error_detail(exc, stage=raw_stage or "预分析")
            with self._lock:
                if video_id in self._entries:
                    self._entries[video_id]["status"] = "failed"
                    self._entries[video_id]["error"] = str(exc)
                    self._entries[video_id]["error_reason"] = reason
                    self._entries[video_id]["error_reason_key"] = reason_key
                    self._entries[video_id]["error_reason_params"] = reason_params or None
                    self._entries[video_id]["error_stage"] = stage_label
                    self._entries[video_id]["error_stage_key"] = stage_key
                    self._entries[video_id]["error_detail"] = detail
                    self._save_queue_locked()
            self._emit_event("error", {"video_id": video_id, "stage": "analyze", "error": str(exc), "reason": reason})
            self._record_activity(
                "error",
                "预分析失败",
                stage=stage_label,
                stage_key=stage_key,
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.analyze_failed",
                reason=reason,
                reason_key=reason_key,
                reason_params=reason_params or None,
                detail=detail,
            )
        finally:
            if not requeued:
                with self._lock:
                    self._analyze_preempt_ids.discard(video_id)
                    self._analyze_user_pause_ids.discard(video_id)
                    self._analyze_cancel_events.pop(video_id, None)
                    self._analyze_pause_events.pop(video_id, None)
                    self._analyze_discard_checkpoint.pop(video_id, None)
                    ev = self._analyze_done_events.pop(video_id, None)
                    if ev is not None:
                        ev.set()
            self._sync_sleep_inhibition()

    def _enqueue_analyze_locked(self, video_id: str) -> None:
        entry = self._entries[video_id]
        self._analyze_preempt_ids.discard(video_id)
        self._analyze_user_pause_ids.discard(video_id)
        self._analyze_cancel_events[video_id] = threading.Event()
        self._analyze_pause_events[video_id] = threading.Event()
        self._analyze_discard_checkpoint[video_id] = False
        self._analyze_done_events[video_id] = threading.Event()
        entry["status"] = "queued_analyze"
        entry["error"] = None
        self._ensure_analyze_worker()
        self._analyze_cond.notify_all()

    def start_analyze_queue(self) -> dict[str, Any]:
        started_analyze_ids: list[str] = []
        with self._lock:
            for vid, entry in self._entries.items():
                if self._eligible_for_batch_analyze(entry):
                    self._enqueue_analyze_locked(vid)
                    started_analyze_ids.append(vid)
            if not started_analyze_ids:
                raise ConflictError("队列中没有可批量预分析的 two_stage 复用任务")
            self._save_queue_locked()
        with self._lock:
            cancelled_ac = self._cancel_after_complete_locked("task_started")
        if cancelled_ac is not None:
            self._emit_event("after_complete_cancelled", cancelled_ac)
        for vid in started_analyze_ids:
            self._emit_event("analysis_queued", {"video_id": vid})
        return {
            "started_ids": started_analyze_ids,
            "started_exec_ids": [],
            "started_analyze_ids": started_analyze_ids,
            "message": f"已提交 {len(started_analyze_ids)} 个任务到串行预分析队列",
        }

    def analyze(self, video_id: str, *, background: bool = False) -> dict[str, Any]:
        if background:
            with self._lock:
                entry = self._entry_or_raise(video_id)
                if self._entry_media_type(entry) == "image":
                    raise ConflictError("图片文件无需预分析")
                if entry["status"] in {"running", "queued_exec"}:
                    raise ConflictError("任务正在执行第二阶段，无法重新分析")
                if entry["status"] in {"analyzing", "queued_analyze"}:
                    raise ConflictError("任务已在预分析队列或运行中")
                self._enqueue_analyze_locked(video_id)
                self._save_queue_locked()
                resp = self._to_item_response(entry)
            with self._lock:
                cancelled_ac = self._cancel_after_complete_locked("task_started")
            if cancelled_ac is not None:
                self._emit_event("after_complete_cancelled", cancelled_ac)
            self._emit_event("analysis_queued", {"video_id": video_id})
            return resp

        with self._lock:
            entry = self._entry_or_raise(video_id)
            if self._entry_media_type(entry) == "image":
                raise ConflictError("图片文件无需预分析")
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("任务正在执行第二阶段，无法重新分析")
            if entry["status"] in {"analyzing", "queued_analyze"}:
                raise ConflictError("任务已在预分析队列或运行中")
            entry["status"] = "analyzing"
            entry["error"] = None
            entry["confirmed"] = False
            self.storage.invalidate_plan(video_id)
            self._save_queue_locked()
            rev, cancel_ev = self._new_recalc_token(video_id)
            source_path, _ = self._working_video_path(entry)
            source_sha256 = self._working_sha256(entry)
            run_cfg = self._task_run_cfg(entry)
            reuse_cfg = self._build_reuse_config(entry)

        mae_rate = RateEstimator(window_s=4.0, min_elapsed_s=0.25)
        self._sync_sleep_inhibition()
        try:
            source = self._ensure_probed(video_id, cancel_event=cancel_ev)
            with self._lock:
                cur_e = self._entries.get(video_id)
                if cur_e is not None:
                    source_path, _ = self._working_video_path(cur_e)
                    source_sha256 = self._working_sha256(cur_e)
                    run_cfg = self._task_run_cfg(cur_e)
            def _on_prog(done: int, total: int) -> None:
                fps_val = mae_rate.update(done)
                eta_val = mae_rate.eta(total - done, fps_val)
                prog_payload = {
                    "stage": "analyzing",
                    "phase": "analyzing",
                    "done": done,
                    "total": total,
                    "decode_fps": fps_val,
                    "mae_fps": fps_val,
                    "eta_s": eta_val,
                }
                with self._lock:
                    if video_id in self._entries:
                        self._entries[video_id]["progress"] = prog_payload
                self._emit_event(
                    "analysis_progress",
                    {"video_id": video_id, "revision": rev, **prog_payload},
                )

            summary = analyzer.analyze_video(
                video_id=video_id,
                source_path=source_path,
                source_sha256=source_sha256,
                source=source,
                reuse_cfg=reuse_cfg,
                storage=self.storage,
                cache_manager=self.cache_manager,
                cfg=run_cfg,
                revision=rev,
                on_progress=_on_prog,
                cancel_event=cancel_ev,
            )
            with self._lock:
                cur = self._entries.get(video_id)
                if cur is not None and cur.get("revision") == rev:
                    cur["status"] = "analyzed"
                    cur["analysis_summary"] = summary
                    cur["progress"] = {
                        "phase": "analyzed",
                        "done": source.frames,
                        "total": source.frames,
                    }
                    self._save_queue_locked()
            payload = analyzer.load_analysis_payload(video_id, self.storage)
            self._emit_event("analysis_completed", {"video_id": video_id, "revision": rev, "stats": summary["stats"]})
            stats = summary["stats"]
            self._record_activity(
                "info",
                f"预分析完成（复用率 {stats['reuse_rate'] * 100:.1f}%，超分 {stats['infer_frames']} / 复用 {stats['reuse_frames']} 帧）",
                kind="success",
                stage="预分析",
                video_id=video_id,
                video_name=self._video_name_of(video_id),
                message_key="logs.msg.analyze_completed",
                message_params={
                    "rate": f"{stats['reuse_rate'] * 100:.1f}",
                    "infer": int(stats["infer_frames"]),
                    "reuse": int(stats["reuse_frames"]),
                },
            )
            return payload
        except CancelledError:
            with self._lock:
                if video_id in self._entries and self._entries[video_id]["status"] == "analyzing":
                    self._entries[video_id]["status"] = "queued"
                    self._save_queue_locked()
            raise
        except Exception as exc:
            raw_stage = getattr(exc, "stage", None)
            stage_label = map_stage_label(raw_stage, fallback="预分析")
            stage_key = map_stage_key(raw_stage, fallback="logs.stage.analyze")
            if isinstance(exc, DiskSpaceError) or is_enospc(exc):
                a_sum = self._inspect_analysis_ckpt(video_id)
                has_saved = (a_sum is not None and int(a_sum.get("committed_frames") or 0) > 0) or (
                    isinstance(exc, DiskSpaceError) and bool(exc.progress_saved)
                )
                self._halt_queue_for_disk_space(
                    video_id,
                    stage_label=stage_label,
                    stage_key=stage_key,
                    video_name=video_name,
                    exc=exc,
                    progress_saved=has_saved,
                    wf_mode="two_stage",
                )
                return
            reason_key, reason_params, reason = classify_user_error(exc, stage=stage_label)
            detail = format_error_detail(exc, stage=raw_stage or "预分析")
            vname = self._video_name_of(video_id)
            with self._lock:
                if video_id in self._entries:
                    self._entries[video_id]["status"] = "failed"
                    self._entries[video_id]["error"] = str(exc)
                    self._entries[video_id]["error_reason"] = reason
                    self._entries[video_id]["error_reason_key"] = reason_key
                    self._entries[video_id]["error_reason_params"] = reason_params or None
                    self._entries[video_id]["error_stage"] = stage_label
                    self._entries[video_id]["error_stage_key"] = stage_key
                    self._entries[video_id]["error_detail"] = detail
                    self._save_queue_locked()
            self._emit_event("error", {"video_id": video_id, "stage": "analyze", "error": str(exc), "reason": reason})
            self._record_activity(
                "error",
                "预分析失败",
                stage=stage_label,
                stage_key=stage_key,
                video_id=video_id,
                video_name=vname,
                message_key="logs.msg.analyze_failed",
                reason=reason,
                reason_key=reason_key,
                reason_params=reason_params or None,
                detail=detail,
            )
            raise
        finally:
            self._sync_sleep_inhibition()

    @staticmethod
    def _bg_safe(fn: Callable[[], Any]) -> None:
        try:
            fn()
        except CancelledError:
            pass
        except Exception:
            LOG.exception("后台任务失败")

    def recalculate_preview(self, video_id: str, params: dict[str, Any]) -> dict[str, Any]:
        """纯内存轻量拖动预览：不写盘、不改 revision/确认态、不回传逐帧大数组。"""
        with self._lock:
            entry = self._entry_or_raise(video_id)
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("任务正在执行第二阶段，无法预览重算")
            if entry["status"] in {"analyzing", "queued_analyze"}:
                raise ConflictError("任务正在预分析中，请先暂停或取消后再预览重算")
            vc = self._effective_video_config(entry)
            source = self._get_media(entry)
            explicit_keys = ("block_mae_threshold",)
            eff_strategy = reuse.normalize_strategy(params.get("strategy") or vc["strategy"])
            eff_strictness = params.get("strictness") if params.get("strictness") is not None else vc["strictness"]
            eff_slow_ratio = (
                float(params["slow_ratio"]) if params.get("slow_ratio") is not None else vc["slow_ratio"]
            )
            has_req_explicit = any(params.get(k) is not None for k in explicit_keys)
            if params.get("strictness") is not None and not has_req_explicit:
                reuse_cfg = reuse.ReuseConfig(
                    strategy=eff_strategy,
                    strictness=int(eff_strictness),
                    slow_ratio=eff_slow_ratio,
                )
            else:
                reuse_cfg = reuse.ReuseConfig(
                    strategy=eff_strategy,
                    strictness=int(eff_strictness) if eff_strictness is not None else None,
                    slow_ratio=eff_slow_ratio,
                    block_mae_threshold=params.get("block_mae_threshold") if has_req_explicit else vc["block_mae_threshold"],
                )
        return analyzer.preview_recalculate(
            video_id=video_id,
            source=source,
            reuse_cfg=reuse_cfg,
            storage=self.storage,
        )

    def recalculate(self, video_id: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("任务正在执行第二阶段，无法重算")
            if entry["status"] in {"analyzing", "queued_analyze"}:
                raise ConflictError("任务正在预分析中，请先暂停或取消后再重算")
            req_rev = params.get("revision")
            patch = {k: v for k, v in params.items() if k != "revision" and v is not None}
            if patch:
                self.update_video_config(video_id, patch)
            else:
                if entry.get("confirmed"):
                    entry["confirmed"] = False
                    self.storage.invalidate_plan(video_id)
            rev, cancel_ev = self._new_recalc_token(video_id, req_rev)
            source_path, _ = self._working_video_path(entry)
            source_sha256 = self._working_sha256(entry)
            run_cfg = self._task_run_cfg(entry)
            reuse_cfg = self._build_reuse_config(entry)
            source = self._get_media(entry)

        def _on_prog(done: int, total: int) -> None:
            self._emit_event(
                "analysis_progress",
                {
                    "video_id": video_id,
                    "revision": rev,
                    "stage": "analyzing",
                    "phase": "analyzing",
                    "done": done,
                    "total": total,
                },
            )

        summary = analyzer.recalculate_analysis(
            video_id=video_id,
            source_path=source_path,
            source_sha256=source_sha256,
            source=source,
            reuse_cfg=reuse_cfg,
            storage=self.storage,
            cache_manager=self.cache_manager,
            cfg=run_cfg,
            revision=rev,
            on_progress=_on_prog,
            cancel_event=cancel_ev,
        )
        with self._lock:
            cur = self._entries.get(video_id)
            if cur is not None and cur.get("revision") == rev:
                cur["status"] = "analyzed"
                cur["confirmed"] = False
                cur["error"] = None
                cur["analysis_summary"] = summary
                self._save_queue_locked()
        payload = analyzer.load_analysis_payload(video_id, self.storage)
        self._emit_event("analysis_completed", {"video_id": video_id, "revision": rev, "stats": summary["stats"]})
        return payload

    def get_analysis(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            self._entry_or_raise(video_id)
        return analyzer.load_analysis_payload(video_id, self.storage)

    def apply_analysis_overrides(
        self,
        video_id: str,
        *,
        operations: list[dict[str, Any]],
        reset: bool = False,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("任务正在执行第二阶段，无法修改帧映射")
            if entry["status"] in {"analyzing", "queued_analyze"}:
                raise ConflictError("任务正在预分析中，请先暂停或取消后再修改帧映射")
            self._cancel_recalc_locked(video_id)
            rev = int(entry.get("revision", 0)) + 1
            entry["revision"] = rev
            summary = analyzer.apply_manual_overrides(
                video_id=video_id,
                storage=self.storage,
                operations=operations,
                revision=rev,
                reset=reset,
                replace_all=replace_all,
            )
            entry["analysis_summary"] = summary
            if entry.get("confirmed"):
                entry["confirmed"] = False
                self.storage.invalidate_plan(video_id)
            if entry["status"] == "confirmed":
                entry["status"] = "analyzed"
            entry["error"] = None
            self._save_queue_locked()
            video_resp = self._to_item_response(entry)
        payload = analyzer.load_analysis_payload(video_id, self.storage)
        self._emit_event("video_updated", video_resp)
        return payload

    def get_frame_metrics(self, video_id: str, index: int) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            source = self._get_media(entry)
        return analyzer.get_frame_metrics(
            video_id=video_id,
            source=source,
            storage=self.storage,
            index=index,
        )

    def get_frame_image(
        self,
        video_id: str,
        index: int,
        fmt: str = "jpeg",
        *,
        max_width: int | None = None,
        quality: int = 85,
        preempt: bool = True,
        disconnect_check: Callable[[], bool] | None = None,
    ) -> bytes:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            is_image = self._entry_media_type(entry) == "image"
            source_path = Path(entry["source_path"]) if is_image else self._working_video_path(entry)[0]
            source = None if is_image else self._get_media(entry)
        if is_image:
            return media.extract_image_preview_bytes(
                source_path,
                fmt=fmt,
                quality=quality,
                max_width=max_width,
            )
        assert source is not None
        return self.frame_images.get_frame_image(
            video_id=video_id,
            source_path=source_path,
            source=source,
            index=index,
            fmt=fmt,
            quality=quality,
            max_width=max_width,
            preempt=preempt,
            disconnect_check=disconnect_check,
        )

    def release_preview_decoder(self, video_id: str) -> dict[str, Any]:
        """主动释放指定视频的常驻预览解码器句柄并中止在途预取（幂等、保留原片与帧缓存）。"""
        released = self.frame_images.release_video(video_id)
        return {"video_id": video_id, "released": bool(released)}

    def prefetch_frame_images(
        self,
        video_id: str,
        indices: list[int],
        fmt: str = "jpeg",
        *,
        max_width: int | None = None,
        quality: int = 82,
    ) -> dict[str, int]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            source_path, _ = self._working_video_path(entry)
            source = self._get_media(entry)
        return self.frame_images.prefetch_frames(
            video_id=video_id,
            source_path=source_path,
            source=source,
            indices=indices,
            fmt=fmt,
            max_width=max_width,
            quality=quality,
        )

    def get_thumbnail_path(self, video_id: str) -> Path:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            source_path = Path(entry["source_path"])
            cached = self._media_cache.get(video_id)
        thumb = self.storage.thumbnail_path(video_id)
        if not thumb.is_file():
            source = cached if cached is not None else media.inspect_source_light(source_path, cfg=self.cfg)
            media.generate_thumbnail(source_path, source, thumb, width=240, cfg=self.cfg)
        return thumb

    def _confirm_entry_locked(self, video_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        vc = self._effective_video_config(entry)
        source = self._get_media(entry)
        summary = self.storage.load_analysis(video_id)
        if summary is None:
            if vc["workflow_mode"] == "two_stage" and vc["strategy"] == "off":
                # two_stage + strategy=="off" 不进入批量预分析队列，允许直接确认锁定全量超分计划
                reuse_cfg = self._build_reuse_config(entry)
                off_result = reuse.classify_off(source.frames)
                mapping = off_result.mapping_pairs()
                mapping_sha256 = identity(mapping)
                source_format = {
                    "size": list(source.size),
                    "fps": str(source.fps),
                    "format": source.stream["pix_fmt"],
                    "colors": source.colors,
                    "sar": source.stream.get("sample_aspect_ratio"),
                }
                analysis_spec = build_analysis_spec(
                    source_sha256=self._working_sha256(entry),
                    source_format=source_format,
                    frames=source.frames,
                    reuse_spec=reuse_cfg.spec_dict(),
                    mapping_sha256=mapping_sha256,
                )
                summary = {
                    "video_id": video_id,
                    "revision": int(entry.get("revision", 0)) + 1,
                    "analysis_id": identity(analysis_spec),
                    "analysis_spec": analysis_spec,
                    "strategy": "off",
                    "strictness": reuse_cfg.strictness,
                    "slow_ratio": reuse_cfg.slow_ratio,
                    "thresholds": {},
                    "stats": off_result.stats_dict(),
                    "cached_frames_available": False,
                }
                entry["revision"] = summary["revision"]
                entry["analysis_summary"] = summary
                self._clear_analysis_ckpt_all(video_id)
            else:
                raise ConflictError("视频尚未完成预分析，禁止确认锁定")
        else:
            mapping = analyzer.load_confirmed_mapping(video_id, self.storage)
        scale = source.scale
        # 默认输出到输入视频所在同级文件夹（保留 self.storage.output_dir / AppConfig.output_dir 供后续重新开放）
        default_out_dir = Path(entry["source_path"]).expanduser().resolve().parent
        out_file, _ = media.output_paths(
            Path(entry["source_path"]),
            default_out_dir,
            scale,
            output_format=vc["output_format"],
        )

        models_dir = self.cfg.resolved_models_dir()
        eff_model, eff_meta, _ = resolve_available_model(str(vc["model"]), models_dir)
        eff_engine = str(eff_meta["engine"]) if eff_meta else config.infer_engine_from_model_id(eff_model)
        execution_spec: dict[str, Any] = {
            "engine": eff_engine,
            "model": eff_model,
            "noise": vc["noise"] if eff_engine == "realcugan" else -1,
            "realcugan_threads": self.cfg.realcugan_threads,
            "syncgap": self.cfg.syncgap,
            "encoder_codec": vc["encoder_codec"],
            "crf": vc["crf"],
            "nvenc_cq": vc["nvenc_cq"],
            "preset": vc["preset"]
            or (self.cfg.nvenc_preset if vc["encoder_codec"] == "h264_nvenc" else self.cfg.x264_preset),
            "refs": self.cfg.reference_frames,
            "b_frames": self.cfg.max_b_frames,
            "gop_seconds": self.cfg.gop_seconds,
            "encoder_threads": self.cfg.encoder_threads,
            "chunk_frames": self.cfg.chunk_frames,
            "transport_mode": self.cfg.transport_mode,
        }
        if eff_engine == "libplacebo":
            execution_spec["shader"] = eff_model[:-5] if eff_model.lower().endswith(".glsl") else eff_model
        output_spec = {
            "scale": scale,
            "output_format": vc["output_format"],
            "filename": out_file.name,
            "output_dir": str(default_out_dir),
        }
        plan = build_confirmed_plan(
            video_id=video_id,
            source_path=entry["source_path"],
            source_size=entry["size_bytes"],
            source_sha256=self._working_sha256(entry),
            analysis_spec=summary["analysis_spec"],
            mapping=mapping,
            execution_spec=execution_spec,
            output_spec=output_spec,
        )
        plan_path = self.storage.save_plan(video_id, plan)
        entry["confirmed"] = True
        entry["status"] = "confirmed"
        entry["error"] = None
        entry["error_reason"] = None
        entry["error_reason_key"] = None
        entry["error_reason_params"] = None
        entry["error_stage"] = None
        entry["error_stage_key"] = None
        entry["error_detail"] = None
        return {
            "video_id": video_id,
            "confirmed": True,
            "analysis_id": plan["analysis_id"],
            "plan_path": str(plan_path),
            "mapping_sha256": summary["analysis_spec"]["mapping_sha256"],
        }

    def confirm_video(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            if self._entry_media_type(entry) == "image":
                raise ConflictError("图片文件无需复查确认")
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("任务正在执行中，无需重复确认")
            if entry["status"] in {"analyzing", "queued_analyze"}:
                raise ConflictError("任务正在预分析中，请等待分析完成或取消后再确认")
            resp = self._confirm_entry_locked(video_id, entry)
            vname = entry.get("name") or video_id
            self._save_queue_locked()
        self._emit_event("video_confirmed", resp)
        self._record_activity(
            "info",
            "已完成复查并确认锁定方案",
            kind="success",
            stage="复查",
            video_id=video_id,
            video_name=vname,
            message_key="logs.msg.review_confirmed",
        )
        return resp

    def unconfirm_video(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("任务正在执行中，无法解除确认")
            self.storage.invalidate_plan(video_id)
            entry["confirmed"] = False
            entry["status"] = "analyzed" if self.storage.load_analysis(video_id) else "queued"
            vname = entry.get("name") or video_id
            self._save_queue_locked()
            resp = self._to_item_response(entry)
        self._emit_event("video_updated", resp)
        self._record_activity(
            "warn",
            "已解除复查确认锁定",
            stage="复查",
            video_id=video_id,
            video_name=vname,
            message_key="logs.msg.review_unconfirmed",
        )
        return resp

    def get_plan(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            if not entry.get("confirmed"):
                raise ConflictError("任务尚未确认，尚未生成锁定计划")
        plan = self.storage.load_plan(video_id)
        if plan is None:
            raise ConflictError("锁定计划文件缺失，请重新确认")
        return plan

    def _ensure_exec_worker(self) -> None:
        if not self._exec_worker_started and not self._shutdown_requested:
            self._exec_worker_started = True
            threading.Thread(target=self._exec_loop, daemon=True, name="stage2-gpu-worker").start()

    def _pick_and_claim_exec_locked(self) -> tuple[str, dict[str, Any]] | None:
        for vid in list(self._entries.keys()):
            entry = self._entries.get(vid)
            if entry is None or entry.get("status") != "queued_exec":
                continue
            cancel_ev = self._exec_cancel_events.get(vid)
            pause_ev = self._exec_pause_events.get(vid)
            done_ev = self._exec_done_events.get(vid)
            if cancel_ev is not None and cancel_ev.is_set():
                if self._exec_discard_checkpoint.get(vid, True):
                    self._clear_task_checkpoints(vid)
                entry["status"] = "cancelled"
                self._save_queue_locked()
                self._exec_cancel_events.pop(vid, None)
                self._exec_pause_events.pop(vid, None)
                self._exec_discard_checkpoint.pop(vid, None)
                self._exec_done_events.pop(vid, None)
                self._exec_preempt_ids.discard(vid)
                self._exec_user_pause_ids.discard(vid)
                if done_ev is not None:
                    done_ev.set()
                continue
            if pause_ev is not None and pause_ev.is_set():
                entry["status"] = "paused"
                self._save_queue_locked()
                self._exec_cancel_events.pop(vid, None)
                self._exec_pause_events.pop(vid, None)
                self._exec_discard_checkpoint.pop(vid, None)
                self._exec_done_events.pop(vid, None)
                self._exec_preempt_ids.discard(vid)
                self._exec_user_pause_ids.discard(vid)
                if done_ev is not None:
                    done_ev.set()
                continue
            vc = self._effective_video_config(entry)
            is_image = self._entry_media_type(entry) == "image"
            wf_mode = "direct_3stage" if is_image else vc["workflow_mode"]
            plan: dict[str, Any] | None = None
            reuse_cfg: reuse.ReuseConfig | None = None
            needs_auto_confirm = False
            source_path = Path(entry["source_path"])
            scale_override = None if vc["scale_mode"] == "auto" else int(vc["scale_mode"])
            if is_image:
                pass
            elif wf_mode == "direct_3stage":
                reuse_cfg = self._build_reuse_config(entry)
            else:
                plan = self.storage.load_plan(vid)
                if plan is None or not entry.get("confirmed"):
                    if wf_mode == "two_stage" and vc["strategy"] == "off" and not entry.get("confirmed"):
                        needs_auto_confirm = True
                    else:
                        entry["status"] = "failed"
                        entry["error"] = "缺少已确认的任务包"
                        self._save_queue_locked()
                        self._exec_cancel_events.pop(vid, None)
                        self._exec_pause_events.pop(vid, None)
                        self._exec_discard_checkpoint.pop(vid, None)
                        self._exec_done_events.pop(vid, None)
                        self._exec_preempt_ids.discard(vid)
                        self._exec_user_pause_ids.discard(vid)
                        if done_ev is not None:
                            done_ev.set()
                        continue
            entry["status"] = "running"
            self._had_active_exec = True
            cancelled_ac = self._cancel_after_complete_locked("task_started")
            entry["error"] = None
            entry["error_reason"] = None
            entry["error_stage"] = None
            entry["error_detail"] = None
            self._exec_preempt_ids.discard(vid)
            self._exec_user_pause_ids.discard(vid)
            prog = dict(entry.get("progress") or {})
            prog.pop("yielding", None)
            entry["progress"] = prog
            video_name = entry.get("name") or vid
            eff_scale = media.resolve_scale(entry["meta"]["height"], vc["scale_mode"])
            eff_codec = (
                vc["encoder_codec"]
                if (wf_mode == "direct_3stage" or plan is None)
                else str((plan.get("execution_spec") or {}).get("encoder_codec") or vc["encoder_codec"])
            )
            eff_scale_display = (
                eff_scale
                if (wf_mode == "direct_3stage" or plan is None)
                else int((plan.get("output_spec") or {}).get("scale") or eff_scale)
            )
            self._save_queue_locked()
            ctx = {
                "entry_probed": self._is_entry_probed(entry),
                "cancel_ev": cancel_ev,
                "pause_ev": pause_ev,
                "done_ev": done_ev,
                "vc": vc,
                "is_image": is_image,
                "wf_mode": wf_mode,
                "plan": plan,
                "reuse_cfg": reuse_cfg,
                "needs_auto_confirm": needs_auto_confirm,
                "source_path": source_path,
                "scale_override": scale_override,
                "video_name": video_name,
                "eff_codec": eff_codec,
                "eff_scale_display": eff_scale_display,
                "cancelled_ac": cancelled_ac,
            }
            return vid, ctx
        return None

    def _exec_loop(self) -> None:
        try:
            while True:
                with self._exec_cond:
                    while True:
                        if self._shutdown_requested:
                            return
                        claimed = self._pick_and_claim_exec_locked()
                        if claimed is not None:
                            break
                        self._exec_cond.wait(timeout=0.5)
                video_id, ctx = claimed
                try:
                    self._run_stage2_one(video_id, claimed_ctx=ctx)
                except Exception:
                    LOG.exception("第二阶段执行异常：%s", video_id)
        finally:
            with self._lock:
                self._exec_worker_started = False

    def _run_stage2_one(self, video_id: str, *, claimed_ctx: dict[str, Any] | None = None) -> None:
        requeued = False
        if claimed_ctx is not None:
            entry_probed = claimed_ctx["entry_probed"]
            cancel_ev = claimed_ctx["cancel_ev"]
            pause_ev = claimed_ctx["pause_ev"]
            vc = claimed_ctx["vc"]
            is_image = claimed_ctx["is_image"]
            wf_mode = claimed_ctx["wf_mode"]
            plan = claimed_ctx["plan"]
            reuse_cfg = claimed_ctx["reuse_cfg"]
            needs_auto_confirm = claimed_ctx["needs_auto_confirm"]
            source_path = claimed_ctx["source_path"]
            scale_override = claimed_ctx["scale_override"]
            video_name = claimed_ctx["video_name"]
            eff_codec = claimed_ctx["eff_codec"]
            eff_scale_display = claimed_ctx["eff_scale_display"]
            cancelled_ac = claimed_ctx.get("cancelled_ac")
        else:
            cancelled_ac = None
            with self._lock:
                entry = self._entries.get(video_id)
                if entry is None:
                    done_ev = self._exec_done_events.pop(video_id, None)
                    self._exec_cancel_events.pop(video_id, None)
                    self._exec_pause_events.pop(video_id, None)
                    self._exec_discard_checkpoint.pop(video_id, None)
                    self._exec_preempt_ids.discard(video_id)
                    self._exec_user_pause_ids.discard(video_id)
                    if done_ev is not None:
                        done_ev.set()
                    return
                if entry["status"] != "queued_exec":
                    if entry["status"] != "running":
                        done_ev = self._exec_done_events.pop(video_id, None)
                        self._exec_cancel_events.pop(video_id, None)
                        self._exec_pause_events.pop(video_id, None)
                        self._exec_discard_checkpoint.pop(video_id, None)
                        self._exec_preempt_ids.discard(video_id)
                        self._exec_user_pause_ids.discard(video_id)
                        if done_ev is not None:
                            done_ev.set()
                    return
                cancel_ev = self._exec_cancel_events.get(video_id)
                pause_ev = self._exec_pause_events.get(video_id)
                if cancel_ev is not None and cancel_ev.is_set():
                    if self._exec_discard_checkpoint.get(video_id, True):
                        self._clear_task_checkpoints(video_id)
                    entry["status"] = "cancelled"
                    self._save_queue_locked()
                    done_ev = self._exec_done_events.pop(video_id, None)
                    self._exec_cancel_events.pop(video_id, None)
                    self._exec_pause_events.pop(video_id, None)
                    self._exec_discard_checkpoint.pop(video_id, None)
                    self._exec_preempt_ids.discard(video_id)
                    self._exec_user_pause_ids.discard(video_id)
                    if done_ev is not None:
                        done_ev.set()
                    return
                if pause_ev is not None and pause_ev.is_set():
                    entry["status"] = "paused"
                    self._save_queue_locked()
                    done_ev = self._exec_done_events.pop(video_id, None)
                    self._exec_cancel_events.pop(video_id, None)
                    self._exec_pause_events.pop(video_id, None)
                    self._exec_discard_checkpoint.pop(video_id, None)
                    self._exec_preempt_ids.discard(video_id)
                    self._exec_user_pause_ids.discard(video_id)
                    if done_ev is not None:
                        done_ev.set()
                    return
                entry_probed = self._is_entry_probed(entry)
                vc = self._effective_video_config(entry)
                is_image = self._entry_media_type(entry) == "image"
                wf_mode = "direct_3stage" if is_image else vc["workflow_mode"]
                plan = None
                reuse_cfg = None
                needs_auto_confirm = False
                source_path = Path(entry["source_path"])
                scale_override = None if vc["scale_mode"] == "auto" else int(vc["scale_mode"])
                if is_image:
                    pass
                elif wf_mode == "direct_3stage":
                    reuse_cfg = self._build_reuse_config(entry)
                else:
                    plan = self.storage.load_plan(video_id)
                    if plan is None or not entry.get("confirmed"):
                        if wf_mode == "two_stage" and vc["strategy"] == "off" and not entry.get("confirmed"):
                            needs_auto_confirm = True
                        else:
                            entry["status"] = "failed"
                            entry["error"] = "缺少已确认的任务包"
                            self._save_queue_locked()
                            return
                entry["status"] = "running"
                self._had_active_exec = True
                cancelled_ac = self._cancel_after_complete_locked("task_started")
                entry["error"] = None
                entry["error_reason"] = None
                entry["error_stage"] = None
                entry["error_detail"] = None
                self._exec_preempt_ids.discard(video_id)
                self._exec_user_pause_ids.discard(video_id)
                video_name = entry.get("name") or video_id
                eff_scale = media.resolve_scale(entry["meta"]["height"], vc["scale_mode"])
                eff_codec = (
                    vc["encoder_codec"]
                    if (wf_mode == "direct_3stage" or plan is None)
                    else str((plan.get("execution_spec") or {}).get("encoder_codec") or vc["encoder_codec"])
                )
                eff_scale_display = (
                    eff_scale
                    if (wf_mode == "direct_3stage" or plan is None)
                    else int((plan.get("output_spec") or {}).get("scale") or eff_scale)
                )
                self._save_queue_locked()

        if cancelled_ac is not None:
            self._emit_event("after_complete_cancelled", cancelled_ac)
        self._emit_event("execution_started", {"video_id": video_id, "workflow_mode": "image" if is_image else wf_mode})
        self._sync_sleep_inhibition()
        if is_image:
            self._record_activity(
                "info",
                f"开始超分图片（{vc['model']} · ×{eff_scale_display} · {vc['output_format'].upper()}）",
                stage="超分",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.image_upscale_started",
                message_params={
                    "model": str(vc["model"]),
                    "scale": str(eff_scale_display),
                    "format": str(vc["output_format"]).upper(),
                },
            )
        else:
            mode_text = "直跑三异步" if wf_mode == "direct_3stage" else "两阶段超分"
            self._record_activity(
                "info",
                f"开始执行（{mode_text} · ×{eff_scale_display} · {eff_codec}）",
                stage="超分",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.video_upscale_started_direct" if wf_mode == "direct_3stage" else "logs.msg.video_upscale_started_two_stage",
                message_params={
                    "scale": str(eff_scale_display),
                    "codec": str(eff_codec),
                },
            )
        try:
            def _on_prog(snapshot: dict[str, Any]) -> None:
                live_snapshot = dict(snapshot)
                if live_snapshot.get("stage") in {None, "", "probing"}:
                    live_snapshot["stage"] = "running"
                if live_snapshot.get("phase") in {None, "", "probing"}:
                    live_snapshot["phase"] = live_snapshot["stage"]
                with self._lock:
                    if video_id in self._exec_preempt_ids:
                        live_snapshot["yielding"] = True
                    if video_id in self._entries:
                        self._entries[video_id]["progress"] = live_snapshot
                self._emit_event("execution_progress", {"video_id": video_id, **live_snapshot})

            if is_image:
                eff_model = self._resolve_model_for_runtime(
                    str(vc["model"]), video_id=video_id, video_name=video_name
                )
                with self._lock:
                    cur_entry = self._entries.get(video_id)
                    base_cfg = self._task_run_cfg(cur_entry) if cur_entry is not None else self.cfg
                run_cfg_dict = base_cfg.to_dict()
                run_cfg_dict["model"] = eff_model
                run_cfg_dict["noise"] = vc["noise"]
                run_cfg = config.AppConfig.from_dict(run_cfg_dict)
                backend = self._create_backend_with_fallback(
                    run_cfg, video_id=video_id, video_name=video_name
                )
                img_res = pipeline.execute_image(
                    source_path,
                    backend,
                    video_id=video_id,
                    scale=eff_scale_display,
                    output_format=vc["output_format"],
                    output_dir_override=source_path.parent,
                    cfg=run_cfg,
                    on_progress=_on_prog,
                    cancel_event=cancel_ev,
                    pause_event=pause_ev,
                )
                self.storage.save_receipt(
                    video_id,
                    {
                        "video_id": video_id,
                        "media_type": "image",
                        "workflow_mode": "image",
                        "output_path": str(img_res.output_path),
                        "input_size": list(img_res.input_size),
                        "output_size": list(img_res.output_size),
                        "scale": img_res.scale,
                        "output_format": img_res.output_format,
                        "elapsed_s": img_res.elapsed_s,
                        "execution_backend_spec": img_res.execution_backend_spec,
                        "media_evidence": img_res.media_evidence,
                    },
                )
                self._cleanup_task_temp(video_id, keep_thumbnail=True)
                ac_event: dict[str, Any] | None = None
                with self._lock:
                    if video_id in self._entries:
                        entry_for_clean = self._entries[video_id]
                        for key in ("cfr_path", "cfr_sha256", "cfr_fps"):
                            entry_for_clean.pop(key, None)
                        entry_for_clean["status"] = "completed"
                        entry_for_clean["output_path"] = str(img_res.output_path)
                        entry_for_clean["progress"] = {
                            "stage": "completed",
                            "phase": "completed",
                            "workflow_mode": "image",
                            "infer_done": 1,
                            "infer_total": 1,
                            "encode_done": 1,
                            "encode_total": 1,
                            "committed_frames": 1,
                            "resumable": False,
                            "checkpoint_bytes": 0,
                        }
                        self._save_queue_locked()
                        ac_event = self._check_after_complete_locked()
                self._sync_sleep_inhibition()
                self._emit_event(
                    "execution_completed",
                    {
                        "video_id": video_id,
                        "workflow_mode": "image",
                        "media_type": "image",
                        "output_path": str(img_res.output_path),
                        "elapsed_s": img_res.elapsed_s,
                    },
                )
                if ac_event is not None:
                    self._emit_event("after_complete_countdown", ac_event)
                self._record_activity(
                    "info",
                    f"图片超分完成：{img_res.output_path.name}（{img_res.output_size[0]}×{img_res.output_size[1]}，耗时 {img_res.elapsed_s:.1f}s）",
                    kind="success",
                    stage="超分",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.image_upscale_completed",
                    message_params={
                        "name": img_res.output_path.name,
                        "width": int(img_res.output_size[0]),
                        "height": int(img_res.output_size[1]),
                        "elapsed": f"{img_res.elapsed_s:.1f}",
                    },
                    detail=f"输出路径: {img_res.output_path}",
                )
            elif wf_mode == "direct_3stage":
                probed_source = self._ensure_probed(
                    video_id,
                    cancel_event=cancel_ev,
                    pause_event=pause_ev,
                )
                with self._lock:
                    cur_entry = self._entries.get(video_id)
                    if cur_entry is not None:
                        work_path, is_cfr = self._working_video_path(cur_entry)
                        base_cfg = self._task_run_cfg(cur_entry)
                    else:
                        work_path = source_path
                        is_cfr = False
                        base_cfg = self.cfg
                eff_model = self._resolve_model_for_runtime(
                    str(vc["model"]), video_id=video_id, video_name=video_name
                )
                run_cfg_dict = base_cfg.to_dict()
                run_cfg_dict["model"] = eff_model
                run_cfg_dict["noise"] = vc["noise"]
                run_cfg_dict["output_format"] = vc["output_format"]
                run_cfg = config.AppConfig.from_dict(run_cfg_dict)
                codec = vc["encoder_codec"]
                encoding = media.Encoding(
                    codec=codec,
                    crf=int(vc["crf"]),
                    cq=int(vc["nvenc_cq"]),
                    preset=str(
                        vc["preset"]
                        or (self.cfg.nvenc_preset if codec == "h264_nvenc" else self.cfg.x264_preset)
                    ),
                    refs=int(self.cfg.reference_frames),
                    b_frames=int(self.cfg.max_b_frames),
                    gop_seconds=int(self.cfg.gop_seconds),
                    threads=self.cfg.encoder_threads,
                )
                encoding, enc_fb_reason = media.resolve_encoding_with_fallback(encoding, run_cfg)
                if enc_fb_reason is not None:
                    self._record_activity(
                        "warn",
                        "当前环境不可用 NVENC，已自动使用 CPU libx264 编码",
                        stage="超分",
                        video_id=video_id,
                        video_name=video_name,
                        message_key="logs.msg.nvenc_fallback_cpu",
                        reason=enc_fb_reason,
                    )
                backend = self._create_backend_with_fallback(
                    run_cfg, video_id=video_id, video_name=video_name
                )
                # 默认输出到输入视频所在同级文件夹（保留 self.storage.output_dir / AppConfig.output_dir 供后续重新开放）
                direct_res = direct_pipeline.execute_direct(
                    work_path,
                    backend,
                    video_id=video_id,
                    reuse_cfg=reuse_cfg,
                    scale_override=scale_override,
                    encoding=encoding,
                    output_dir_override=source_path.parent,
                    mux_source_path=source_path if is_cfr else None,
                    cfg=run_cfg,
                    on_progress=_on_prog,
                    cancel_event=cancel_ev,
                    pause_event=pause_ev,
                    source=probed_source,
                )
                self.storage.save_receipt(
                    video_id,
                    {
                        "video_id": video_id,
                        "workflow_mode": "direct_3stage",
                        "output_path": str(direct_res.output_path),
                        "total_frames": direct_res.total_frames,
                        "infer_frames": direct_res.infer_frames,
                        "reuse_frames": direct_res.reuse_frames,
                        "exact_frames": direct_res.exact_frames,
                        "approximate_frames": direct_res.approximate_frames,
                        "reuse_rate": direct_res.reuse_rate,
                        "strategy": direct_res.strategy,
                        "strictness": direct_res.strictness,
                        "slow_ratio": direct_res.slow_ratio,
                        "elapsed_s": direct_res.elapsed_s,
                        "execution_backend_spec": direct_res.execution_backend_spec,
                        "media_evidence": direct_res.media_evidence,
                    },
                )
                with self._lock:
                    cur_clean = self._entries.get(video_id)
                self._cleanup_task_temp(video_id, keep_thumbnail=True, entry=cur_clean)
                ac_event = None
                with self._lock:
                    if video_id in self._entries:
                        entry_for_clean = self._entries[video_id]
                        for key in ("cfr_path", "cfr_sha256", "cfr_fps"):
                            entry_for_clean.pop(key, None)
                        entry_for_clean["status"] = "completed"
                        entry_for_clean["output_path"] = str(direct_res.output_path)
                        prev_prog = dict(entry_for_clean.get("progress") or {})
                        prev_prog.update(
                            {
                                "stage": "completed",
                                "workflow_mode": "direct_3stage",
                                "detect_done": direct_res.total_frames,
                                "detect_total": direct_res.total_frames,
                                "detect_state": "completed",
                                "waiting_infer_queue": False,
                                "detect_waiting": False,
                                "infer_done": direct_res.infer_frames,
                                "infer_total": direct_res.infer_frames,
                                "infer_total_provisional": False,
                                "encode_done": direct_res.total_frames,
                                "encode_total": direct_res.total_frames,
                                "committed_frames": direct_res.total_frames,
                                "resumable": False,
                                "checkpoint_bytes": 0,
                                "reuse_rate": direct_res.reuse_rate,
                                "exact_frames": direct_res.exact_frames,
                                "approximate_frames": direct_res.approximate_frames,
                            }
                        )
                        entry_for_clean["progress"] = prev_prog
                        self._save_queue_locked()
                        ac_event = self._check_after_complete_locked()
                self._sync_sleep_inhibition()
                self._emit_event(
                    "execution_completed",
                    {
                        "video_id": video_id,
                        "workflow_mode": "direct_3stage",
                        "output_path": str(direct_res.output_path),
                        "elapsed_s": direct_res.elapsed_s,
                    },
                )
                if ac_event is not None:
                    self._emit_event("after_complete_countdown", ac_event)
                self._record_activity(
                    "info",
                    f"封装校验完成，已输出成片：{direct_res.output_path.name}（复用率 {direct_res.reuse_rate * 100:.1f}%，耗时 {direct_res.elapsed_s:.1f}s）",
                    kind="success",
                    stage="封装校验",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.video_upscale_completed",
                    message_params={
                        "name": direct_res.output_path.name,
                        "rate": f"{direct_res.reuse_rate * 100:.1f}",
                        "elapsed": f"{direct_res.elapsed_s:.1f}",
                    },
                    detail=f"输出路径: {direct_res.output_path}",
                )
            else:
                if needs_auto_confirm:
                    self._ensure_probed(
                        video_id,
                        cancel_event=cancel_ev,
                        pause_event=pause_ev,
                    )
                    confirmed_resp: dict[str, Any] | None = None
                    with self._lock:
                        cur = self._entries.get(video_id)
                        if cur is None:
                            return
                        confirmed_resp = self._confirm_entry_locked(video_id, cur)
                        cur["status"] = "running"
                        plan = self.storage.load_plan(video_id)
                        self._save_queue_locked()
                    if confirmed_resp is not None:
                        self._emit_event("video_confirmed", confirmed_resp)
                elif not entry_probed:
                    self._ensure_probed(
                        video_id,
                        cancel_event=cancel_ev,
                        pause_event=pause_ev,
                    )
                assert plan is not None
                with self._lock:
                    cur_entry = self._entries.get(video_id)
                    if cur_entry is not None:
                        work_path, is_cfr = self._working_video_path(cur_entry)
                        base_cfg = self._task_run_cfg(cur_entry)
                    else:
                        work_path = source_path
                        is_cfr = False
                        base_cfg = self.cfg
                plan_codec = str((plan.get("execution_spec") or {}).get("encoder_codec") or vc["encoder_codec"])
                if plan_codec == "h264_nvenc":
                    nvenc_check = media.check_encoder("h264_nvenc", self.cfg)
                    if not nvenc_check.get("available"):
                        self._record_activity(
                            "warn",
                            "当前环境不可用 NVENC，已自动使用 CPU libx264 编码",
                            stage="超分",
                            video_id=video_id,
                            video_name=video_name,
                            message_key="logs.msg.nvenc_fallback_cpu",
                            reason=str(nvenc_check.get("detail") or ""),
                        )
                plan_exec = plan.get("execution_spec") or {}
                plan_model = str(plan_exec.get("model") or vc["model"])
                plan_noise = plan_exec.get("noise", vc["noise"])
                eff_model = self._resolve_model_for_runtime(
                    plan_model, video_id=video_id, video_name=video_name
                )
                run_cfg_dict = base_cfg.to_dict()
                run_cfg_dict["model"] = eff_model
                if plan_noise is not None:
                    run_cfg_dict["noise"] = int(plan_noise)
                run_cfg = config.AppConfig.from_dict(run_cfg_dict)
                backend = self._create_backend_with_fallback(
                    run_cfg, video_id=video_id, video_name=video_name
                )
                result = pipeline.execute_plan(
                    plan,
                    backend,
                    source_path_override=work_path if is_cfr else None,
                    mux_source_path=source_path if is_cfr else None,
                    cfg=run_cfg,
                    on_progress=_on_prog,
                    cancel_event=cancel_ev,
                    pause_event=pause_ev,
                )
                self.storage.save_receipt(
                    video_id,
                    {
                        "video_id": video_id,
                        "workflow_mode": "two_stage",
                        "analysis_id": result.analysis_id,
                        "output_path": str(result.output_path),
                        "total_frames": result.total_frames,
                        "infer_frames": result.infer_frames,
                        "reuse_frames": result.reuse_frames,
                        "reuse_rate": result.reuse_rate,
                        "elapsed_s": result.elapsed_s,
                        "execution_backend_spec": result.execution_backend_spec,
                        "media_evidence": result.media_evidence,
                    },
                )
                with self._lock:
                    cur_clean = self._entries.get(video_id)
                self._cleanup_task_temp(video_id, keep_thumbnail=True, entry=cur_clean)
                ac_event = None
                with self._lock:
                    if video_id in self._entries:
                        entry_for_clean = self._entries[video_id]
                        for key in ("cfr_path", "cfr_sha256", "cfr_fps"):
                            entry_for_clean.pop(key, None)
                        entry_for_clean["status"] = "completed"
                        entry_for_clean["output_path"] = str(result.output_path)
                        prev_prog = dict(entry_for_clean.get("progress") or {})
                        prev_prog.update(
                            {
                                "stage": "completed",
                                "workflow_mode": "two_stage",
                                "infer_done": result.infer_frames,
                                "infer_total": result.infer_frames,
                                "encode_done": result.total_frames,
                                "encode_total": result.total_frames,
                                "committed_frames": result.total_frames,
                                "resumable": False,
                                "checkpoint_bytes": 0,
                                "reuse_rate": result.reuse_rate,
                            }
                        )
                        entry_for_clean["progress"] = prev_prog
                        self._save_queue_locked()
                        ac_event = self._check_after_complete_locked()
                self._sync_sleep_inhibition()
                self._emit_event(
                    "execution_completed",
                    {
                        "video_id": video_id,
                        "workflow_mode": "two_stage",
                        "output_path": str(result.output_path),
                        "elapsed_s": result.elapsed_s,
                    },
                )
                if ac_event is not None:
                    self._emit_event("after_complete_countdown", ac_event)
                self._record_activity(
                    "info",
                    f"封装校验完成，已输出成片：{result.output_path.name}（复用率 {result.reuse_rate * 100:.1f}%，耗时 {result.elapsed_s:.1f}s）",
                    kind="success",
                    stage="封装校验",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.video_upscale_completed",
                    message_params={
                        "name": result.output_path.name,
                        "rate": f"{result.reuse_rate * 100:.1f}",
                        "elapsed": f"{result.elapsed_s:.1f}",
                    },
                    detail=f"输出路径: {result.output_path}",
                )
        except PausedError:
            summary = self._find_exec_ckpt(video_id, workflow_mode=wf_mode)
            saved_frames = summary["committed_frames"] if summary else 0
            old_done_ev: threading.Event | None = None
            with self._lock:
                cur = self._entries.get(video_id)
                is_preempt = video_id in self._exec_preempt_ids
                is_user_pause = video_id in self._exec_user_pause_ids or self._shutdown_requested
                cur_cancel_ev = self._exec_cancel_events.get(video_id)
                is_cancelled = cur_cancel_ev is not None and cur_cancel_ev.is_set()
                self._exec_preempt_ids.discard(video_id)
                self._exec_user_pause_ids.discard(video_id)
                if cur is not None:
                    prog = dict(cur.get("progress") or {})
                    prog.pop("yielding", None)
                    if summary is not None:
                        prog.update(
                            {
                                "committed_frames": summary["committed_frames"],
                                "committed_gops": summary["committed_gops"],
                                "resume_from_frame": summary["resume_from_frame"],
                                "resumable": True,
                                "checkpoint_bytes": summary["checkpoint_bytes"],
                            }
                        )
                    if is_preempt and not is_user_pause and not is_cancelled:
                        cur["status"] = "queued_exec"
                        prog["stage"] = "queued_exec"
                        prog["phase"] = "queued_exec"
                        cur["progress"] = prog
                        old_done_ev = self._exec_done_events.get(video_id)
                        self._exec_cancel_events[video_id] = threading.Event()
                        self._exec_pause_events[video_id] = threading.Event()
                        self._exec_discard_checkpoint[video_id] = False
                        self._exec_done_events[video_id] = threading.Event()
                        requeued = True
                        self._save_queue_locked()
                        self._exec_cond.notify_all()
                        payload = self._to_item_response(cur)
                    else:
                        cur["status"] = "paused"
                        prog["stage"] = "paused"
                        cur["progress"] = prog
                        self._save_queue_locked()
                        payload = {"video_id": video_id, **self._checkpoint_fields(cur)}
                else:
                    payload = {"video_id": video_id}
            if requeued:
                if old_done_ev is not None:
                    old_done_ev.set()
                self._emit_event("video_updated", payload)
                self._record_activity(
                    "warn",
                    f"超分已保存 {saved_frames} 帧断点并让位，等待插队任务完成后自动续跑",
                    stage="超分",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.exec_yielded",
                    message_params={"frames": int(saved_frames)},
                )
            else:
                self._emit_event("video_paused", payload)
                self._record_activity(
                    "warn",
                    f"执行已暂停（已保存 {saved_frames} 帧断点）",
                    stage="超分",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.exec_paused",
                    message_params={"frames": int(saved_frames)},
                )
        except CancelledError:
            discard = self._exec_discard_checkpoint.get(video_id, True)
            if discard:
                self._clear_task_checkpoints(video_id)
            was_present = False
            with self._lock:
                if video_id in self._entries:
                    was_present = True
                    cur = self._entries[video_id]
                    cur["status"] = "cancelled"
                    if discard:
                        prog = dict(cur.get("progress") or {})
                        prog.update(
                            {
                                "stage": "cancelled",
                                "committed_frames": 0,
                                "committed_gops": 0,
                                "resume_from_frame": None,
                                "resumable": False,
                                "checkpoint_bytes": 0,
                            }
                        )
                        cur["progress"] = prog
                    self._save_queue_locked()
            if was_present:
                self._emit_event("execution_cancelled", {"video_id": video_id, "discarded_checkpoint": discard})
                self._record_activity(
                    "info",
                    "已取消执行（已清理断点）" if discard else "已取消执行（已保留断点）",
                    stage="超分",
                    video_id=video_id,
                    video_name=video_name,
                    message_key="logs.msg.exec_cancelled_cleared" if discard else "logs.msg.exec_cancelled_kept",
                )
        except Exception as exc:
            raw_stage = getattr(exc, "stage", None)
            stage_label = map_stage_label(raw_stage, fallback="超分")
            stage_key = map_stage_key(raw_stage, fallback="logs.stage.upscale")
            if isinstance(exc, DiskSpaceError) or is_enospc(exc):
                e_sum = self._find_exec_ckpt(video_id, workflow_mode=wf_mode)
                has_saved = (e_sum is not None and int(e_sum.get("committed_frames") or 0) > 0) or (
                    isinstance(exc, DiskSpaceError) and bool(exc.progress_saved)
                )
                self._halt_queue_for_disk_space(
                    video_id,
                    stage_label=stage_label,
                    stage_key=stage_key,
                    video_name=video_name,
                    exc=exc,
                    progress_saved=has_saved,
                    wf_mode=wf_mode,
                )
                return
            reason_key, reason_params, reason = classify_user_error(exc, stage=stage_label)
            detail = format_error_detail(exc, stage=raw_stage or "超分")
            with self._lock:
                if video_id in self._entries:
                    self._entries[video_id]["status"] = "failed"
                    self._entries[video_id]["error"] = str(exc)
                    self._entries[video_id]["error_reason"] = reason
                    self._entries[video_id]["error_reason_key"] = reason_key
                    self._entries[video_id]["error_reason_params"] = reason_params or None
                    self._entries[video_id]["error_stage"] = stage_label
                    self._entries[video_id]["error_stage_key"] = stage_key
                    self._entries[video_id]["error_detail"] = detail
                    self._save_queue_locked()
            self._emit_event("error", {"video_id": video_id, "stage": "execute", "error": str(exc), "reason": reason})
            self._record_activity(
                "error",
                "任务执行失败",
                stage=stage_label,
                stage_key=stage_key,
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.exec_failed",
                reason=reason,
                reason_key=reason_key,
                reason_params=reason_params or None,
                detail=detail,
            )
        finally:
            if not requeued:
                with self._lock:
                    self._exec_preempt_ids.discard(video_id)
                    self._exec_user_pause_ids.discard(video_id)
                    self._exec_cancel_events.pop(video_id, None)
                    self._exec_pause_events.pop(video_id, None)
                    self._exec_discard_checkpoint.pop(video_id, None)
                    ev = self._exec_done_events.pop(video_id, None)
                    if ev is not None:
                        ev.set()
            self._sync_sleep_inhibition()

    def start_video(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            wf_mode = self._effective_video_config(entry)["workflow_mode"]
            if wf_mode == "two_stage":
                if not entry.get("confirmed") or self.storage.load_plan(video_id) is None:
                    raise ConflictError("未确认映射前禁止启动第二阶段超分与编码")
            if entry["status"] in {"running", "queued_exec"}:
                raise ConflictError("该视频已在运行或排队中")
            if entry["status"] in {"analyzing", "queued_analyze"}:
                raise ConflictError("该视频正在预分析中，请先完成确认或取消分析")
            if entry["status"] == "paused":
                return self.resume_video(video_id)
            self._exec_preempt_ids.discard(video_id)
            self._exec_user_pause_ids.discard(video_id)
            self._exec_cancel_events[video_id] = threading.Event()
            self._exec_pause_events[video_id] = threading.Event()
            self._exec_discard_checkpoint[video_id] = False
            self._exec_done_events[video_id] = threading.Event()
            entry["status"] = "queued_exec"
            self._had_active_exec = True
            cancelled_ac = self._cancel_after_complete_locked("task_started")
            entry["error"] = None
            self._save_queue_locked()
            self._ensure_exec_worker()
            self._exec_cond.notify_all()
            resp = self._to_item_response(entry)
        if cancelled_ac is not None:
            self._emit_event("after_complete_cancelled", cancelled_ac)
        self._emit_event("video_updated", resp)
        msg = "已进入三异步直跑执行队列" if wf_mode == "direct_3stage" else "已进入第二阶段执行队列"
        return {
            "started_ids": [video_id],
            "started_exec_ids": [video_id],
            "started_analyze_ids": [],
            "message": msg,
        }

    def start_queue(self) -> dict[str, Any]:
        started_exec_ids: list[str] = []
        started_analyze_ids: list[str] = []
        auto_confirmed: list[dict[str, Any]] = []
        with self._lock:
            for vid, entry in self._entries.items():
                vc = self._effective_video_config(entry)
                wf_mode = vc["workflow_mode"]
                exec_eligible = False
                if wf_mode == "direct_3stage":
                    exec_eligible = entry["status"] in {
                        "queued",
                        "analyzed",
                        "confirmed",
                        "paused",
                        "cancelled",
                        "failed",
                    }
                elif entry.get("confirmed") and entry["status"] in {"confirmed", "paused", "cancelled", "failed"}:
                    exec_eligible = self.storage.load_plan(vid) is not None
                elif (
                    wf_mode == "two_stage"
                    and vc["strategy"] == "off"
                    and not entry.get("confirmed")
                    and entry["status"] in {"queued", "cancelled", "failed"}
                ):
                    # 防卡死：two_stage + strategy=="off" 无待复查帧，批量启动时自动确认并进入执行队列
                    # 若尚未完成包级深度探测，推迟到执行 Worker 中先探测再自动确认，避免阻塞入队/启动请求
                    if self._is_entry_probed(entry):
                        auto_confirmed.append(self._confirm_entry_locked(vid, entry))
                    exec_eligible = True
                if exec_eligible:
                    self._exec_preempt_ids.discard(vid)
                    self._exec_user_pause_ids.discard(vid)
                    self._exec_cancel_events[vid] = threading.Event()
                    self._exec_pause_events[vid] = threading.Event()
                    self._exec_discard_checkpoint[vid] = False
                    self._exec_done_events[vid] = threading.Event()
                    entry["status"] = "queued_exec"
                    entry["error"] = None
                    started_exec_ids.append(vid)
                elif self._eligible_for_batch_analyze(entry):
                    self._enqueue_analyze_locked(vid)
                    started_analyze_ids.append(vid)
            if not started_exec_ids and not started_analyze_ids:
                raise ConflictError("队列中没有可启动的视频任务")
            if started_exec_ids:
                self._had_active_exec = True
            cancelled_ac = self._cancel_after_complete_locked("task_started")
            self._save_queue_locked()
            if started_exec_ids:
                self._ensure_exec_worker()
                self._exec_cond.notify_all()
        if cancelled_ac is not None:
            self._emit_event("after_complete_cancelled", cancelled_ac)
        for confirmed_resp in auto_confirmed:
            self._emit_event("video_confirmed", confirmed_resp)
        for vid in started_analyze_ids:
            self._emit_event("analysis_queued", {"video_id": vid})
        return {
            "started_ids": started_exec_ids,
            "started_exec_ids": started_exec_ids,
            "started_analyze_ids": started_analyze_ids,
            "message": (
                f"已提交 {len(started_exec_ids)} 个执行任务、"
                f"{len(started_analyze_ids)} 个串行预分析任务"
            ),
        }

    def pause_queue(self) -> dict[str, Any]:
        paused_analyze_ids: list[str] = []
        paused_exec_ids: list[str] = []
        with self._lock:
            target_items = [
                (vid, entry["status"])
                for vid, entry in self._entries.items()
                if entry["status"] in {"analyzing", "queued_analyze", "running", "queued_exec"}
            ]
            # 原子置位全部暂停与用户暂停标记，确保正在让位的任务不会抢跑或退回 queued
            for vid, st in target_items:
                if st in {"analyzing", "queued_analyze"}:
                    self._analyze_preempt_ids.discard(vid)
                    self._analyze_user_pause_ids.add(vid)
                    ev = self._analyze_pause_events.get(vid)
                    if ev is not None:
                        ev.set()
                else:
                    self._exec_preempt_ids.discard(vid)
                    self._exec_user_pause_ids.add(vid)
                    ev = self._exec_pause_events.get(vid)
                    if ev is not None:
                        ev.set()
        for vid, prev_status in target_items:
            try:
                self.pause_video(vid)
                if prev_status in {"analyzing", "queued_analyze"}:
                    paused_analyze_ids.append(vid)
                else:
                    paused_exec_ids.append(vid)
            except ConflictError:
                pass
        if paused_exec_ids or paused_analyze_ids:
            with self._lock:
                if not self._has_exec_active_locked():
                    self._had_active_exec = False
            self._sync_sleep_inhibition()
            self._record_activity(
                "warn",
                f"已发起全局暂停（超分 {len(paused_exec_ids)} 个，预分析 {len(paused_analyze_ids)} 个）",
                stage="系统",
                message_key="logs.msg.global_paused",
                message_params={"exec_count": len(paused_exec_ids), "analyze_count": len(paused_analyze_ids)},
            )
        return {
            "paused_ids": paused_exec_ids + paused_analyze_ids,
            "paused_exec_ids": paused_exec_ids,
            "paused_analyze_ids": paused_analyze_ids,
            "message": f"已请求暂停 {len(paused_exec_ids)} 个超分任务、{len(paused_analyze_ids)} 个预分析任务",
        }

    def reorder_queue(self, video_ids: list[str]) -> dict[str, Any]:
        """按新顺序重排队列并持久化；仅在同队列就绪任务插队到运行中任务前面时触发自动让位。"""
        preempted_exec_ids: list[str] = []
        preempted_analyze_ids: list[str] = []
        updated_responses: list[dict[str, Any]] = []
        preempt_notes: list[tuple[str, str, str]] = []
        with self._lock:
            current_items = list(self._entries.items())
            if not current_items:
                return {
                    "video_ids": [],
                    "preempted_ids": [],
                    "preempted_exec_ids": [],
                    "preempted_analyze_ids": [],
                }

            # 1. 已完成（completed）条目固定在原位置，不参与重排
            completed_slots: dict[int, tuple[str, dict[str, Any]]] = {}
            movable_map: dict[str, dict[str, Any]] = {}
            for idx, (vid, entry) in enumerate(current_items):
                if entry.get("status") == "completed":
                    completed_slots[idx] = (vid, entry)
                else:
                    movable_map[vid] = entry

            # 2. 构造新的可移动顺序：先放请求中出现的可移动项（去重），再保留并发新增但未出现在请求中的项
            ordered_movable: list[tuple[str, dict[str, Any]]] = []
            seen: set[str] = set()
            for vid in video_ids:
                if vid in seen or vid not in movable_map:
                    continue
                seen.add(vid)
                ordered_movable.append((vid, movable_map[vid]))
            for vid, entry in movable_map.items():
                if vid not in seen:
                    ordered_movable.append((vid, entry))

            # 3. 将已完成项插回其原始索引位置
            rebuilt: list[tuple[str, dict[str, Any]]] = []
            movable_iter = iter(ordered_movable)
            total_len = len(current_items)
            for idx in range(total_len):
                if idx in completed_slots:
                    rebuilt.append(completed_slots[idx])
                else:
                    rebuilt.append(next(movable_iter))
            # 防御性兜底
            for leftover in movable_iter:
                rebuilt.append(leftover)

            self._entries = dict(rebuilt)
            ordered_ids = [vid for vid, _ in rebuilt]
            self._save_queue_locked()

            # 4. 同队列插队检测（严禁跨队列误伤）
            running_idx = next(
                (i for i, (_, e) in enumerate(rebuilt) if e.get("status") == "running"),
                -1,
            )
            if running_idx > 0:
                has_exec_ahead = any(
                    e.get("status") == "queued_exec" for _, e in rebuilt[:running_idx]
                )
                if has_exec_ahead:
                    run_vid, run_entry = rebuilt[running_idx]
                    ev = self._exec_pause_events.get(run_vid)
                    if ev is not None and run_vid not in self._exec_user_pause_ids:
                        if run_vid not in self._exec_preempt_ids:
                            self._exec_preempt_ids.add(run_vid)
                            prog = dict(run_entry.get("progress") or {})
                            prog["yielding"] = True
                            run_entry["progress"] = prog
                            ev.set()
                            preempted_exec_ids.append(run_vid)
                            updated_responses.append(self._to_item_response(run_entry))
                            preempt_notes.append((run_vid, run_entry.get("name") or run_vid, "超分"))

            analyzing_idx = next(
                (i for i, (_, e) in enumerate(rebuilt) if e.get("status") == "analyzing"),
                -1,
            )
            if analyzing_idx > 0:
                has_analyze_ahead = any(
                    e.get("status") == "queued_analyze" for _, e in rebuilt[:analyzing_idx]
                )
                if has_analyze_ahead:
                    ana_vid, ana_entry = rebuilt[analyzing_idx]
                    ev = self._analyze_pause_events.get(ana_vid)
                    if ev is not None and ana_vid not in self._analyze_user_pause_ids:
                        if ana_vid not in self._analyze_preempt_ids:
                            self._analyze_preempt_ids.add(ana_vid)
                            prog = dict(ana_entry.get("progress") or {})
                            prog["yielding"] = True
                            ana_entry["progress"] = prog
                            ev.set()
                            preempted_analyze_ids.append(ana_vid)
                            updated_responses.append(self._to_item_response(ana_entry))
                            preempt_notes.append((ana_vid, ana_entry.get("name") or ana_vid, "预分析"))

            self._exec_cond.notify_all()
            self._analyze_cond.notify_all()

        preempted_ids = preempted_exec_ids + preempted_analyze_ids
        self._emit_event(
            "queue_reordered",
            {
                "video_ids": ordered_ids,
                "preempted_ids": preempted_ids,
                "preempted_exec_ids": preempted_exec_ids,
                "preempted_analyze_ids": preempted_analyze_ids,
            },
        )
        for resp in updated_responses:
            self._emit_event("video_updated", resp)
        for p_vid, p_name, p_stage in preempt_notes:
            self._record_activity(
                "warn",
                f"检测到同队列插队，正在保存断点让位",
                stage=p_stage,
                video_id=p_vid,
                video_name=p_name,
                message_key="logs.msg.preempt_yielding",
            )
        return {
            "video_ids": ordered_ids,
            "preempted_ids": preempted_ids,
            "preempted_exec_ids": preempted_exec_ids,
            "preempted_analyze_ids": preempted_analyze_ids,
        }

    def cancel_queue(self, *, discard_checkpoint: bool = True) -> dict[str, Any]:
        cancelled_ids: list[str] = []
        cancelled_entries: dict[str, dict[str, Any]] = {}
        skipped_completed_ids: list[str] = []
        wait_events: list[threading.Event] = []
        # 阶段 1：在同一把锁内清空让位/暂停标记、置位全部取消信号、移除所有未完成条目并落盘，避免 Worker 抢跑拉起排队任务
        with self._lock:
            self._analyze_preempt_ids.clear()
            self._analyze_user_pause_ids.clear()
            self._exec_preempt_ids.clear()
            self._exec_user_pause_ids.clear()
            for vid, entry in list(self._entries.items()):
                status = entry["status"]
                if status == "completed":
                    skipped_completed_ids.append(vid)
                    continue
                cancelled_ids.append(vid)
                self._cancel_recalc_locked(vid)
                self._recalc_tokens.pop(vid, None)
                if status == "analyzing":
                    self._analyze_discard_checkpoint[vid] = True
                    a_ev = self._analyze_cancel_events.get(vid)
                    if a_ev is not None:
                        a_ev.set()
                    done_ev = self._analyze_done_events.get(vid)
                    if done_ev is not None:
                        wait_events.append(done_ev)
                else:
                    a_ev = self._analyze_cancel_events.pop(vid, None)
                    if a_ev is not None:
                        a_ev.set()
                    self._analyze_pause_events.pop(vid, None)
                    self._analyze_discard_checkpoint.pop(vid, None)
                    done_ev = self._analyze_done_events.pop(vid, None)
                    if done_ev is not None:
                        done_ev.set()
                if status == "running":
                    self._exec_discard_checkpoint[vid] = True
                    e_ev = self._exec_cancel_events.get(vid)
                    if e_ev is not None:
                        e_ev.set()
                    done_ev = self._exec_done_events.get(vid)
                    if done_ev is not None:
                        wait_events.append(done_ev)
                else:
                    e_ev = self._exec_cancel_events.pop(vid, None)
                    if e_ev is not None:
                        e_ev.set()
                    self._exec_pause_events.pop(vid, None)
                    self._exec_discard_checkpoint.pop(vid, None)
                    done_ev = self._exec_done_events.pop(vid, None)
                    if done_ev is not None:
                        done_ev.set()
                cancelled_entries[vid] = entry
                self._entries.pop(vid, None)
                self._media_cache.pop(vid, None)
            if cancelled_ids:
                self._save_queue_locked()
            self._analyze_cond.notify_all()
            self._exec_cond.notify_all()
        # 阶段 2：锁外统一等待活跃 Worker 退出并清理缓存、断点与任务临时目录，最后广播单条批量事件
        if wait_events:
            deadline = time.monotonic() + 8.0
            for done_ev in wait_events:
                remaining = max(0.05, deadline - time.monotonic())
                done_ev.wait(timeout=remaining)
        for vid in cancelled_ids:
            self._cleanup_task_temp(vid, keep_thumbnail=False, entry=cancelled_entries.get(vid))
        with self._lock:
            if not self._has_exec_active_locked():
                self._had_active_exec = False
        self._sync_sleep_inhibition()
        if cancelled_ids:
            self._emit_event(
                "queue_cancelled",
                {
                    "cancelled_ids": cancelled_ids,
                    "removed_ids": cancelled_ids,
                    "skipped_completed_ids": skipped_completed_ids,
                    "reason": "cancelled",
                },
            )
            self._record_activity(
                "info",
                f"已批量取消 {len(cancelled_ids)} 个未完成任务并清理断点与临时文件（保留 {len(skipped_completed_ids)} 个已完成任务，未删原片与成片）",
                stage="系统",
                message_key="logs.msg.batch_cancelled",
                message_params={"cancelled": len(cancelled_ids), "kept": len(skipped_completed_ids)},
            )
        return {
            "cancelled_ids": cancelled_ids,
            "removed_ids": cancelled_ids,
            "skipped_completed_ids": skipped_completed_ids,
            "discarded_checkpoint": True,
            "message": f"已取消并移除 {len(cancelled_ids)} 个未完成任务，已清理临时文件与断点（保留 {len(skipped_completed_ids)} 个已完成任务）",
        }

    def clear_completed(self) -> dict[str, Any]:
        completed_entries: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            completed_ids = [vid for vid, entry in self._entries.items() if entry["status"] == "completed"]
            for vid in completed_ids:
                removed_entry = self._entries.pop(vid, None)
                if removed_entry is not None:
                    completed_entries.append((vid, removed_entry))
                self._media_cache.pop(vid, None)
            if completed_ids:
                self._save_queue_locked()
        for vid, removed_entry in completed_entries:
            self._cleanup_task_temp(vid, keep_thumbnail=False, entry=removed_entry)
            self._emit_event("video_removed", {"video_id": vid})
        if completed_ids:
            self._record_activity(
                "info",
                f"已清除 {len(completed_ids)} 个已完成项（未删原片与成片）",
                stage="入队",
                message_key="logs.msg.cleared_completed",
                message_params={"count": len(completed_ids)},
            )
        return {"cleared_ids": completed_ids, "count": len(completed_ids)}

    def has_active_tasks(self) -> bool:
        with self._lock:
            return any(
                entry["status"] in {"analyzing", "queued_analyze", "running", "queued_exec", "recalculating"}
                for entry in self._entries.values()
            )

    def shutdown(self, *, mode: str = "pause", timeout: float = 5.0) -> None:
        wait_events: list[threading.Event] = []
        with self._lock:
            self._shutdown_requested = True
            for vid in list(self._recalc_tokens.keys()):
                self._cancel_recalc_locked(vid)
            active_analyze = [
                vid
                for vid, entry in self._entries.items()
                if entry["status"] in {"analyzing", "queued_analyze"}
            ]
            active_exec = [
                vid
                for vid, entry in self._entries.items()
                if entry["status"] in {"running", "queued_exec"}
            ]
            for vid in active_analyze:
                self._analyze_preempt_ids.discard(vid)
                self._analyze_user_pause_ids.add(vid)
                if mode == "cancel":
                    self._analyze_discard_checkpoint[vid] = True
                    ev = self._analyze_cancel_events.get(vid)
                else:
                    ev = self._analyze_pause_events.get(vid)
                if ev is not None:
                    ev.set()
                done_ev = self._analyze_done_events.get(vid)
                if done_ev is not None:
                    wait_events.append(done_ev)
            for vid in active_exec:
                self._exec_preempt_ids.discard(vid)
                self._exec_user_pause_ids.add(vid)
                if mode == "cancel":
                    self._exec_discard_checkpoint[vid] = True
                    ev = self._exec_cancel_events.get(vid)
                else:
                    ev = self._exec_pause_events.get(vid)
                if ev is not None:
                    ev.set()
                done_ev = self._exec_done_events.get(vid)
                if done_ev is not None:
                    wait_events.append(done_ev)
            self._analyze_cond.notify_all()
            self._exec_cond.notify_all()
        deadline = time.monotonic() + max(0.5, timeout)
        for done_ev in wait_events:
            remaining = max(0.05, deadline - time.monotonic())
            done_ev.wait(timeout=remaining)
        self.frame_images.close(release_pool=False)
        self.decoder_pool.close()
        self._sleep_inhibitor.close()

    def pause_video(self, video_id: str) -> dict[str, Any]:
        emit_event_name: str | None = None
        event_payload: dict[str, Any] = {}
        with self._lock:
            entry = self._entry_or_raise(video_id)
            status = entry["status"]
            if status in {"paused", "paused_analyze"}:
                return self.get_status(video_id)
            if status in {"analyzing", "queued_analyze"}:
                self._analyze_preempt_ids.discard(video_id)
                self._analyze_user_pause_ids.add(video_id)
                ev = self._analyze_pause_events.get(video_id)
                if ev is not None:
                    ev.set()
                if status == "queued_analyze":
                    entry["status"] = "paused_analyze"
                    prog = dict(entry.get("progress") or {})
                    prog["phase"] = "paused_analyze"
                    prog.pop("yielding", None)
                    entry["progress"] = prog
                    self._save_queue_locked()
                    emit_event_name = "analysis_paused"
                    event_payload = {"video_id": video_id, **self._checkpoint_fields(entry)}
                resp = self.get_status(video_id)
            elif status in {"running", "queued_exec"}:
                self._exec_preempt_ids.discard(video_id)
                self._exec_user_pause_ids.add(video_id)
                ev = self._exec_pause_events.get(video_id)
                if ev is not None:
                    ev.set()
                if status == "queued_exec":
                    entry["status"] = "paused"
                    prog = dict(entry.get("progress") or {})
                    prog["stage"] = "paused"
                    prog.pop("yielding", None)
                    entry["progress"] = prog
                    self._save_queue_locked()
                    emit_event_name = "video_paused"
                    event_payload = {"video_id": video_id, **self._checkpoint_fields(entry)}
                resp = self.get_status(video_id)
            elif status in {"queued", "confirmed"}:
                eff = self._effective_video_config(entry)
                if status == "queued" and eff["workflow_mode"] == "two_stage" and eff["strategy"] != "off":
                    self._analyze_preempt_ids.discard(video_id)
                    self._analyze_user_pause_ids.add(video_id)
                    entry["status"] = "paused_analyze"
                    prog = dict(entry.get("progress") or {})
                    prog["phase"] = "paused_analyze"
                    prog.pop("yielding", None)
                    entry["progress"] = prog
                    self._save_queue_locked()
                    emit_event_name = "analysis_paused"
                    event_payload = {"video_id": video_id, **self._checkpoint_fields(entry)}
                else:
                    self._exec_preempt_ids.discard(video_id)
                    self._exec_user_pause_ids.add(video_id)
                    entry["status"] = "paused"
                    prog = dict(entry.get("progress") or {})
                    prog["stage"] = "paused"
                    prog.pop("yielding", None)
                    entry["progress"] = prog
                    self._save_queue_locked()
                    emit_event_name = "video_paused"
                    event_payload = {"video_id": video_id, **self._checkpoint_fields(entry)}
                resp = self.get_status(video_id)
            else:
                raise ConflictError(f"当前状态 ({status}) 不支持暂停")
        if emit_event_name is not None:
            with self._lock:
                if not self._has_exec_active_locked():
                    self._had_active_exec = False
            self._sync_sleep_inhibition()
            self._emit_event(emit_event_name, event_payload)
            vname = self._video_name_of(video_id)
            if emit_event_name == "analysis_paused":
                self._record_activity(
                    "warn",
                    "已暂停排队中的预分析任务",
                    stage="预分析",
                    video_id=video_id,
                    video_name=vname,
                    message_key="logs.msg.queued_analyze_paused",
                )
            elif emit_event_name == "video_paused":
                self._record_activity(
                    "warn",
                    "已暂停排队中的超分任务",
                    stage="超分",
                    video_id=video_id,
                    video_name=vname,
                    message_key="logs.msg.queued_exec_paused",
                )
        return resp

    def resume_video(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            status = entry["status"]
            wf_mode = self._effective_video_config(entry)["workflow_mode"]
            if status in {"running", "queued_exec", "analyzing", "queued_analyze"}:
                raise ConflictError("该视频已在运行或排队中")

            # 预分析断点恢复路径（也支持重试在 CFR 转换或预分析阶段失败的任务）
            vc_cur = self._effective_video_config(entry)
            has_a_ckpt = self._inspect_analysis_ckpt(video_id) is not None
            retry_pre_stage = (
                status == "failed"
                and wf_mode == "two_stage"
                and not entry.get("confirmed")
                and vc_cur["strategy"] != "off"
            )
            if status == "paused_analyze" or retry_pre_stage or (
                status == "cancelled" and wf_mode == "two_stage" and not entry.get("confirmed") and has_a_ckpt
            ):
                self._enqueue_analyze_locked(video_id)
                self._save_queue_locked()
                event_payload = {"video_id": video_id, **self._checkpoint_fields(entry)}
                emit_kind = "analysis_resumed"
                msg = "已从预分析断点恢复并进入串行预分析队列"
            else:
                if wf_mode == "two_stage":
                    if not entry.get("confirmed") or self.storage.load_plan(video_id) is None:
                        raise ConflictError("未确认映射前禁止恢复第二阶段执行")
                    allowed_statuses = {"paused", "confirmed", "failed", "cancelled"}
                else:
                    allowed_statuses = {"paused", "queued", "analyzed", "confirmed", "failed", "cancelled"}
                if status not in allowed_statuses:
                    raise ConflictError(f"当前状态 ({status}) 不支持恢复")
                self._exec_preempt_ids.discard(video_id)
                self._exec_user_pause_ids.discard(video_id)
                self._exec_cancel_events[video_id] = threading.Event()
                self._exec_pause_events[video_id] = threading.Event()
                self._exec_discard_checkpoint[video_id] = False
                self._exec_done_events[video_id] = threading.Event()
                entry["status"] = "queued_exec"
                entry["error"] = None
                entry["error_reason"] = None
                entry["error_stage"] = None
                entry["error_detail"] = None
                self._save_queue_locked()
                self._ensure_exec_worker()
                self._exec_cond.notify_all()
                event_payload = {"video_id": video_id, **self._checkpoint_fields(entry)}
                emit_kind = "video_resumed"
                msg = "已从检查点恢复并进入三异步执行队列" if wf_mode == "direct_3stage" else "已从检查点恢复并进入第二阶段执行队列"
            vname = entry.get("name") or video_id
            if emit_kind == "video_resumed":
                self._had_active_exec = True
            cancelled_ac = self._cancel_after_complete_locked("task_resumed")
        if cancelled_ac is not None:
            self._emit_event("after_complete_cancelled", cancelled_ac)
        self._emit_event(emit_kind, event_payload)
        if emit_kind == "analysis_resumed":
            saved = event_payload.get("analysis_committed_frames") or 0
            self._record_activity(
                "info",
                f"从预分析断点恢复续扫（已存 {saved} 帧）",
                stage="预分析",
                video_id=video_id,
                video_name=vname,
                message_key="logs.msg.resume_analyze_queued",
                message_params={"frames": int(saved)},
            )
        else:
            saved = event_payload.get("committed_frames") or 0
            self._record_activity(
                "info",
                f"从断点恢复执行（已存 {saved} 帧）",
                stage="超分",
                video_id=video_id,
                video_name=vname,
                message_key="logs.msg.resume_exec_queued",
                message_params={"frames": int(saved)},
            )
        return {
            "started_ids": [video_id] if emit_kind == "video_resumed" else [],
            "started_exec_ids": [video_id] if emit_kind == "video_resumed" else [],
            "started_analyze_ids": [video_id] if emit_kind == "analysis_resumed" else [],
            "message": msg,
        }

    def cancel_video(self, video_id: str, *, discard_checkpoint: bool = True) -> dict[str, Any]:
        wait_events: list[threading.Event] = []
        with self._lock:
            entry = self._entry_or_raise(video_id)
            status = entry["status"]
            if status == "completed":
                raise ConflictError("已完成任务不可取消")
            wf_mode = self._effective_video_config(entry)["workflow_mode"]
            vname = entry.get("name") or video_id
            self._cancel_recalc_locked(video_id)
            self._analyze_preempt_ids.discard(video_id)
            self._analyze_user_pause_ids.discard(video_id)
            self._analyze_discard_checkpoint[video_id] = True
            a_ev = self._analyze_cancel_events.get(video_id)
            if a_ev is not None:
                a_ev.set()
            if status == "analyzing":
                done_ev = self._analyze_done_events.get(video_id)
                if done_ev is not None:
                    wait_events.append(done_ev)
            self._exec_preempt_ids.discard(video_id)
            self._exec_user_pause_ids.discard(video_id)
            self._exec_discard_checkpoint[video_id] = True
            e_ev = self._exec_cancel_events.get(video_id)
            if e_ev is not None:
                e_ev.set()
            if status == "running":
                done_ev = self._exec_done_events.get(video_id)
                if done_ev is not None:
                    wait_events.append(done_ev)
            self._entries.pop(video_id, None)
            self._media_cache.pop(video_id, None)
            self._save_queue_locked()
            self._analyze_cond.notify_all()
            self._exec_cond.notify_all()
        for done_ev in wait_events:
            done_ev.wait(timeout=8.0)
        self._cleanup_task_temp(video_id, keep_thumbnail=False, entry=entry)
        with self._lock:
            if not self._has_exec_active_locked():
                self._had_active_exec = False
        self._sync_sleep_inhibition()
        self._emit_event("video_removed", {"video_id": video_id, "reason": "cancelled"})
        stage_label = "预分析" if status in {"queued_analyze", "analyzing", "paused_analyze"} else "超分"
        self._record_activity(
            "info",
            "已取消任务并清理断点与临时文件（已移出队列，未删原片与成片）",
            stage=stage_label,
            video_id=video_id,
            video_name=vname,
            message_key="logs.msg.task_cancelled_removed",
        )
        return {
            "video_id": video_id,
            "status": "cancelled",
            "confirmed": False,
            "removed": True,
            "workflow_mode": wf_mode,
            "committed_frames": 0,
            "committed_gops": 0,
            "resume_from_frame": None,
            "resumable": False,
            "paused_stage": None,
            "analysis_committed_frames": 0,
            "analysis_resumable": False,
            "analysis_checkpoint_bytes": 0,
            "active_transport": None,
            "checkpoint_bytes": 0,
            "progress": {},
            "output_path": None,
            "error": None,
            "error_reason": None,
            "error_reason_key": None,
            "error_reason_params": None,
            "error_stage": None,
            "error_stage_key": None,
            "error_detail": None,
        }

    def get_status(self, video_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entry_or_raise(video_id)
            wf_mode = self._effective_video_config(entry)["workflow_mode"]
            return {
                "video_id": video_id,
                "status": entry["status"],
                "confirmed": bool(entry.get("confirmed", False)),
                "workflow_mode": wf_mode,
                **self._checkpoint_fields(entry),
                "yielding": self._is_entry_yielding_locked(video_id),
                "progress": entry.get("progress") or {},
                "output_path": entry.get("output_path"),
                "error": entry.get("error"),
                **self._error_fields(entry),
            }

    def _resolve_model_for_runtime(
        self,
        requested_model: str,
        *,
        video_id: str | None = None,
        video_name: str | None = None,
    ) -> str:
        eff_model, _meta, fb_reason = resolve_available_model(
            requested_model,
            self.cfg.resolved_models_dir(),
        )
        if fb_reason is not None:
            LOG.warning("%s", fb_reason)
            self._record_activity(
                "warn",
                fb_reason,
                stage="超分",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.model_fallback",
                message_params={"requested": requested_model, "selected": eff_model},
                reason=fb_reason,
            )
        return eff_model

    def _create_backend_with_fallback(
        self,
        run_cfg: config.AppConfig,
        *,
        video_id: str | None = None,
        video_name: str | None = None,
    ) -> UpscaleBackend:
        """创建超分后端；若已保存的 config.device 在硬件变动后失效，记录警告并安全回退到自动选卡。"""
        backend = self.backend_factory(run_cfg)
        if run_cfg.device is None or not isinstance(backend, Video2XBackend):
            return backend
        try:
            backend.select_device()
            return backend
        except DeviceSelectionError as exc:
            LOG.warning("已保存的推理设备索引 %s 失效（%s），将自动回退到默认选卡", run_cfg.device, exc)
            fb_dict = run_cfg.to_dict()
            fb_dict["device"] = None
            fb_cfg = config.AppConfig.from_dict(fb_dict)
            fb_backend = self.backend_factory(fb_cfg)
            fb_info = ""
            if isinstance(fb_backend, Video2XBackend):
                fb_idx, fb_hw = fb_backend.select_device()
                fb_info = f"[{fb_idx}] {fb_hw.get('name', 'GPU')}"
            msg = (
                f"已保存的推理设备索引 {run_cfg.device} 失效，已自动回退到 {fb_info}"
                if fb_info
                else f"已保存的推理设备索引 {run_cfg.device} 失效，已自动回退到默认设备"
            )
            self._record_activity(
                "warn",
                msg,
                stage="超分",
                video_id=video_id,
                video_name=video_name,
                message_key="logs.msg.device_fallback_to" if fb_info else "logs.msg.device_fallback_default",
                message_params=(
                    {"device": str(run_cfg.device), "fallback": fb_info}
                    if fb_info
                    else {"device": str(run_cfg.device)}
                ),
                reason=str(exc),
            )
            return fb_backend

    def system_check(self, *, run_smoke_test: bool = False) -> dict[str, Any]:
        def _probe_bin(exe: str) -> dict[str, Any]:
            resolved = shutil.which(exe) or (exe if Path(exe).is_file() else None)
            if not resolved:
                return {"available": False, "path": None, "version": None}
            try:
                out = command([resolved, "-version"], timeout=10).decode("utf-8", "replace").splitlines()[0]
                return {"available": True, "path": resolved, "version": out}
            except Exception as exc:
                return {"available": False, "path": resolved, "version": str(exc)}

        ffmpeg_info = _probe_bin(self.cfg.ffmpeg_bin)
        ffprobe_info = _probe_bin(self.cfg.ffprobe_bin)
        encoders = {
            "libx264": media.check_encoder("libx264", self.cfg),
            "h264_nvenc": media.check_encoder("h264_nvenc", self.cfg),
        }
        nvenc_available = bool(encoders["h264_nvenc"]["available"])
        gpus, _nvidia_err = safe_query_nvidia_gpus(self.cfg.nvidia_smi_bin)

        device_warning: str | None = None
        try:
            backend = self.backend_factory(self.cfg)
            v2x_info = backend.check(run_smoke_test=run_smoke_test)
        except DeviceSelectionError as exc:
            if self.cfg.device is not None:
                raw_dev_err = str(exc)
                fb_dict = self.cfg.to_dict()
                fb_dict["device"] = None
                fb_cfg = config.AppConfig.from_dict(fb_dict)
                try:
                    fb_backend = self.backend_factory(fb_cfg)
                    v2x_info = fb_backend.check(run_smoke_test=run_smoke_test)
                    fb_idx = v2x_info.get("selected_device")
                    fb_sel = v2x_info.get("selected_device_info") or {}
                    fb_name = fb_sel.get("name") or (v2x_info.get("gpu") or {}).get("name") or "默认设备"
                    device_warning = (
                        f"已保存的推理设备索引 {self.cfg.device} 不可用，已自动回退到 [{fb_idx}] {fb_name}，请在设置中重新确认推理设备"
                    )
                    v2x_info["device_fallback"] = {
                        "requested_device": self.cfg.device,
                        "selected_device": fb_idx,
                        "reason": raw_dev_err,
                    }
                    self._record_activity(
                        "warn",
                        device_warning,
                        stage="系统",
                        message_key="logs.msg.system_device_fallback",
                        message_params={
                            "device": str(self.cfg.device),
                            "fallback_index": str(fb_idx),
                            "fallback_name": str(fb_name),
                        },
                        reason=raw_dev_err,
                    )
                except Exception as fb_exc:
                    device_warning = raw_dev_err
                    v2x_info = {"available": False, "error": str(fb_exc)}
            else:
                device_warning = str(exc)
                v2x_info = {"available": False, "error": str(exc)}
        except Exception as exc:
            v2x_info = {"available": False, "error": str(exc)}

        vulkan_devices = list(v2x_info.get("vulkan_devices") or [])
        selected_device = v2x_info.get("selected_device_info")
        if selected_device is None and vulkan_devices:
            selected_device = next((d for d in vulkan_devices if d.get("selected")), None)

        models_info = discover_models(self.cfg.resolved_models_dir())
        model_groups = build_model_groups(models_info)
        ok = (
            bool(ffmpeg_info["available"])
            and bool(ffprobe_info["available"])
            and bool(encoders["libx264"]["available"])
            and bool(v2x_info.get("available"))
        )
        if not ok:
            missing: list[str] = []
            if not ffmpeg_info["available"]:
                missing.append("FFmpeg")
            if not ffprobe_info["available"]:
                missing.append("FFprobe")
            if not encoders["libx264"]["available"]:
                missing.append("libx264")
            if not v2x_info.get("available"):
                missing.append("Video2X")
            detail_parts = []
            if v2x_info.get("error"):
                detail_parts.append(str(v2x_info["error"]))
            self._record_activity(
                "error",
                "环境自检发现异常",
                stage="系统",
                message_key="logs.msg.system_check_failed",
                reason=f"以下必要组件不可用：{'、'.join(missing)}",
                reason_key="logs.reason.missing_components",
                reason_params={"components": ", ".join(missing)},
                detail=format_error_detail("\n".join(detail_parts), stage="环境自检") if detail_parts else None,
            )
        elif (
            isinstance(gpus, list)
            and gpus
            and (selected_device is None or selected_device.get("vendor") == "NVIDIA")
        ):
            sel_dev_id = selected_device.get("device_id") if isinstance(selected_device, dict) else None
            target_nv = next(
                (g for g in gpus if sel_dev_id and isinstance(g.get("device_id"), int) and hex(g["device_id"]) == sel_dev_id),
                gpus[0],
            )
            if "free_mib" in target_nv:
                free_mib = int(target_nv["free_mib"])
                if free_mib < self.cfg.min_free_vram_mib:
                    self._record_activity(
                        "warn",
                        f"GPU 当前可用显存偏低：{free_mib} MiB",
                        stage="系统",
                        message_key="logs.msg.low_vram_warning",
                        message_params={"free_mib": free_mib},
                        reason=f"低于建议阈值 {self.cfg.min_free_vram_mib} MiB（{target_nv.get('name', 'GPU')}）",
                        reason_key="logs.reason.low_vram",
                        reason_params={
                            "min_mib": int(self.cfg.min_free_vram_mib),
                            "gpu": str(target_nv.get("name", "GPU")),
                        },
                    )
        return {
            "ok": ok,
            "app_version": version.get_current_version(),
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "ffmpeg": ffmpeg_info,
            "ffprobe": ffprobe_info,
            "encoders": encoders,
            "gpus": gpus,
            "vulkan_devices": vulkan_devices,
            "selected_device": selected_device,
            "nvenc_available": nvenc_available,
            "device_warning": device_warning,
            "video2x": v2x_info,
            "models": models_info,
            "model_groups": model_groups,
            "config_exists": bool(self.config_path is not None and self.config_path.is_file()),
        }
