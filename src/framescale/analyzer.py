"""第一阶段（Analyze & Confirm）核心模块：全片预分析、受控帧缓存、可中断重算与按需抽帧。

本模块严格不依赖 Video2X / GPU 超分后端，仅使用 FFmpeg、NumPy 与 Pillow。
"""
from __future__ import annotations

import os
import queue
import shutil
import struct
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np

from framescale import config
from framescale import media
from framescale import reuse
from framescale.common import (
    DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    LOG,
    CancelledError,
    DiskSpaceError,
    MediaError,
    PausedError,
    atomic_bytes,
    atomic_record,
    ensure_disk_space,
    identity,
    is_enospc,
    load_record,
    phase,
    safe_replace,
)
from framescale.storage import LocalStorage, build_analysis_spec

ANALYSIS_CKPT_DIRNAME = "analysis_checkpoint"
ANALYSIS_CKPT_MANIFEST = "manifest.json"
ANALYSIS_CKPT_ROWS = "rows.bin"
ANALYSIS_CKPT_FRAMES = "partial_unique_frames.bin"
ANALYSIS_CKPT_SCHEMA_VERSION = 3
# (prev_block: float64, offset: int64, flags: uint8)
# prev_block 保留 float64 精度，确保断点续扫与一次性扫描逐位一致
_ROW_STRUCT = struct.Struct("<dqB")
_FLAG_PREV_EXACT = 1

VS_PREV_SCHEMA_VERSION = 2


def load_vs_prev(
    video_id: str,
    storage: LocalStorage,
    *,
    expected_frames: int | None = None,
) -> tuple[np.ndarray, np.ndarray] | None:
    """加载 schema v2 的一维 vs_prev 数组 (prev_block_mae float64, prev_exact bool)。"""
    vs_prev_path = storage.vs_prev_path(video_id)
    if not vs_prev_path.is_file():
        return None
    try:
        with np.load(vs_prev_path) as vp:
            if "schema_version" not in vp.files or int(vp["schema_version"][0]) != VS_PREV_SCHEMA_VERSION:
                return None
            if "prev_block_mae" not in vp.files or "prev_exact" not in vp.files:
                return None
            prev_block = np.ascontiguousarray(vp["prev_block_mae"].astype(np.float64).copy())
            prev_exact = np.ascontiguousarray(vp["prev_exact"].astype(bool).copy())
    except Exception:
        return None
    if len(prev_block) != len(prev_exact):
        return None
    if expected_frames is not None and len(prev_block) != expected_frames:
        return None
    return prev_block, prev_exact


def compute_analysis_checkpoint_key(
    *,
    source_sha256: str,
    frames: int,
    size: tuple[int, int],
    reuse_cfg: reuse.ReuseConfig,
) -> str:
    """生成预分析断点兼容性签名（绑定源文件、分辨率、帧数、算法版本与阈值配置）。

    仅用于 analysis_checkpoint 匹配与防混拼，不影响 analysis_spec / analysis_id 格式。
    """
    return identity(
        {
            "analysis_ckpt_schema": ANALYSIS_CKPT_SCHEMA_VERSION,
            "source_sha256": source_sha256,
            "frames": frames,
            "size": [int(size[0]), int(size[1])],
            "reuse": reuse_cfg.spec_dict(),
        }
    )[:24]


def clear_analysis_checkpoint(task_dir: Path) -> None:
    ckpt_dir = task_dir / ANALYSIS_CKPT_DIRNAME
    if ckpt_dir.exists():
        shutil.rmtree(ckpt_dir, ignore_errors=True)


def inspect_analysis_checkpoint(task_dir: Path) -> dict[str, Any] | None:
    """只读检查单个任务的预分析断点摘要（自动忽略旧版本/旧策略断点）。"""
    ckpt_dir = task_dir / ANALYSIS_CKPT_DIRNAME
    try:
        manifest = load_record(ckpt_dir / ANALYSIS_CKPT_MANIFEST)
        if not manifest:
            return None
        if int(manifest.get("schema_version") or 0) != ANALYSIS_CKPT_SCHEMA_VERSION:
            return None
        if manifest.get("algorithm") not in set(reuse.ALGORITHM_VERSIONS.values()):
            return None
        strategy = manifest.get("strategy")
        if strategy not in reuse.ALGORITHM_VERSIONS:
            return None
        committed = int(manifest.get("committed_frames") or 0)
        total = int(manifest.get("total_frames") or 0)
        if committed <= 0 or total <= 0 or committed >= total:
            return None
        rows_path = ckpt_dir / ANALYSIS_CKPT_ROWS
        if not rows_path.is_file():
            return None
        rows_size = rows_path.stat().st_size
        if rows_size < committed * _ROW_STRUCT.size:
            return None
        total_bytes = rows_size
        for name in (ANALYSIS_CKPT_MANIFEST, ANALYSIS_CKPT_FRAMES):
            p = ckpt_dir / name
            if p.is_file():
                total_bytes += p.stat().st_size
    except OSError:
        return None
    return {
        "analysis_key": manifest.get("analysis_key"),
        "revision": int(manifest.get("revision") or 1),
        "strategy": strategy,
        "committed_frames": committed,
        "total_frames": total,
        "checkpoint_bytes": total_bytes,
    }


