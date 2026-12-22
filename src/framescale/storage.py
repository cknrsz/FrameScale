"""跨平台本地持久化存储、任务锁、分析/执行规范拆分与原子输出发布。"""
from __future__ import annotations

import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from framescale.common import (
    DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    LOG,
    DiskSpaceError,
    MediaError,
    atomic_record,
    copy_synced,
    ensure_disk_space,
    identity,
    is_enospc,
    load_record,
    safe_replace,
    safe_unlink,
)

TASK_RE = re.compile(r"[a-f0-9]{64}\Z")


@contextmanager
def writer_lock(lock_dir: Path, key: str):
    """跨平台非阻塞独占文件锁：Windows 用 msvcrt，POSIX 用 fcntl。"""
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"lock-{identity(key)[:24]}.lock"
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise MediaError(f"当前目录已有进程正在占用任务锁：{key}") from exc
            try:
                yield
            finally:
                lock_file.seek(0)
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise MediaError(f"当前目录已有进程正在占用任务锁：{key}") from exc
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def build_analysis_spec(
    *,
    source_sha256: str,
    source_format: dict[str, Any],
    frames: int,
    reuse_spec: dict[str, Any],
    mapping_sha256: str,
) -> dict[str, Any]:
    """构建平台无关、版本化的第一阶段分析规范（不含任何本地二进制或 GPU 信息）。"""
    return {
        "schema_version": 4,
        "source_sha256": source_sha256,
        "source_format": source_format,
        "frames": frames,
        "reuse": reuse_spec,
        "mapping_sha256": mapping_sha256,
    }


def build_confirmed_plan(
    *,
    video_id: str,
    source_path: str,
    source_size: int,
    source_sha256: str,
    analysis_spec: dict[str, Any],
    mapping: list[list[Any]],
    execution_spec: dict[str, Any],
    output_spec: dict[str, Any],
) -> dict[str, Any]:
    """构建可跨平台（Windows -> Colab Linux）导出执行的确认任务包 plan.json。"""
    analysis_id = identity(analysis_spec)
    return {
        "plan_version": 1,
        "confirmed": True,
        "confirmed_at": datetime.now(timezone.utc).isoformat(),
        "video_id": video_id,
        "source_path": source_path,
        "source_size": source_size,
        "source_sha256": source_sha256,
        "analysis_id": analysis_id,
        "analysis_spec": analysis_spec,
        "execution_spec": execution_spec,
        "output_spec": output_spec,
        "mapping": mapping,
    }


def publish_output(
    staged_file: Path,
    output_dir: Path,
    preferred_name: str,
    *,
    reserve_bytes: int = 0,
) -> Path:
    """原子发布最终输出成片（严禁删除用户原视频）。"""
    if not staged_file.is_file() or staged_file.stat().st_size == 0:
        raise MediaError(f"待发布的成片不存在或为空：{staged_file}")
    output_dir.mkdir(parents=True, exist_ok=True)
    size = staged_file.stat().st_size
    ensure_disk_space(
        output_dir,
        size,
        reserve_bytes,
        safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
        label="输出目录",
    )

    preferred = output_dir / preferred_name
    stem, suffix = preferred.stem, preferred.suffix
    candidate = preferred
    version = 1
    while candidate.exists():
        candidate = output_dir / f"{stem}_{version}{suffix}"
        version += 1

    part_path = output_dir / f".{candidate.name}.{uuid.uuid4().hex}.part"
    try:
        copy_synced(staged_file, part_path)
        if part_path.stat().st_size != size:
            raise MediaError(f"成片写入后大小不匹配：{part_path}")
        if candidate.exists():
            # 若竞态导致冲突，再递增一次版本后缀
            while candidate.exists():
                candidate = output_dir / f"{stem}_{version}{suffix}"
                version += 1
        safe_replace(part_path, candidate)
        LOG.info("成片已原子发布：%s (%s B)", candidate, size)
        return candidate
    except OSError as exc:
        if is_enospc(exc):
            raise DiskSpaceError(
                f"输出目录空间不足：{output_dir}（{exc}）",
                target_path=str(output_dir),
                progress_saved=True,
            ) from exc
        raise
    finally:
        safe_unlink(part_path)