class FrameCacheManager:
    """受控磁盘帧缓存管理器（按唯一非字节重复帧去重存储，支持全局容量上限与 LRU 淘汰）。"""

    def __init__(self, storage: LocalStorage, max_cache_gib: float) -> None:
        self.storage = storage
        self.max_bytes = max(0, int(max_cache_gib * (1024**3)))
        self.index_path = storage.data_dir / "cache_index.json"
        self._lock = threading.Lock()
        self._pinned: dict[str, int] = {}
        self._touch_times: dict[str, float] = {}
        self._offsets_cache: dict[str, tuple[int, int, np.ndarray]] = {}
        self._missing_cache: set[str] = set()

    @contextmanager
    def pin_video(self, video_id: str):
        """在复查/重算/读帧期间锁定缓存，防止其他视频分析触发 LRU 淘汰误删。"""
        with self._lock:
            self._pinned[video_id] = self._pinned.get(video_id, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                remaining = self._pinned.get(video_id, 1) - 1
                if remaining <= 0:
                    self._pinned.pop(video_id, None)
                else:
                    self._pinned[video_id] = remaining

    def _is_pinned_locked(self, video_id: str) -> bool:
        return self._pinned.get(video_id, 0) > 0

    def _load_index(self) -> dict[str, Any]:
        data = load_record(self.index_path)
        if data is None or not isinstance(data.get("entries"), dict):
            return {"entries": {}}
        return data

    def _save_index(self, index: dict[str, Any]) -> None:
        atomic_record(self.index_path, index)

    def _evict_entry_locked(self, index: dict[str, Any], video_id: str) -> None:
        index["entries"].pop(video_id, None)
        self._offsets_cache.pop(video_id, None)
        self._touch_times.pop(video_id, None)
        self._missing_cache.add(video_id)
        cache_dir = self.storage.cache_dir(video_id)
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)

    def evict_video(self, video_id: str) -> None:
        with self._lock:
            index = self._load_index()
            self._evict_entry_locked(index, video_id)
            self._save_index(index)

    def _ensure_room_locked(self, index: dict[str, Any], needed_bytes: int, exclude_video_id: str) -> bool:
        if self.max_bytes <= 0 or needed_bytes > self.max_bytes:
            return False
        entries = index["entries"]
        total = sum(int(item.get("bytes", 0)) for vid, item in entries.items() if vid != exclude_video_id)
        if total + needed_bytes <= self.max_bytes:
            return True
        # 按 last_access 从旧到新淘汰其他未被锁定使用的视频缓存
        victims = sorted(
            (
                (vid, item)
                for vid, item in entries.items()
                if vid != exclude_video_id and not self._is_pinned_locked(vid)
            ),
            key=lambda kv: float(kv[1].get("last_access", 0.0)),
        )
        for vid, item in victims:
            self._evict_entry_locked(index, vid)
            total -= int(item.get("bytes", 0))
            if total + needed_bytes <= self.max_bytes:
                return True
        return total + needed_bytes <= self.max_bytes

    def register_cache(self, video_id: str, total_bytes: int, frame_count: int) -> None:
        with self._lock:
            index = self._load_index()
            self._ensure_room_locked(index, total_bytes, video_id)
            index["entries"][video_id] = {
                "bytes": int(total_bytes),
                "frames": int(frame_count),
                "last_access": time.time(),
            }
            self._offsets_cache.pop(video_id, None)
            self._missing_cache.discard(video_id)
            self._touch_times[video_id] = time.monotonic()
            self._save_index(index)

    def touch(self, video_id: str, min_interval_s: float = 15.0) -> None:
        now_mono = time.monotonic()
        with self._lock:
            last = self._touch_times.get(video_id)
            if min_interval_s > 0 and last is not None and (now_mono - last) < min_interval_s:
                return
            index = self._load_index()
            if video_id in index["entries"]:
                index["entries"][video_id]["last_access"] = time.time()
                self._touch_times[video_id] = now_mono
                self._save_index(index)

    def _load_offsets_cached(self, video_id: str) -> np.ndarray | None:
        with self._lock:
            if video_id in self._missing_cache:
                return None
        off_path = self.storage.cache_dir(video_id) / "frame_offsets.npy"
        try:
            st = off_path.stat()
        except OSError:
            with self._lock:
                self._offsets_cache.pop(video_id, None)
                self._missing_cache.add(video_id)
            return None
        sig = (st.st_mtime_ns, st.st_size)
        with self._lock:
            cached = self._offsets_cache.get(video_id)
            if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]
        try:
            arr = np.load(off_path)
        except Exception:
            return None
        with self._lock:
            self._missing_cache.discard(video_id)
            self._offsets_cache[video_id] = (sig[0], sig[1], arr)
        return arr

    def get_frame_offset(self, video_id: str, frame_idx: int) -> int | None:
        offsets = self._load_offsets_cached(video_id)
        if offsets is None or not 0 <= frame_idx < len(offsets):
            return None
        return int(offsets[frame_idx])

    def has_cache(self, video_id: str, expected_frames: int) -> bool:
        with self._lock:
            if video_id in self._missing_cache:
                return False
        cache_dir = self.storage.cache_dir(video_id)
        bin_path = cache_dir / "unique_frames.bin"
        off_path = cache_dir / "frame_offsets.npy"
        if not bin_path.is_file() or not off_path.is_file():
            with self._lock:
                self._offsets_cache.pop(video_id, None)
                self._missing_cache.add(video_id)
            return False
        offsets = self._load_offsets_cached(video_id)
        return offsets is not None and len(offsets) == expected_frames

    def read_frame_with_offset(self, video_id: str, frame_idx: int, frame_size: int) -> tuple[bytes, int] | None:
        with self._lock:
            if video_id in self._missing_cache:
                return None
        with self.pin_video(video_id):
            offsets = self._load_offsets_cached(video_id)
            if offsets is None:
                return None
            cache_dir = self.storage.cache_dir(video_id)
            bin_path = cache_dir / "unique_frames.bin"
            if not bin_path.is_file():
                with self._lock:
                    self._offsets_cache.pop(video_id, None)
                    self._missing_cache.add(video_id)
                return None
            if not 0 <= frame_idx < len(offsets):
                return None
            try:
                offset = int(offsets[frame_idx])
                with bin_path.open("rb") as f:
                    f.seek(offset)
                    data = f.read(frame_size)
                if len(data) != frame_size:
                    return None
                self.touch(video_id)
                return data, offset
            except OSError:
                return None

    def read_frame(self, video_id: str, frame_idx: int, frame_size: int) -> bytes | None:
        item = self.read_frame_with_offset(video_id, frame_idx, frame_size)
        return item[0] if item is not None else None

    def iter_frames(self, video_id: str, expected_frames: int, frame_size: int) -> Iterator[bytes]:
        with self.pin_video(video_id):
            cache_dir = self.storage.cache_dir(video_id)
            bin_path = cache_dir / "unique_frames.bin"
            off_path = cache_dir / "frame_offsets.npy"
            offsets = np.load(off_path)
            if len(offsets) != expected_frames:
                raise MediaError("帧缓存索引与视频帧数不一致")
            self.touch(video_id)
            last_offset = -1
            last_frame: bytes | None = None
            with bin_path.open("rb") as f:
                for offset in offsets.tolist():
                    if offset == last_offset and last_frame is not None:
                        yield last_frame
                        continue
                    f.seek(offset)
                    data = f.read(frame_size)
                    if len(data) != frame_size:
                        raise MediaError("帧缓存数据损坏或截断")
                    last_offset = offset
                    last_frame = data
                    yield data


class _CacheWriter:
    """分析阶段同步写入唯一帧缓存；超过上限则自动回退放弃缓存。"""

    def __init__(self, manager: FrameCacheManager, video_id: str, frame_count: int, frame_size: int) -> None:
        self.manager = manager
        self.video_id = video_id
        self.frame_size = frame_size
        self.cache_dir = manager.storage.cache_dir(video_id)
        self.enabled = manager.max_bytes >= frame_size and frame_count > 0
        self.aborted = not self.enabled
        self.offsets = np.zeros(frame_count, dtype=np.int64) if self.enabled else None
        self.written_bytes = 0
        self.last_offset = 0
        self._bin_tmp = self.cache_dir / "unique_frames.bin.tmp"
        self._off_tmp = self.cache_dir / "frame_offsets.npy.tmp"
        self._fp = None
        if self.enabled:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._fp = self._bin_tmp.open("wb")

    def write(self, index: int, frame: bytes, is_exact_prev: bool) -> None:
        if self.aborted or self._fp is None or self.offsets is None:
            return
        if is_exact_prev and index > 0:
            self.offsets[index] = self.last_offset
            return
        projected = self.written_bytes + self.frame_size
        if projected > self.manager.max_bytes:
            LOG.info(
                "视频 %s 唯一帧缓存将超过上限 (%s B > %s B)，回退为按需流式重算",
                self.video_id,
                projected,
                self.manager.max_bytes,
            )
            self.abort()
            return
        self._fp.write(frame)
        self.last_offset = self.written_bytes
        self.offsets[index] = self.last_offset
        self.written_bytes = projected

    def abort(self) -> None:
        self.aborted = True
        if self._fp is not None:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None
        self._bin_tmp.unlink(missing_ok=True)
        self._off_tmp.unlink(missing_ok=True)
        self.manager.evict_video(self.video_id)

    def finalize(self) -> bool:
        if self.aborted or self._fp is None or self.offsets is None:
            self.abort()
            return False
        try:
            self._fp.flush()
            self._fp.close()
            self._fp = None
            with self._off_tmp.open("wb") as off_f:
                np.save(off_f, self.offsets)
            # 先为全局索引腾出空间再原子替换
            with self.manager._lock:
                idx_data = self.manager._load_index()
                if not self.manager._ensure_room_locked(idx_data, self.written_bytes, self.video_id):
                    self.abort()
                    return False
                self.manager._save_index(idx_data)
            safe_replace(self._bin_tmp, self.cache_dir / "unique_frames.bin")
            safe_replace(self._off_tmp, self.cache_dir / "frame_offsets.npy")
            self.manager.register_cache(self.video_id, self.written_bytes, len(self.offsets))
            return True
        except Exception:
            self.abort()
            return False


def _save_analysis_artifacts(
    *,
    video_id: str,
    source_sha256: str,
    source: media.Media,
    reuse_cfg: reuse.ReuseConfig,
    result: reuse.ClassificationResult,
    storage: LocalStorage,
    revision: int,
    cached_frames_available: bool,
) -> dict[str, Any]:
    mapping = result.mapping_pairs()
    mapping_sha256 = identity(mapping)
    source_format = {
        "size": list(source.size),
        "fps": str(source.fps),
        "format": source.stream["pix_fmt"],
        "colors": source.colors,
        "sar": source.stream.get("sample_aspect_ratio"),
    }
    analysis_spec = build_analysis_spec(
        source_sha256=source_sha256,
        source_format=source_format,
        frames=source.frames,
        reuse_spec=reuse_cfg.spec_dict(),
        mapping_sha256=mapping_sha256,
    )
    analysis_id = identity(analysis_spec)

    arrays_path = storage.task_temp_dir(video_id) / "analysis_arrays.npz"
    arrays_path.parent.mkdir(parents=True, exist_ok=True)
    arrays_tmp = arrays_path.with_name(f".{arrays_path.name}.tmp")
    with arrays_tmp.open("wb") as f:
        auto_decisions = result.decisions.astype(np.uint8)
        auto_reps = result.reps.astype(np.int32)
        manual_overrides = np.full(len(auto_decisions), -1, dtype=np.int8)
        np.savez(
            f,
            reps=auto_reps,
            decisions=auto_decisions,
            auto_reps=auto_reps,
            auto_decisions=auto_decisions,
            manual_overrides=manual_overrides,
        )
    safe_replace(arrays_tmp, arrays_path)

    stats = result.stats_dict()
    stats["manual_override_frames"] = 0
    summary = {
        "video_id": video_id,
        "revision": revision,
        "analysis_id": analysis_id,
        "analysis_spec": analysis_spec,
        "strategy": reuse_cfg.strategy,
        "strictness": reuse_cfg.strictness,
        "slow_ratio": reuse_cfg.slow_ratio,
        "thresholds": result.thresholds.to_dict(reuse_cfg.strategy),
        "stats": stats,
        "manual_override_frames": 0,
        "cached_frames_available": cached_frames_available,
    }
    storage.save_analysis(video_id, summary)
    return summary


def _flush_analysis_checkpoint(
    *,
    ckpt_dir: Path,
    rows_path: Path,
    rows_buf: bytearray,
    committed_before: int,
    committed_after: int,
    frames_fp: Any | None,
    cache_enabled: bool,
    cache_written_bytes: int,
    cache_last_offset: int,
    analysis_key: str,
    video_id: str,
    revision: int,
    total_frames: int,
    strategy: str,
    algorithm: str,
) -> None:
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    if frames_fp is not None:
        frames_fp.flush()
        os.fsync(frames_fp.fileno())
    if rows_buf:
        mode = "r+b" if rows_path.is_file() else "wb"
        base_off = committed_before * _ROW_STRUCT.size
        with rows_path.open(mode) as rf:
            rf.seek(base_off)
            rf.write(rows_buf)
            rf.truncate(base_off + len(rows_buf))
            rf.flush()
            os.fsync(rf.fileno())
        rows_buf.clear()

    manifest = {
        "schema_version": ANALYSIS_CKPT_SCHEMA_VERSION,
        "analysis_key": analysis_key,
        "video_id": video_id,
        "revision": revision,
        "total_frames": total_frames,
        "committed_frames": committed_after,
        "strategy": strategy,
        "algorithm": algorithm,
        "cache_enabled": bool(cache_enabled),
        "cache_written_bytes": int(cache_written_bytes),
        "cache_last_offset": int(cache_last_offset),
    }
    atomic_record(ckpt_dir / ANALYSIS_CKPT_MANIFEST, manifest)