class LocalStorage:
    """管理本地任务轻量状态目录（data_dir）与重型临时目录（temp_dir）。"""

    _LIGHTWEIGHT_KEEP = frozenset({"meta.json", "thumbnail.jpg", "execution_receipt.json"})

    def __init__(
        self,
        data_dir: Path,
        output_dir: Path,
        temp_dir: Path | None = None,
        *,
        task_temp_roots: dict[str, Path] | None = None,
    ) -> None:
        self.data_dir = data_dir.resolve()
        self.output_dir = output_dir.resolve()
        self.temp_dir = temp_dir.expanduser().resolve() if temp_dir is not None else (self.data_dir / "temp")
        self.tasks_dir = self.data_dir / "tasks"
        self.runtime_dir = self.data_dir / "runtime"
        self.logs_dir = self.data_dir / "logs"
        self.temp_tasks_dir = self.temp_dir / "tasks"
        self.temp_runtime_dir = self.temp_dir / "runtime"
        self._task_temp_roots: dict[str, Path] = (
            {k: Path(v).expanduser().resolve() for k, v in task_temp_roots.items()}
            if task_temp_roots
            else {}
        )
        for folder in (
            self.data_dir,
            self.tasks_dir,
            self.runtime_dir,
            self.logs_dir,
            self.temp_dir,
            self.temp_tasks_dir,
            self.temp_runtime_dir,
            self.output_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)

    def bind_task_temp_dir(self, video_id: str, temp_root: Path | str) -> Path:
        resolved = Path(temp_root).expanduser().resolve()
        self._task_temp_roots[video_id] = resolved
        return resolved

    def unbind_task_temp_dir(self, video_id: str) -> None:
        self._task_temp_roots.pop(video_id, None)

    def copy_task_temp_bindings(self) -> dict[str, Path]:
        return dict(self._task_temp_roots)

    def task_temp_root(self, video_id: str) -> Path:
        return self._task_temp_roots.get(video_id, self.temp_dir)

    def task_temp_dir(self, video_id: str) -> Path:
        return self.task_temp_root(video_id) / "tasks" / video_id

    def ensure_task_temp_dir(self, video_id: str) -> Path:
        directory = self.task_temp_dir(video_id)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def task_dir(self, video_id: str) -> Path:
        return self.tasks_dir / video_id

    def ensure_task_dir(self, video_id: str) -> Path:
        directory = self.task_dir(video_id)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def meta_path(self, video_id: str) -> Path:
        return self.task_dir(video_id) / "meta.json"

    def thumbnail_path(self, video_id: str) -> Path:
        return self.task_dir(video_id) / "thumbnail.jpg"

    def vs_prev_path(self, video_id: str) -> Path:
        primary = self.task_temp_dir(video_id) / "vs_prev.npz"
        if primary.is_file():
            return primary
        legacy = self.task_dir(video_id) / "vs_prev.npz"
        return legacy if legacy.is_file() else primary

    def analysis_json_path(self, video_id: str) -> Path:
        primary = self.task_temp_dir(video_id) / "analysis.json"
        if primary.is_file():
            return primary
        legacy = self.task_dir(video_id) / "analysis.json"
        return legacy if legacy.is_file() else primary

    def analysis_arrays_path(self, video_id: str) -> Path:
        primary = self.task_temp_dir(video_id) / "analysis_arrays.npz"
        if primary.is_file():
            return primary
        legacy = self.task_dir(video_id) / "analysis_arrays.npz"
        return legacy if legacy.is_file() else primary

    def plan_path(self, video_id: str) -> Path:
        primary = self.task_temp_dir(video_id) / "plan.json"
        if primary.is_file():
            return primary
        legacy = self.task_dir(video_id) / "plan.json"
        return legacy if legacy.is_file() else primary

    def receipt_path(self, video_id: str) -> Path:
        return self.task_dir(video_id) / "execution_receipt.json"

    def cache_dir(self, video_id: str) -> Path:
        primary = self.task_temp_dir(video_id) / "cache"
        if primary.exists():
            return primary
        legacy = self.task_dir(video_id) / "cache"
        return legacy if legacy.exists() else primary

    def analysis_checkpoint_dir(self, video_id: str) -> Path:
        primary = self.task_temp_dir(video_id) / "analysis_checkpoint"
        if primary.exists():
            return primary
        legacy = self.task_dir(video_id) / "analysis_checkpoint"
        return legacy if legacy.exists() else primary

    def exec_checkpoint_dir(self, video_id: str) -> Path:
        primary = self.task_temp_dir(video_id) / "exec_checkpoint"
        if primary.exists():
            return primary
        legacy = self.task_dir(video_id) / "exec_checkpoint"
        return legacy if legacy.exists() else primary

    def cfr_video_path(self, video_id: str) -> Path:
        return self.task_temp_dir(video_id) / "cfr.mp4"

    def preview_mjpg_path(self, video_id: str) -> Path:
        return self.task_temp_dir(video_id) / "preview.mjpg"

    def preview_idx_path(self, video_id: str) -> Path:
        return self.task_temp_dir(video_id) / "preview_idx.bin"

    def save_meta(self, video_id: str, data: dict[str, Any]) -> None:
        atomic_record(self.meta_path(video_id), data)

    def load_meta(self, video_id: str) -> dict[str, Any] | None:
        return load_record(self.meta_path(video_id))

    def save_analysis(self, video_id: str, summary: dict[str, Any]) -> None:
        self.ensure_task_temp_dir(video_id)
        atomic_record(self.task_temp_dir(video_id) / "analysis.json", summary)

    def load_analysis(self, video_id: str) -> dict[str, Any] | None:
        return load_record(self.analysis_json_path(video_id))

    def save_plan(self, video_id: str, plan: dict[str, Any]) -> Path:
        self.ensure_task_temp_dir(video_id)
        path = self.task_temp_dir(video_id) / "plan.json"
        atomic_record(path, plan)
        return path

    def load_plan(self, video_id: str) -> dict[str, Any] | None:
        return load_record(self.plan_path(video_id))

    def invalidate_plan(self, video_id: str) -> None:
        safe_unlink(self.task_temp_dir(video_id) / "plan.json")
        safe_unlink(self.task_dir(video_id) / "plan.json")

    def save_receipt(self, video_id: str, receipt: dict[str, Any]) -> Path:
        path = self.receipt_path(video_id)
        atomic_record(path, receipt)
        return path

    @staticmethod
    def _rmtree_retry(directory: Path) -> None:
        if not directory.exists():
            return
        for attempt in range(6):
            shutil.rmtree(directory, ignore_errors=True)
            if not directory.exists():
                return
            if os.name != "nt" or attempt == 5:
                break
            time.sleep(0.05)

    def delete_task_temp(
        self,
        video_id: str,
        *,
        keep_thumbnail: bool = True,
        extra_paths: list[Path] | None = None,
    ) -> None:
        """彻底清理指定任务的全部临时文件与缓存，可选保留队列缩略图。"""
        for extra in extra_paths or ():
            try:
                safe_unlink(extra)
                safe_unlink(extra.with_name(f"{extra.stem}.part{extra.suffix}"))
            except OSError:
                pass
        # 清理绑定的临时目录与当前默认临时目录中的该任务子目录
        temp_targets = {self.task_temp_dir(video_id), self.temp_tasks_dir / video_id}
        for target in temp_targets:
            self._rmtree_retry(target)
        # 兼容清理可能遗留在轻量 data_dir/tasks/<id> 下的重型文件
        light_dir = self.task_dir(video_id)
        if light_dir.is_dir():
            keep_names = self._LIGHTWEIGHT_KEEP if keep_thumbnail else frozenset()
            for child in list(light_dir.iterdir()):
                if child.name in keep_names:
                    continue
                if child.is_dir():
                    self._rmtree_retry(child)
                else:
                    try:
                        safe_unlink(child)
                    except OSError:
                        pass
            if not keep_thumbnail:
                self._rmtree_retry(light_dir)
        if not keep_thumbnail:
            self.unbind_task_temp_dir(video_id)

    def delete_task_dir(self, video_id: str) -> None:
        self.delete_task_temp(video_id, keep_thumbnail=False)