def analyze_video(
    *,
    video_id: str,
    source_path: Path,
    source_sha256: str,
    source: media.Media,
    reuse_cfg: reuse.ReuseConfig,
    storage: LocalStorage,
    cache_manager: FrameCacheManager,
    cfg: config.AppConfig,
    revision: int = 1,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
    fresh: bool = False,
    checkpoint_interval_frames: int = 60,
    checkpoint_interval_s: float = 2.0,
) -> dict[str, Any]:
    """顺序解码源视频一次，提取轻量一维 vs_prev 局部块+一阶空间矩差值数组并执行向量化判重。

    支持定期原子检查点（analysis_checkpoint/ v3）、暂停释放、进程崩溃截断恢复与 raw_reader_from 无缝续扫。
    """
    task_dir = storage.ensure_task_temp_dir(video_id)
    ckpt_dir = task_dir / ANALYSIS_CKPT_DIRNAME
    rows_path = ckpt_dir / ANALYSIS_CKPT_ROWS
    frames_path = ckpt_dir / ANALYSIS_CKPT_FRAMES
    manifest_path = ckpt_dir / ANALYSIS_CKPT_MANIFEST
    legacy_ckpt_dir = storage.task_dir(video_id) / ANALYSIS_CKPT_DIRNAME
    if not manifest_path.is_file() and (legacy_ckpt_dir / ANALYSIS_CKPT_MANIFEST).is_file():
        ckpt_dir = legacy_ckpt_dir
        rows_path = ckpt_dir / ANALYSIS_CKPT_ROWS
        frames_path = ckpt_dir / ANALYSIS_CKPT_FRAMES
        manifest_path = ckpt_dir / ANALYSIS_CKPT_MANIFEST

    frame_size = media.frame_bytes(source.size)
    total = source.frames
    if total <= 0:
        raise MediaError("源视频帧数为 0")

    grid = reuse.compute_grid_spec(*source.size)
    thresholds = reuse_cfg.effective_thresholds()
    strategy = reuse_cfg.strategy
    algorithm = reuse_cfg.algorithm_version
    analysis_key = compute_analysis_checkpoint_key(
        source_sha256=source_sha256,
        frames=total,
        size=source.size,
        reuse_cfg=reuse_cfg,
    )
    interval_frames = max(1, int(checkpoint_interval_frames))
    interval_s = max(0.05, float(checkpoint_interval_s))

    if fresh:
        clear_analysis_checkpoint(task_dir)
        clear_analysis_checkpoint(storage.task_dir(video_id))

    start_frame = 0
    previous_raw: bytes | None = None
    previous_feat: reuse.FrameFeature | None = None
    cache_enabled = cache_manager.max_bytes >= frame_size and total > 0
    cache_written_bytes = 0
    cache_last_offset = 0

    # 尝试从已有预分析检查点（仅 schema v3）恢复
    manifest = load_record(manifest_path) if not fresh else None
    if manifest is not None:
        valid_manifest = (
            int(manifest.get("schema_version") or 0) == ANALYSIS_CKPT_SCHEMA_VERSION
            and manifest.get("analysis_key") == analysis_key
            and int(manifest.get("total_frames") or 0) == total
            and manifest.get("strategy") == strategy
            and manifest.get("algorithm") == algorithm
            and rows_path.is_file()
        )
        if valid_manifest:
            committed = int(manifest.get("committed_frames") or 0)
            expected_rows_bytes = committed * _ROW_STRUCT.size
            actual_rows_bytes = rows_path.stat().st_size if rows_path.is_file() else 0
            if 0 < committed < total and actual_rows_bytes >= expected_rows_bytes:
                if actual_rows_bytes > expected_rows_bytes:
                    LOG.warning(
                        "预分析检查点恢复：截断 rows.bin 尾部未提交数据 %s B（保留 %s/%s 帧）",
                        actual_rows_bytes - expected_rows_bytes,
                        committed,
                        total,
                    )
                    with rows_path.open("r+b") as rf:
                        rf.truncate(expected_rows_bytes)
                        rf.flush()
                        os.fsync(rf.fileno())

                saved_cache_enabled = bool(manifest.get("cache_enabled")) and cache_enabled
                saved_written = int(manifest.get("cache_written_bytes") or 0)
                saved_last_off = int(manifest.get("cache_last_offset") or 0)
                if saved_cache_enabled:
                    actual_f_bytes = frames_path.stat().st_size if frames_path.is_file() else -1
                    if actual_f_bytes >= saved_written and saved_written <= cache_manager.max_bytes:
                        if actual_f_bytes > saved_written:
                            LOG.warning(
                                "预分析检查点恢复：截断 partial_unique_frames.bin 尾部 %s B",
                                actual_f_bytes - saved_written,
                            )
                            with frames_path.open("r+b") as ff:
                                ff.truncate(saved_written)
                                ff.flush()
                                os.fsync(ff.fileno())
                        cache_enabled = True
                        cache_written_bytes = saved_written
                        cache_last_offset = saved_last_off
                    else:
                        LOG.warning("预分析部分帧缓存缺失或已损坏，安全降级为无缓存继续续扫")
                        frames_path.unlink(missing_ok=True)
                        cache_enabled = False
                        cache_written_bytes = 0
                        cache_last_offset = 0
                else:
                    frames_path.unlink(missing_ok=True)
                    cache_enabled = False
                    cache_written_bytes = 0
                    cache_last_offset = 0

                start_frame = committed
                LOG.info(
                    "预分析从断点恢复：%s/%s 帧（策略=%s，算法=%s，预览缓存=%s）",
                    start_frame,
                    total,
                    strategy,
                    algorithm,
                    "保留" if cache_enabled else "关闭",
                )
            else:
                clear_analysis_checkpoint(task_dir)
        else:
            LOG.info("预分析算法版本、配置或源文件已变动，作废旧断点从第 0 帧重新分析")
            clear_analysis_checkpoint(task_dir)

    ckpt_dir.mkdir(parents=True, exist_ok=True)
    frames_fp: Any | None = None
    if cache_enabled:
        if start_frame > 0 and frames_path.is_file():
            frames_fp = frames_path.open("r+b")
            frames_fp.seek(cache_written_bytes)
        else:
            frames_fp = frames_path.open("wb")
            cache_written_bytes = 0
            cache_last_offset = 0

    rows_buf = bytearray()
    last_flushed_frame = start_frame
    last_flush_time = time.monotonic()

    def _disable_cache() -> None:
        nonlocal frames_fp, cache_enabled, cache_written_bytes, cache_last_offset
        cache_enabled = False
        cache_written_bytes = 0
        cache_last_offset = 0
        if frames_fp is not None:
            try:
                frames_fp.close()
            except OSError:
                pass
            frames_fp = None
        frames_path.unlink(missing_ok=True)

    def _do_flush(current_committed: int) -> None:
        nonlocal last_flushed_frame, last_flush_time
        est_write = len(rows_buf) + 65536
        try:
            ensure_disk_space(
                ckpt_dir,
                est_write,
                safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
                label="帧检查临时目录",
            )
            _flush_analysis_checkpoint(
                ckpt_dir=ckpt_dir,
                rows_path=rows_path,
                rows_buf=rows_buf,
                committed_before=last_flushed_frame,
                committed_after=current_committed,
                frames_fp=frames_fp,
                cache_enabled=cache_enabled,
                cache_written_bytes=cache_written_bytes,
                cache_last_offset=cache_last_offset,
                analysis_key=analysis_key,
                video_id=video_id,
                revision=revision,
                total_frames=total,
                strategy=strategy,
                algorithm=algorithm,
            )
        except DiskSpaceError as exc:
            exc.progress_saved = last_flushed_frame > 0
            raise
        except OSError as exc:
            if is_enospc(exc):
                raise DiskSpaceError(
                    f"帧检查写入进度失败，磁盘空间不足：{ckpt_dir}（{exc}）",
                    target_path=str(ckpt_dir),
                    progress_saved=last_flushed_frame > 0,
                ) from exc
            raise
        last_flushed_frame = current_committed
        last_flush_time = time.monotonic()

    # 恢复时从 start_frame - 1 开始解码，单次读取前一帧作为邻帧对比基准（无需持久化特征文件）
    reader_ctx = (
        media.raw_reader_from(source_path, source, start_frame - 1, count=total - start_frame + 1, cfg=cfg)
        if start_frame > 0
        else media.raw_reader(source_path, count=total, cfg=cfg)
    )
    try:
        with phase(f"第一阶段帧复用预分析 ({source_path.name}，起点 {start_frame}/{total})"), reader_ctx as pipe:
            if start_frame > 0:
                previous_raw = media.read_frame(pipe, frame_size)
                previous_feat = reuse.extract_frame_features(previous_raw, grid)

            for idx in range(start_frame, total):
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError("预分析已取消")
                if pause_event is not None and pause_event.is_set():
                    if idx > last_flushed_frame or rows_buf:
                        _do_flush(idx)
                    raise PausedError("预分析已暂停并保存检查点")

                frame = media.read_frame(pipe, frame_size)
                if previous_raw is not None and previous_feat is not None and frame == previous_raw:
                    cur_feat = previous_feat
                    pm = reuse.PairMetrics(block_mae=0.0, exact=True)
                else:
                    cur_feat = reuse.extract_frame_features(frame, grid)
                    if idx == 0 or previous_feat is None:
                        pm = reuse.PairMetrics(block_mae=0.0, exact=False)
                    else:
                        pm = reuse.pair_metrics_single(previous_feat, cur_feat)

                pm_b = float(pm.block_mae) if idx > 0 else 0.0
                pm_exact = bool(pm.exact) if idx > 0 else False

                frame_offset = -1
                if idx == 0:
                    if cache_enabled and frames_fp is not None:
                        if frame_size > cache_manager.max_bytes:
                            _disable_cache()
                        else:
                            frames_fp.write(frame)
                            frame_offset = 0
                            cache_last_offset = 0
                            cache_written_bytes = frame_size
                elif cache_enabled and frames_fp is not None:
                    if pm_exact:
                        frame_offset = cache_last_offset
                    else:
                        projected = cache_written_bytes + frame_size
                        if projected > cache_manager.max_bytes:
                            LOG.info(
                                "视频 %s 预览帧缓存将超过上限 (%s B > %s B)，vs_prev 仍保留，仅关闭预览原帧缓存",
                                video_id,
                                projected,
                                cache_manager.max_bytes,
                            )
                            _disable_cache()
                        else:
                            try:
                                ensure_disk_space(
                                    ckpt_dir,
                                    frame_size,
                                    safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
                                    label="帧检查缓存目录",
                                )
                                frames_fp.write(frame)
                                frame_offset = cache_written_bytes
                                cache_last_offset = frame_offset
                                cache_written_bytes = projected
                            except (DiskSpaceError, OSError) as cache_exc:
                                if isinstance(cache_exc, DiskSpaceError) or is_enospc(cache_exc):
                                    LOG.warning("预分析缓存空间逼近水位线，自动关闭预览帧缓存并继续保存轻量进度：%s", cache_exc)
                                    _disable_cache()
                                else:
                                    raise

                flags = _FLAG_PREV_EXACT if pm_exact else 0
                rows_buf.extend(_ROW_STRUCT.pack(pm_b, frame_offset, flags))
                previous_raw = frame
                previous_feat = cur_feat
                done = idx + 1

                if on_progress is not None and (idx == start_frame or done % 25 == 0 or done == total):
                    on_progress(done, total)

                if done < total and (
                    (done - last_flushed_frame) >= interval_frames
                    or (time.monotonic() - last_flush_time) >= interval_s
                ):
                    _do_flush(done)

            if pipe.read(1):
                raise MediaError("源视频解码产生了超出预期的帧")
    except PausedError:
        if frames_fp is not None:
            try:
                frames_fp.flush()
                frames_fp.close()
            except OSError:
                pass
            frames_fp = None
        raise
    except CancelledError:
        if frames_fp is not None:
            try:
                frames_fp.close()
            except OSError:
                pass
            frames_fp = None
        raise
    except BaseException:
        if frames_fp is not None:
            try:
                frames_fp.flush()
                frames_fp.close()
            except OSError:
                pass
            frames_fp = None
        raise
    finally:
        if frames_fp is not None:
            try:
                frames_fp.flush()
                frames_fp.close()
            except OSError:
                pass
            frames_fp = None

    # 将末尾未刷盘的 rows 追加落盘后统一还原轻量一维数组
    try:
        ensure_disk_space(
            ckpt_dir,
            len(rows_buf) + total * 16 + 1024 * 1024,
            safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
            label="帧检查结果写入",
        )
        if rows_buf:
            mode = "r+b" if rows_path.is_file() else "wb"
            base_off = last_flushed_frame * _ROW_STRUCT.size
            with rows_path.open(mode) as rf:
                rf.seek(base_off)
                rf.write(rows_buf)
                rf.truncate(base_off + len(rows_buf))
                rf.flush()
                os.fsync(rf.fileno())
            rows_buf.clear()
    except DiskSpaceError as exc:
        exc.progress_saved = last_flushed_frame > 0
        raise
    except OSError as exc:
        if is_enospc(exc):
            raise DiskSpaceError(
                f"帧检查收尾写入失败，磁盘空间不足：{ckpt_dir}（{exc}）",
                target_path=str(ckpt_dir),
                progress_saved=last_flushed_frame > 0,
            ) from exc
        raise

    raw_rows = rows_path.read_bytes()
    expected_all = total * _ROW_STRUCT.size
    if len(raw_rows) != expected_all:
        raise MediaError(f"预分析 rows.bin 大小不完整：got={len(raw_rows)}, expected={expected_all}")

    row_dtype = np.dtype(
        [
            ("prev_block", "<f8"),
            ("offset", "<i8"),
            ("flags", "u1"),
        ]
    )
    arr = np.frombuffer(raw_rows, dtype=row_dtype, count=total)
    prev_block_f8 = np.ascontiguousarray(arr["prev_block"].copy(), dtype=np.float64)
    prev_exact = np.ascontiguousarray((arr["flags"] & _FLAG_PREV_EXACT) != 0, dtype=bool)
    offsets = arr["offset"].copy()

    cached_ok = False
    if cache_enabled and frames_path.is_file() and bool(np.all(offsets >= 0)):
        cache_dir = storage.task_temp_dir(video_id) / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        with cache_manager._lock:
            idx_data = cache_manager._load_index()
            room_ok = cache_manager._ensure_room_locked(idx_data, cache_written_bytes, video_id)
            if room_ok:
                cache_manager._save_index(idx_data)
        if room_ok:
            off_tmp = cache_dir / "frame_offsets.npy.tmp"
            with off_tmp.open("wb") as off_f:
                np.save(off_f, offsets)
            safe_replace(frames_path, cache_dir / "unique_frames.bin")
            safe_replace(off_tmp, cache_dir / "frame_offsets.npy")
            cache_manager.register_cache(video_id, cache_written_bytes, total)
            cached_ok = True
        else:
            cache_manager.evict_video(video_id)

    vs_prev_path = storage.task_temp_dir(video_id) / "vs_prev.npz"
    vs_prev_path.parent.mkdir(parents=True, exist_ok=True)
    vs_prev_tmp = vs_prev_path.with_name(f".{vs_prev_path.name}.tmp")
    with vs_prev_tmp.open("wb") as f:
        np.savez(
            f,
            schema_version=np.asarray([VS_PREV_SCHEMA_VERSION], dtype=np.int32),
            prev_block_mae=prev_block_f8,
            prev_exact=prev_exact,
            frame_count=np.asarray([total], dtype=np.int64),
        )
    safe_replace(vs_prev_tmp, vs_prev_path)

    result = reuse.classify_from_vs_prev(
        prev_block_f8,
        prev_exact,
        thresholds,
        strategy=strategy,
    )
    summary = _save_analysis_artifacts(
        video_id=video_id,
        source_sha256=source_sha256,
        source=source,
        reuse_cfg=reuse_cfg,
        result=result,
        storage=storage,
        revision=revision,
        cached_frames_available=cached_ok,
    )
    clear_analysis_checkpoint(task_dir)
    clear_analysis_checkpoint(storage.task_dir(video_id))
    return summary


def preview_recalculate(
    *,
    video_id: str,
    source: media.Media,
    reuse_cfg: reuse.ReuseConfig,
    storage: LocalStorage,
) -> dict[str, Any]:
    """轻量内存判重统计预览：直接基于一维 vs_prev 数组向量化计算，不写盘、不改确认态。"""
    total = source.frames
    strategy = reuse_cfg.strategy
    thresholds = reuse_cfg.effective_thresholds()
    if strategy == "off":
        return {
            "video_id": video_id,
            "strategy": "off",
            "strictness": reuse_cfg.strictness,
            "slow_ratio": reuse_cfg.slow_ratio,
            "thresholds": thresholds.to_dict("off"),
            "total_frames": total,
            "infer_frames": total,
            "reuse_frames": 0,
            "exact_frames": 0,
            "approximate_frames": 0,
            "reuse_rate": 0.0,
        }

    vs_prev = load_vs_prev(video_id, storage, expected_frames=total)
    if vs_prev is None:
        raise MediaError("缺少新版 vs_prev 差值数组，请先重新执行预分析")
    prev_block, prev_exact = vs_prev
    preview = reuse.preview_from_vs_prev(prev_block, prev_exact, thresholds, strategy=strategy)
    return {
        "video_id": video_id,
        "strategy": preview.strategy,
        "strictness": reuse_cfg.strictness,
        "slow_ratio": reuse_cfg.slow_ratio,
        "thresholds": preview.thresholds.to_dict(preview.strategy),
        "total_frames": preview.total_frames,
        "infer_frames": preview.infer_frames,
        "reuse_frames": preview.reuse_frames,
        "exact_frames": preview.exact_frames,
        "approximate_frames": preview.approximate_frames,
        "reuse_rate": preview.reuse_rate,
    }


def recalculate_analysis(
    *,
    video_id: str,
    source_path: Path,
    source_sha256: str,
    source: media.Media,
    reuse_cfg: reuse.ReuseConfig,
    storage: LocalStorage,
    cache_manager: FrameCacheManager,
    cfg: config.AppConfig,
    revision: int,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """根据新的策略或宽松度阈值执行向量化毫秒级重算（仅读取轻量一维 vs_prev 数组）。"""
    total = source.frames
    strategy = reuse_cfg.strategy
    thresholds = reuse_cfg.effective_thresholds()
    cached_ok = cache_manager.has_cache(video_id, total)

    vs_prev = load_vs_prev(video_id, storage, expected_frames=total)
    if vs_prev is None:
        return analyze_video(
            video_id=video_id,
            source_path=source_path,
            source_sha256=source_sha256,
            source=source,
            reuse_cfg=reuse_cfg,
            storage=storage,
            cache_manager=cache_manager,
            cfg=cfg,
            revision=revision,
            on_progress=on_progress,
            cancel_event=cancel_event,
        )

    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError("判重重算已取消")

    if strategy == "off":
        result = reuse.classify_off(total)
    else:
        prev_block, prev_exact = vs_prev
        result = reuse.classify_from_vs_prev(prev_block, prev_exact, thresholds, strategy=strategy)

    if on_progress is not None:
        on_progress(total, total)

    return _save_analysis_artifacts(
        video_id=video_id,
        source_sha256=source_sha256,
        source=source,
        reuse_cfg=reuse_cfg,
        result=result,
        storage=storage,
        revision=revision,
        cached_frames_available=cached_ok,
    )


def apply_manual_overrides(
    *,
    video_id: str,
    storage: LocalStorage,
    operations: list[dict[str, Any]],
    revision: int,
    reset: bool = False,
    replace_all: bool = False,
) -> dict[str, Any]:
    """对已完成的预分析映射执行手动批量覆写（不动原始 vs_prev.npz 与 auto_* 基线）。

    强制不变量：
    - 第 0 帧永远锁定为 infer（rep = 0，manual_overrides[0] = -1）；
    - 所有 reuse 帧的 rep 指向其之前最近的 infer 帧（reps 单调不减，无悬空参考帧）。
    """
    summary = storage.load_analysis(video_id)
    arrays_path = storage.analysis_arrays_path(video_id)
    if summary is None or not arrays_path.is_file():
        raise MediaError("视频尚未完成预分析")

    strategy = reuse.normalize_strategy(summary.get("strategy") or "reuse")
    if strategy == "off" and not reset and any(op.get("action") == "reuse" for op in operations):
        raise ValueError("当前策略为 off，不允许将帧手动设为 reuse")

    with np.load(arrays_path) as ar:
        if "auto_decisions" in ar.files:
            auto_decisions = ar["auto_decisions"].astype(np.uint8).copy()
        else:
            auto_decisions = ar["decisions"].astype(np.uint8).copy()
        if "auto_reps" in ar.files:
            auto_reps = ar["auto_reps"].astype(np.int32).copy()
        else:
            auto_reps = ar["reps"].astype(np.int32).copy()
        total = int(len(auto_decisions))
        if total <= 0:
            raise MediaError("分析数组为空")

        if "manual_overrides" in ar.files:
            manual_overrides = ar["manual_overrides"].astype(np.int8).copy()
            if len(manual_overrides) != total:
                manual_overrides = np.full(total, -1, dtype=np.int8)
        else:
            manual_overrides = np.full(total, -1, dtype=np.int8)

    vs_prev = load_vs_prev(video_id, storage, expected_frames=total)
    if vs_prev is None:
        raise MediaError("旧版预分析数据已不兼容，请重新执行预分析")
    _, prev_exact = vs_prev

    if reset or replace_all:
        manual_overrides = np.full(total, -1, dtype=np.int8)

    if not reset:
        for op in operations:
            start = int(op["start"])
            end = int(op["end"])
            action = str(op["action"])
            if start < 0 or end < start or end >= total:
                raise ValueError(f"覆写帧区间越界：[{start}, {end}]（有效范围 0..{total - 1}）")
            if action not in {"infer", "reuse", "clear"}:
                raise ValueError(f"不支持的覆写操作：{action}")
            if strategy == "off" and action == "reuse":
                raise ValueError("当前策略为 off，不允许将帧手动设为 reuse")

            for i in range(start, end + 1):
                if i == 0:
                    manual_overrides[0] = -1
                    continue
                if action == "clear":
                    manual_overrides[i] = -1
                elif action == "infer":
                    manual_overrides[i] = -1 if int(auto_decisions[i]) == 1 else 1
                else:  # reuse
                    manual_overrides[i] = -1 if int(auto_decisions[i]) == 0 else 0

    manual_overrides[0] = -1
    decisions = np.where(manual_overrides == -1, auto_decisions, manual_overrides).astype(np.uint8)
    decisions[0] = 1

    idx_arr = np.arange(total, dtype=np.int32)
    reps = np.maximum.accumulate(np.where(decisions == 1, idx_arr, 0)).astype(np.int32)

    mapping = [
        [int(rep), "infer" if int(dec) == 1 else "reuse"]
        for rep, dec in zip(reps.tolist(), decisions.tolist())
    ]
    if not reuse.validate_mapping(mapping, total, strategy):
        raise MediaError("手动覆写后的帧映射未通过合法性校验")

    infer_frames = int(decisions.sum())
    reuse_frames = total - infer_frames
    reuse_rate = 0.0 if total == 0 else reuse_frames / total
    manual_override_frames = int((manual_overrides != -1).sum())

    reuse_mask = decisions == 0
    exact_frames = int(np.sum(reuse_mask & prev_exact))
    approx_frames = reuse_frames - exact_frames

    mapping_sha256 = identity(mapping)
    analysis_spec = dict(summary["analysis_spec"])
    analysis_spec["mapping_sha256"] = mapping_sha256
    analysis_id = identity(analysis_spec)

    arrays_tmp = arrays_path.with_name(f".{arrays_path.name}.tmp")
    with arrays_tmp.open("wb") as f:
        np.savez(
            f,
            reps=reps,
            decisions=decisions,
            auto_reps=auto_reps,
            auto_decisions=auto_decisions,
            manual_overrides=manual_overrides,
        )
    safe_replace(arrays_tmp, arrays_path)

    new_summary = dict(summary)
    new_summary["strategy"] = strategy
    new_summary["revision"] = int(revision)
    new_summary["analysis_id"] = analysis_id
    new_summary["analysis_spec"] = analysis_spec
    new_summary["manual_override_frames"] = manual_override_frames
    new_summary["stats"] = {
        "total_frames": total,
        "infer_frames": infer_frames,
        "reuse_frames": reuse_frames,
        "exact_frames": exact_frames,
        "approximate_frames": approx_frames,
        "reuse_rate": round(reuse_rate, 6),
        "manual_override_frames": manual_override_frames,
    }
    storage.save_analysis(video_id, new_summary)
    return new_summary


def load_analysis_payload(video_id: str, storage: LocalStorage) -> dict[str, Any]:
    """读取完整分析摘要与轻量一维逐帧数组，供 API 返回。"""
    summary = storage.load_analysis(video_id)
    arrays_path = storage.analysis_arrays_path(video_id)
    if summary is None or not arrays_path.is_file():
        raise MediaError("视频尚未完成预分析")

    algo = ((summary.get("analysis_spec") or {}).get("reuse") or {}).get("algorithm")
    if algo not in set(reuse.ALGORITHM_VERSIONS.values()):
        raise MediaError("旧版预分析数据已不兼容，请重新执行预分析")

    with np.load(arrays_path) as ar:
        reps = ar["reps"].tolist()
        decisions = ar["decisions"].tolist()
        if "manual_overrides" in ar.files and len(ar["manual_overrides"]) == len(decisions):
            manual_overrides = [int(x) for x in ar["manual_overrides"].tolist()]
        else:
            manual_overrides = [-1] * len(decisions)

    vs_prev = load_vs_prev(video_id, storage, expected_frames=len(decisions))
    if vs_prev is None:
        raise MediaError("旧版预分析数据已不兼容，请重新执行预分析")
    prev_block_arr, prev_exact_arr = vs_prev

    prev_block = [round(float(x), 6) for x in prev_block_arr.tolist()]
    prev_score = [round(reuse.block_mae_to_score(float(x)), 4) for x in prev_block_arr.tolist()]
    prev_exact = [bool(x) for x in prev_exact_arr.tolist()]

    manual_override_frames = sum(1 for x in manual_overrides if x != -1)

    out = dict(summary)
    out["strategy"] = reuse.normalize_strategy(out.get("strategy") or "reuse")
    if out.get("slow_ratio") is None:
        th = out.get("thresholds") or {}
        b_mae = float(th.get("block_mae") or 0.0)
        s_mae = float(th.get("slow_block_mae") or 0.0)
        if b_mae > 0.0:
            inferred = round(s_mae / b_mae, 4)
            out["slow_ratio"] = max(
                reuse.MIN_SLOW_THRESHOLD_RATIO,
                min(reuse.MAX_SLOW_THRESHOLD_RATIO, inferred),
            )
        else:
            out["slow_ratio"] = reuse.DEFAULT_SLOW_THRESHOLD_RATIO
    stats = dict(out.get("stats") or {})
    stats["manual_override_frames"] = manual_override_frames
    out["stats"] = stats
    out["manual_override_frames"] = manual_override_frames
    out["manual_overrides"] = manual_overrides
    return out | {
        "reps": reps,
        "decisions": decisions,
        "vs_prev": {
            "block_mae": prev_block,
            "score": prev_score,
            "exact": prev_exact,
        },
    }


def load_confirmed_mapping(video_id: str, storage: LocalStorage) -> list[list[Any]]:
    arrays_path = storage.analysis_arrays_path(video_id)
    if not arrays_path.is_file():
        raise MediaError("缺少逐帧分析数组，无法锁定映射")
    with np.load(arrays_path) as ar:
        reps = ar["reps"].tolist()
        decisions = ar["decisions"].tolist()
    return [[int(rep), "infer" if int(dec) == 1 else "reuse"] for rep, dec in zip(reps, decisions)]


def get_frame_metrics(
    *,
    video_id: str,
    source: media.Media,
    storage: LocalStorage,
    index: int,
) -> dict[str, Any]:
    """返回单帧邻帧对比指标（纯读轻量 vs_prev.npz + analysis_arrays.npz，零原图读取、零 FFmpeg 重解）。"""
    total = source.frames
    if not 0 <= index < total:
        raise MediaError(f"帧号越界：{index}（总帧数 {total}）")
    summary = storage.load_analysis(video_id)
    arrays_path = storage.analysis_arrays_path(video_id)
    if summary is None or not arrays_path.is_file():
        raise MediaError("视频尚未完成预分析")

    vs_prev = load_vs_prev(video_id, storage, expected_frames=total)
    if vs_prev is None:
        raise MediaError("旧版预分析数据已不兼容，请重新执行预分析")
    prev_block, prev_exact = vs_prev

    with np.load(arrays_path) as ar:
        reps = ar["reps"]
        decisions = ar["decisions"]
        rep_index = int(reps[index])
        decision = "infer" if int(decisions[index]) == 1 else "reuse"
        manual_override: str | None = None
        if "manual_overrides" in ar.files and len(ar["manual_overrides"]) == total:
            ov = int(ar["manual_overrides"][index])
            if ov == 1:
                manual_override = "infer"
            elif ov == 0:
                manual_override = "reuse"

    if index == 0:
        prev_b: float | None = None
        prev_s: float | None = None
        is_exact = False
    else:
        prev_b = round(float(prev_block[index]), 6)
        prev_s = round(reuse.block_mae_to_score(float(prev_block[index])), 4)
        is_exact = bool(prev_exact[index])

    if index >= total - 1:
        next_b: float | None = None
        next_s: float | None = None
    else:
        next_b = round(float(prev_block[index + 1]), 6)
        next_s = round(reuse.block_mae_to_score(float(prev_block[index + 1])), 4)

    if prev_b is not None and next_b is not None:
        min_raw = min(float(prev_block[index]), float(prev_block[index + 1]))
        min_b: float | None = round(min_raw, 6)
        min_s: float | None = round(reuse.block_mae_to_score(min_raw), 4)
    else:
        min_b = None
        min_s = None

    return {
        "index": index,
        "rep_index": rep_index,
        "decision": decision,
        "manual_override": manual_override,
        "prev_exact": is_exact,
        "vs_prev_block_mae": prev_b,
        "vs_prev_score": prev_s,
        "vs_next_block_mae": next_b,
        "vs_next_score": next_s,
        "min_adjacent_block_mae": min_b,
        "min_adjacent_score": min_s,
    }


class RequestSupersededError(Exception):
    """前台预览帧请求已被同视频的更新请求抢占或客户端已断开。"""


class FrameImageServer:
    """单帧精准图片服务（按内存字节预算 LRU + 常驻解码器池 + 前台最新帧抢占 + 低优先级后台预取）。"""

    _PREFETCH_YIELD_COOLDOWN_S = 0.08

    def __init__(
        self,
        cache_manager: FrameCacheManager,
        cfg: config.AppConfig,
        *,
        decoder_pool: media.ResidentFrameDecoderPool | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.cache_manager = cache_manager
        self.cfg = cfg
        self.max_items = max(32, int(cfg.frame_image_lru_size))
        if max_bytes is not None:
            self.max_bytes = max(1, int(max_bytes))
        else:
            mib = max(0, int(getattr(cfg, "frame_image_lru_max_mib", 200)))
            self.max_bytes = max(1, mib * 1024 * 1024) if mib > 0 else 0
        self._owns_decoder_pool = decoder_pool is None
        self.decoder_pool = decoder_pool or media.ResidentFrameDecoderPool(
            idle_timeout_s=float(getattr(cfg, "preview_decoder_idle_s", 120.0)),
            max_open=int(getattr(cfg, "preview_decoder_max_open", 4)),
        )
        self._lru: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self._total_bytes = 0
        self._lock = threading.Lock()
        self._inflight: set[tuple[Any, ...]] = set()

        # 前台抢占 / 优先级控制
        self._fg_gen: dict[str, int] = {}
        self._fg_active: dict[str, int] = {}
        self._fg_last_at: dict[str, float] = {}
        self._fg_decode_locks: dict[str, threading.Lock] = {}

        # 低优先级后台预取队列（支持按 video_id 精确取消/清空）
        self._prefetch_gen: dict[str, int] = {}
        self._prefetch_deque: deque[
            tuple[str, Path, media.Media, int, str, int | None, int, tuple[Any, ...], int]
        ] = deque()
        self._prefetch_max_queue = 128
        self._prefetch_cond = threading.Condition(self._lock)
        self._prefetch_stop = False
        self._workers_started = False
        self._worker_threads: list[threading.Thread] = []

    def _ensure_workers(self) -> None:
        with self._lock:
            if self._workers_started or self._prefetch_stop:
                return
            self._workers_started = True
            t = threading.Thread(target=self._prefetch_loop, daemon=True, name="frame-prefetch-0")
            self._worker_threads.append(t)
            t.start()

    def _is_fg_stale_locked(self, video_id: str, gen: int) -> bool:
        return self._fg_gen.get(video_id, 0) != gen

    def _is_fg_busy_locked(self, video_id: str) -> bool:
        if self._fg_active.get(video_id, 0) > 0:
            return True
        last_at = self._fg_last_at.get(video_id)
        if last_at is not None and (time.monotonic() - last_at) < self._PREFETCH_YIELD_COOLDOWN_S:
            return True
        return False

    def _is_prefetch_aborted(self, video_id: str, pgen: int) -> bool:
        with self._lock:
            if self._prefetch_stop:
                return True
            if self._prefetch_gen.get(video_id, 0) != pgen:
                return True
            return self._is_fg_busy_locked(video_id)

    def _get_fg_decode_lock(self, video_id: str) -> threading.Lock:
        with self._lock:
            lk = self._fg_decode_locks.get(video_id)
            if lk is None:
                lk = threading.Lock()
                self._fg_decode_locks[video_id] = lk
            return lk

    def _store_lru_locked(self, key: tuple[Any, ...], payload: bytes) -> None:
        if self.max_bytes <= 0:
            return
        size = len(payload)
        prev = self._lru.pop(key, None)
        if prev is not None:
            self._total_bytes = max(0, self._total_bytes - len(prev))
        self._lru[key] = payload
        self._lru.move_to_end(key)
        self._total_bytes += size
        while self._total_bytes > self.max_bytes and len(self._lru) > 1:
            _, evicted = self._lru.popitem(last=False)
            self._total_bytes = max(0, self._total_bytes - len(evicted))

    def cache_stats(self) -> dict[str, int]:
        """返回帧图 LRU 缓存实时统计。"""
        with self._lock:
            return {
                "entries": len(self._lru),
                "bytes": self._total_bytes,
                "max_bytes": self.max_bytes,
            }

    def _prefetch_loop(self) -> None:
        while True:
            with self._prefetch_cond:
                while not self._prefetch_stop and not self._prefetch_deque:
                    self._prefetch_cond.wait(timeout=0.5)
                if self._prefetch_stop:
                    return
                item = self._prefetch_deque.popleft()
            video_id, source_path, source, index, fmt_norm, max_width, quality, key, pgen = item
            try:
                with self._lock:
                    if self._prefetch_stop or self._prefetch_gen.get(video_id, 0) != pgen:
                        continue
                    if key in self._lru:
                        continue
                    # 前台交互活跃或刚拖动过时，后台预取立即让位，不抢占解码器
                    if self._is_fg_busy_locked(video_id):
                        continue
                self._render_and_store(
                    video_id=video_id,
                    source_path=source_path,
                    source=source,
                    index=index,
                    fmt_norm=fmt_norm,
                    max_width=max_width,
                    quality=quality,
                    should_abort=lambda vid=video_id, g=pgen: self._is_prefetch_aborted(vid, g),
                )
            except (media.DecodeAbortedError, RequestSupersededError):
                pass
            except Exception:
                pass
            finally:
                with self._lock:
                    self._inflight.discard(key)

    def _normalize_params(self, fmt: str, max_width: int | None, quality: int) -> tuple[str, int | None, int]:
        fmt_norm = "jpeg" if fmt.lower() in {"jpg", "jpeg"} else fmt.lower()
        mw = int(max_width) if max_width is not None else None
        q = max(30, min(98, int(quality)))
        return fmt_norm, mw, q

    def _make_key(
        self,
        video_id: str,
        index: int,
        fmt_norm: str,
        max_width: int | None,
        quality: int,
        offset: int | None = None,
    ) -> tuple[Any, ...]:
        if offset is None:
            offset = self.cache_manager.get_frame_offset(video_id, index)
        if offset is not None:
            return (video_id, "off", int(offset), fmt_norm, max_width, quality)
        return (video_id, "idx", int(index), fmt_norm, max_width, quality)

    def _clear_video_prefetch_locked(self, video_id: str) -> None:
        self._prefetch_gen[video_id] = self._prefetch_gen.get(video_id, 0) + 1
        if self._prefetch_deque:
            kept: deque[
                tuple[str, Path, media.Media, int, str, int | None, int, tuple[Any, ...], int]
            ] = deque()
            for item in self._prefetch_deque:
                if item[0] == video_id:
                    self._inflight.discard(item[7])
                else:
                    kept.append(item)
            self._prefetch_deque = kept

    def release_video(self, video_id: str) -> bool:
        """中止指定视频的在途预取与前台解码并立即释放其常驻解码器句柄（保留 LRU 图片缓存）。"""
        with self._lock:
            self._fg_gen[video_id] = self._fg_gen.get(video_id, 0) + 1
            self._clear_video_prefetch_locked(video_id)
        return self.decoder_pool.release(video_id)

    def invalidate_video(self, video_id: str) -> None:
        """清理指定视频的 LRU 帧图缓存、中止预取/解码并释放常驻解码器句柄。"""
        with self._lock:
            self._fg_gen[video_id] = self._fg_gen.get(video_id, 0) + 1
            self._clear_video_prefetch_locked(video_id)
            keys = [k for k in self._lru if k[0] == video_id]
            for k in keys:
                removed = self._lru.pop(k, None)
                if removed is not None:
                    self._total_bytes = max(0, self._total_bytes - len(removed))
        self.decoder_pool.release(video_id)

    def close(self, *, release_pool: bool = True) -> None:
        """停止后台预取线程并可选释放解码器池。"""
        with self._prefetch_cond:
            self._prefetch_stop = True
            self._prefetch_deque.clear()
            self._inflight.clear()
            self._prefetch_cond.notify_all()
        for t in list(self._worker_threads):
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=1.0)
        self._worker_threads.clear()
        if release_pool and self._owns_decoder_pool:
            self.decoder_pool.close()

    def is_cached(
        self,
        *,
        video_id: str,
        index: int,
        fmt: str = "jpeg",
        max_width: int | None = None,
        quality: int = 85,
    ) -> bool:
        fmt_norm, mw, q = self._normalize_params(fmt, max_width, quality)
        key = self._make_key(video_id, index, fmt_norm, mw, q)
        with self._lock:
            return key in self._lru

    def _render_and_store(
        self,
        *,
        video_id: str,
        source_path: Path,
        source: media.Media,
        index: int,
        fmt_norm: str,
        max_width: int | None,
        quality: int,
        should_abort: Callable[[], bool] | None = None,
    ) -> bytes:
        if should_abort is not None and should_abort():
            raise RequestSupersededError("预览帧请求已过期")

        frame_size = media.frame_bytes(source.size)
        cached_item = self.cache_manager.read_frame_with_offset(video_id, index, frame_size)
        if should_abort is not None and should_abort():
            raise RequestSupersededError("预览帧请求已过期")

        if cached_item is not None:
            raw, offset = cached_item
            key = self._make_key(video_id, index, fmt_norm, max_width, quality, offset=offset)
            payload = media.yuv420p_to_image_bytes(
                raw,
                source.size,
                fmt=fmt_norm,
                quality=quality,
                max_width=max_width,
                color_space=source.colors.get("color_space"),
                fast_resize=True,
            )
        else:
            key = (video_id, "idx", int(index), fmt_norm, max_width, quality)
            payload = self.decoder_pool.extract_frame_image(
                video_id,
                source_path,
                source,
                index,
                fmt=fmt_norm,
                quality=quality,
                max_width=max_width,
                fast_resize=True,
                cfg=self.cfg,
                should_abort=should_abort,
            )

        with self._lock:
            self._store_lru_locked(key, payload)
        return payload

    def get_frame_image(
        self,
        *,
        video_id: str,
        source_path: Path,
        source: media.Media,
        index: int,
        fmt: str = "jpeg",
        quality: int = 85,
        max_width: int | None = None,
        preempt: bool = True,
        disconnect_check: Callable[[], bool] | None = None,
    ) -> bytes:
        if not 0 <= index < source.frames:
            raise MediaError(f"帧号越界：{index}（总帧数 {source.frames}）")
        fmt_norm, mw, q = self._normalize_params(fmt, max_width, quality)
        key = self._make_key(video_id, index, fmt_norm, mw, q)

        with self._lock:
            my_gen = self._fg_gen.get(video_id, 0)
            if preempt:
                my_gen += 1
                self._fg_gen[video_id] = my_gen
            self._fg_last_at[video_id] = time.monotonic()
            cached = self._lru.get(key)
            if cached is not None:
                self._lru.move_to_end(key)
                return cached
            self._fg_active[video_id] = self._fg_active.get(video_id, 0) + 1

        def _should_abort() -> bool:
            if disconnect_check is not None and disconnect_check():
                return True
            if preempt:
                with self._lock:
                    if self._is_fg_stale_locked(video_id, my_gen):
                        return True
            return False

        try:
            if _should_abort():
                raise RequestSupersededError(f"预览帧请求已过期：{video_id} #{index}")
            fg_lock = self._get_fg_decode_lock(video_id)
            while not fg_lock.acquire(timeout=0.02):
                if _should_abort():
                    raise RequestSupersededError(f"预览帧请求已过期：{video_id} #{index}")
            try:
                if _should_abort():
                    raise RequestSupersededError(f"预览帧请求已过期：{video_id} #{index}")
                with self._lock:
                    cached = self._lru.get(key)
                    if cached is not None:
                        self._lru.move_to_end(key)
                        return cached
                return self._render_and_store(
                    video_id=video_id,
                    source_path=source_path,
                    source=source,
                    index=index,
                    fmt_norm=fmt_norm,
                    max_width=mw,
                    quality=q,
                    should_abort=_should_abort,
                )
            finally:
                fg_lock.release()
        except media.DecodeAbortedError as exc:
            raise RequestSupersededError(str(exc)) from exc
        finally:
            with self._lock:
                rem = self._fg_active.get(video_id, 1) - 1
                if rem <= 0:
                    self._fg_active.pop(video_id, None)
                else:
                    self._fg_active[video_id] = rem
                self._fg_last_at[video_id] = time.monotonic()

    def prefetch_frames(
        self,
        *,
        video_id: str,
        source_path: Path,
        source: media.Media,
        indices: list[int],
        fmt: str = "jpeg",
        max_width: int | None = None,
        quality: int = 82,
    ) -> dict[str, int]:
        self._ensure_workers()
        fmt_norm, mw, q = self._normalize_params(fmt, max_width, quality)
        queued = 0
        already_cached = 0
        seen_keys: set[tuple[Any, ...]] = set()
        with self._prefetch_cond:
            if self._prefetch_stop:
                return {"queued": 0, "already_cached": 0}
            pgen = self._prefetch_gen.get(video_id, 0)
            for idx in indices:
                if not 0 <= idx < source.frames:
                    continue
                key = self._make_key(video_id, idx, fmt_norm, mw, q)
                if key in seen_keys:
                    already_cached += 1
                    continue
                seen_keys.add(key)
                if key in self._lru:
                    self._lru.move_to_end(key)
                    already_cached += 1
                    continue
                if key in self._inflight:
                    continue
                self._inflight.add(key)
                if len(self._prefetch_deque) >= self._prefetch_max_queue:
                    dropped = self._prefetch_deque.popleft()
                    self._inflight.discard(dropped[7])
                self._prefetch_deque.append(
                    (video_id, source_path, source, int(idx), fmt_norm, mw, q, key, pgen)
                )
                queued += 1
            if queued:
                self._prefetch_cond.notify_all()
        return {"queued": queued, "already_cached": already_cached}
