"""本地 GOP 级（~2 秒）fMP4 检查点持久化、原子落盘与崩溃/截断恢复。"""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
from fractions import Fraction
from pathlib import Path
from typing import Any, Sequence

from framescale import fmp4
from framescale import media
from framescale.common import (
    DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    LOG,
    DiskSpaceError,
    MediaError,
    atomic_bytes,
    atomic_record,
    ensure_disk_space,
    identity,
    is_enospc,
    load_record,
    safe_unlink,
)

MANIFEST_NAME = "checkpoint.json"
INIT_NAME = "init.mp4"
STREAM_NAME = "stream.m4s"
LAST_REP_NAME = "last_rep.yuv"
MAPPING_NAME = "mapping.bin"
_MAPPING_ROW = struct.Struct("<iB")  # (rep_idx: int32, is_infer: uint8)


def _inference_checkpoint_payload(backend_spec: dict[str, Any]) -> dict[str, Any]:
    """构建写入 run_key 的推理参数摘要。

    - realcugan（及未指定 engine 的旧规范）：保持原有 5 字段，确保历史检查点 run_key 100% 兼容；
    - realesrgan：包含 engine + model，排除无关的 noise/syncgap；
    - libplacebo：包含 engine + model + shader，排除无关的 noise/syncgap。
    """
    engine = backend_spec.get("engine")
    if not engine or engine == "realcugan":
        return {
            "backend": backend_spec.get("backend"),
            "version": backend_spec.get("version"),
            "model": backend_spec.get("model"),
            "noise": backend_spec.get("noise"),
            "syncgap": backend_spec.get("syncgap"),
        }
    if engine == "realesrgan":
        return {
            "backend": backend_spec.get("backend"),
            "version": backend_spec.get("version"),
            "engine": "realesrgan",
            "model": backend_spec.get("model"),
        }
    if engine == "libplacebo":
        return {
            "backend": backend_spec.get("backend"),
            "version": backend_spec.get("version"),
            "engine": "libplacebo",
            "model": backend_spec.get("model"),
            "shader": backend_spec.get("shader") or backend_spec.get("model"),
        }
    return {
        "backend": backend_spec.get("backend"),
        "version": backend_spec.get("version"),
        "engine": str(engine),
        "model": backend_spec.get("model"),
    }


def compute_run_key(
    *,
    analysis_id: str,
    scale: int,
    encoding: media.Encoding,
    backend_spec: dict[str, Any],
) -> str:
    """生成第二阶段检查点兼容性签名。

    故意不包含 transport_mode / chunk_frames / stream_queue_frames / stream_queue_max_mib，
    以便在 pipe <-> chunked 之间切换或调整分块粒度/内存预算后仍可无缝续跑。
    """
    enc_payload: dict[str, Any] = {
        "codec": encoding.codec,
        "preset": encoding.preset,
        "gop_seconds": encoding.gop_seconds,
        "b_frames": encoding.b_frames,
    }
    if encoding.codec == "libx264":
        enc_payload["crf"] = encoding.crf
        enc_payload["refs"] = encoding.refs
    else:
        enc_payload["nvenc_cq"] = encoding.cq

    payload = {
        "checkpoint_schema": 1,
        "analysis_id": analysis_id,
        "scale": scale,
        "encoding": enc_payload,
        "inference": _inference_checkpoint_payload(backend_spec),
    }
    return identity(payload)[:24]


def compute_direct_run_key(
    *,
    source_sha256: str,
    reuse_spec: dict[str, Any],
    scale: int,
    encoding: media.Encoding,
    backend_spec: dict[str, Any],
) -> str:
    """生成 direct_3stage 三异步直跑模式的检查点兼容性签名。

    故意不包含 transport_mode / chunk_frames / stream_queue_frames / stream_queue_max_mib / direct_detect_queue_max_mib / checkpoint_enabled，
    以便在 pipe <-> chunked 之间切换或调整分块粒度/内存预算后仍可无缝续跑，且与 two_stage 完全隔离。
    """
    enc_payload: dict[str, Any] = {
        "codec": encoding.codec,
        "preset": encoding.preset,
        "gop_seconds": encoding.gop_seconds,
        "b_frames": encoding.b_frames,
    }
    if encoding.codec == "libx264":
        enc_payload["crf"] = encoding.crf
        enc_payload["refs"] = encoding.refs
    else:
        enc_payload["nvenc_cq"] = encoding.cq

    payload = {
        "checkpoint_schema": 1,
        "workflow_mode": "direct_3stage",
        "source_sha256": source_sha256,
        "reuse": reuse_spec,
        "scale": scale,
        "encoding": enc_payload,
        "inference": _inference_checkpoint_payload(backend_spec),
    }
    return identity(payload)[:24]


def _step_for_fps(fps: Fraction) -> tuple[int, int]:
    timescale = media.track_timescale(fps)
    step_frac = Fraction(timescale, 1) / fps
    if step_frac.denominator != 1:
        raise MediaError(f"时间基 {timescale} 无法整除帧率 {fps}")
    return timescale, int(step_frac)


def inspect_checkpoint_summary(ckpt_dir: Path) -> dict[str, Any] | None:
    """只读查看单个检查点目录的摘要（不修改磁盘文件，容忍并发 clear）。"""
    try:
        manifest = load_record(ckpt_dir / MANIFEST_NAME)
        if not manifest:
            return None
        committed = int(manifest.get("committed_frames") or 0)
        if committed <= 0:
            return None
        init_path = ckpt_dir / INIT_NAME
        stream_path = ckpt_dir / STREAM_NAME
        if not init_path.is_file() or not stream_path.is_file():
            return None
        total_bytes = init_path.stat().st_size + stream_path.stat().st_size
        last_rep_path = ckpt_dir / LAST_REP_NAME
        if last_rep_path.is_file():
            total_bytes += last_rep_path.stat().st_size
        mapping_path = ckpt_dir / MAPPING_NAME
        if mapping_path.is_file():
            total_bytes += mapping_path.stat().st_size
    except OSError:
        return None
    return {
        "run_key": manifest.get("run_key"),
        "workflow_mode": manifest.get("workflow_mode", "two_stage"),
        "ckpt_dir": str(ckpt_dir),
        "committed_frames": committed,
        "committed_gops": int(manifest.get("fragment_count") or 0),
        "resume_from_frame": int(manifest.get("next_frame_idx") or committed),
        "next_seq_num": int(manifest.get("next_seq_num") or 1),
        "next_dts": int(manifest.get("next_dts") or 0),
        "checkpoint_bytes": total_bytes,
    }


def find_latest_checkpoint(
    task_dir: Path,
    run_key: str | None = None,
    *,
    workflow_mode: str | None = None,
) -> dict[str, Any] | None:
    """在任务目录下查找最新有效检查点摘要（可选限定 run_key 或 workflow_mode）。"""
    root = task_dir / "exec_checkpoint"
    if not root.is_dir():
        return None
    if run_key is not None:
        summary = inspect_checkpoint_summary(root / run_key)
        if summary is not None and workflow_mode is not None and summary.get("workflow_mode") != workflow_mode:
            return None
        return summary
    candidates: list[tuple[float, dict[str, Any]]] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    for sub in entries:
        try:
            if not sub.is_dir():
                continue
            summary = inspect_checkpoint_summary(sub)
            if summary is not None:
                if workflow_mode is not None and summary.get("workflow_mode") != workflow_mode:
                    continue
                mtime = (sub / MANIFEST_NAME).stat().st_mtime
                candidates.append((mtime, summary))
        except OSError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


class LocalCheckpoint:
    """管理单个 run_key 对应的本地 GOP 级 fMP4 检查点。"""

    def __init__(
        self,
        ckpt_dir: Path,
        *,
        run_key: str,
        video_id: str,
        analysis_id: str,
        fps: Fraction,
        workflow_mode: str = "two_stage",
        safety_floor: int = DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    ) -> None:
        self.ckpt_dir = ckpt_dir
        self.run_key = run_key
        self.video_id = video_id
        self.analysis_id = analysis_id
        self.fps = fps
        self.workflow_mode = workflow_mode
        self.safety_floor = max(0, int(safety_floor))
        self.timescale, self.step = _step_for_fps(fps)

        self.manifest_path = ckpt_dir / MANIFEST_NAME
        self.init_path = ckpt_dir / INIT_NAME
        self.stream_path = ckpt_dir / STREAM_NAME
        self.last_rep_path = ckpt_dir / LAST_REP_NAME
        self.mapping_path = ckpt_dir / MAPPING_NAME

        self.init_bytes: bytes | None = None
        self.init_parsed: fmp4.Init | None = None
        self.stream_bytes: int = 0
        self.committed_frames: int = 0
        self.next_seq_num: int = 1
        self.next_dts: int = 0
        self.fragments: list[dict[str, Any]] = []
        self.last_rep_idx: int | None = None
        self.last_rep_sha256: str | None = None
        self.last_rep_size: int | None = None

    def _empty_state(self) -> dict[str, Any]:
        return {
            "committed_frames": 0,
            "next_frame_idx": 0,
            "fragment_count": 0,
            "next_seq_num": 1,
            "next_dts": 0,
            "stream_bytes": 0,
            "checkpoint_bytes": 0,
            "last_rep_idx": None,
            "truncated_bytes": 0,
            "truncated_fragments": 0,
        }

    def clear(self) -> None:
        if self.ckpt_dir.exists():
            shutil.rmtree(self.ckpt_dir, ignore_errors=True)
        parent = self.ckpt_dir.parent
        if parent.name == "exec_checkpoint" and parent.is_dir():
            try:
                if not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass
        self.init_bytes = None
        self.init_parsed = None
        self.stream_bytes = 0
        self.committed_frames = 0
        self.next_seq_num = 1
        self.next_dts = 0
        self.fragments = []
        self.last_rep_idx = None
        self.last_rep_sha256 = None
        self.last_rep_size = None

    def _write_manifest(self) -> None:
        payload = {
            "schema_version": 1,
            "workflow_mode": self.workflow_mode,
            "run_key": self.run_key,
            "video_id": self.video_id,
            "analysis_id": self.analysis_id,
            "timescale": self.timescale,
            "step": self.step,
            "extradata_hash": self.init_parsed.extradata_hash if self.init_parsed else None,
            "committed_frames": self.committed_frames,
            "next_frame_idx": self.committed_frames,
            "fragment_count": len(self.fragments),
            "next_seq_num": self.next_seq_num,
            "next_dts": self.next_dts,
            "stream_bytes": self.stream_bytes,
            "last_rep_idx": self.last_rep_idx,
            "last_rep_sha256": self.last_rep_sha256,
            "last_rep_size": self.last_rep_size,
            "fragments": self.fragments,
        }
        atomic_record(self.manifest_path, payload)

    def load_and_recover(self, total_frames: int) -> dict[str, Any]:
        """校验并从崩溃/尾部截断中恢复至最后一个完整闭合 GOP 检查点。"""
        manifest = load_record(self.manifest_path)
        if (
            not manifest
            or not self.init_path.is_file()
            or not self.stream_path.is_file()
            or manifest.get("run_key") != self.run_key
            or manifest.get("workflow_mode", "two_stage") != self.workflow_mode
            or manifest.get("analysis_id") != self.analysis_id
            or manifest.get("timescale") != self.timescale
            or manifest.get("step") != self.step
        ):
            self.clear()
            return self._empty_state()

        try:
            init_bytes = self.init_path.read_bytes()
            init = fmp4.Init.parse(init_bytes)
        except Exception as exc:
            LOG.warning("检查点 init.mp4 损坏，丢弃检查点从头开始：%s", exc)
            self.clear()
            return self._empty_state()

        if init.timescale != self.timescale or (
            manifest.get("extradata_hash") and init.extradata_hash != manifest.get("extradata_hash")
        ):
            LOG.warning("检查点 init.mp4 时间基或 extradata 与计划不匹配，丢弃检查点")
            self.clear()
            return self._empty_state()

        raw_frags = manifest.get("fragments")
        if not isinstance(raw_frags, list):
            self.clear()
            return self._empty_state()

        actual_size = self.stream_path.stat().st_size
        valid_frags: list[dict[str, Any]] = []
        valid_offset = 0
        valid_frames = 0
        valid_seq = 1
        valid_dts = 0

        with self.stream_path.open("rb") as stream_file:
            for item in raw_frags:
                if not isinstance(item, dict):
                    break
                offset = item.get("offset")
                length = item.get("length")
                expected_sha = item.get("sha256")
                if (
                    not isinstance(offset, int)
                    or not isinstance(length, int)
                    or offset != valid_offset
                    or length <= 0
                    or offset + length > actual_size
                ):
                    break
                stream_file.seek(offset)
                frag_bytes = stream_file.read(length)
                if len(frag_bytes) != length:
                    break
                if expected_sha and hashlib.sha256(frag_bytes).hexdigest() != expected_sha:
                    LOG.warning("检查点碎片 seq=%s SHA-256 校验失败，截断至此边界", valid_seq)
                    break
                try:
                    frag_frames = fmp4.verify_fragment(
                        frag_bytes,
                        init,
                        expected_seq=valid_seq,
                        expected_dts=valid_dts,
                        step=self.step,
                    )
                except MediaError as exc:
                    LOG.warning("检查点碎片 seq=%s 结构校验失败 (%s)，截断至此边界", valid_seq, exc)
                    break
                if valid_frames + frag_frames > total_frames:
                    LOG.warning("检查点帧数超出总帧数，截断至此边界")
                    break
                valid_frags.append(
                    {
                        "seq": valid_seq,
                        "offset": offset,
                        "length": length,
                        "frames": frag_frames,
                        "dts": valid_dts,
                        "sha256": hashlib.sha256(frag_bytes).hexdigest(),
                    }
                )
                valid_offset += length
                valid_frames += frag_frames
                valid_seq += 1
                valid_dts += frag_frames * self.step

        truncated_bytes = max(0, actual_size - valid_offset)
        truncated_frags = max(0, len(raw_frags) - len(valid_frags))

        mapping_needs_truncate = False
        if self.workflow_mode == "direct_3stage":
            if not self.mapping_path.is_file():
                LOG.warning("direct_3stage 检查点缺失 mapping.bin，丢弃检查点从头开始")
                self.clear()
                return self._empty_state() | {
                    "truncated_bytes": actual_size,
                    "truncated_fragments": len(raw_frags),
                }
            mapping_size = self.mapping_path.stat().st_size
            avail_rows = mapping_size // _MAPPING_ROW.size
            if avail_rows < valid_frames:
                LOG.warning(
                    "direct_3stage 检查点 mapping.bin 行数 (%s) 少于碎片帧数 (%s)，回退至完整 GOP 边界",
                    avail_rows,
                    valid_frames,
                )
                while valid_frags and valid_frames > avail_rows:
                    dropped = valid_frags.pop()
                    valid_frames -= int(dropped["frames"])
                    valid_offset -= int(dropped["length"])
                    valid_seq -= 1
                    valid_dts -= int(dropped["frames"]) * self.step
                    truncated_frags += 1
                truncated_bytes = max(0, actual_size - valid_offset)
            if mapping_size != valid_frames * _MAPPING_ROW.size:
                mapping_needs_truncate = True

        if valid_frames == 0:
            self.clear()
            return self._empty_state() | {
                "truncated_bytes": actual_size,
                "truncated_fragments": len(raw_frags),
            }

        # 若为 direct_3stage，核验 last_rep_idx 与 mapping.bin 最后一帧的 rep 保持一致
        recovered_last_rep_idx = manifest.get("last_rep_idx")
        if self.workflow_mode == "direct_3stage" and (truncated_bytes > 0 or truncated_frags > 0):
            # 截断后旧 last_rep.yuv 可能指向已被丢弃的 GOP，清空引用交由上层按 mapping.bin 补算
            last_row_rep = self._read_mapping_row_at(valid_frames - 1)[0]
            if recovered_last_rep_idx != last_row_rep:
                recovered_last_rep_idx = None

        self.init_bytes = init_bytes
        self.init_parsed = init
        self.stream_bytes = valid_offset
        self.committed_frames = valid_frames
        self.next_seq_num = valid_seq
        self.next_dts = valid_dts
        self.fragments = valid_frags
        self.last_rep_idx = recovered_last_rep_idx
        self.last_rep_sha256 = manifest.get("last_rep_sha256") if recovered_last_rep_idx is not None else None
        self.last_rep_size = manifest.get("last_rep_size") if recovered_last_rep_idx is not None else None

        if mapping_needs_truncate and self.mapping_path.is_file():
            with self.mapping_path.open("r+b") as mf:
                mf.truncate(valid_frames * _MAPPING_ROW.size)
                mf.flush()
                os.fsync(mf.fileno())

        if truncated_bytes > 0 or truncated_frags > 0:
            LOG.warning(
                "检查点恢复：截断尾部未提交数据 %s B（丢弃 %s 个异常碎片），恢复至帧 %s/%s",
                truncated_bytes,
                truncated_frags,
                valid_frames,
                total_frames,
            )
            with self.stream_path.open("r+b") as stream_file:
                stream_file.truncate(valid_offset)
                stream_file.flush()
                os.fsync(stream_file.fileno())
            self._write_manifest()

        return {
            "committed_frames": self.committed_frames,
            "next_frame_idx": self.committed_frames,
            "fragment_count": len(self.fragments),
            "next_seq_num": self.next_seq_num,
            "next_dts": self.next_dts,
            "stream_bytes": self.stream_bytes,
            "checkpoint_bytes": self.total_bytes(),
            "last_rep_idx": self.last_rep_idx,
            "truncated_bytes": truncated_bytes,
            "truncated_fragments": truncated_frags,
        }

    def total_bytes(self) -> int:
        total = len(self.init_bytes) if self.init_bytes is not None else 0
        total += self.stream_bytes
        if self.last_rep_path.is_file():
            total += self.last_rep_path.stat().st_size
        if self.mapping_path.is_file():
            total += self.mapping_path.stat().st_size
        return total

    def _read_mapping_row_at(self, index: int) -> tuple[int, int]:
        with self.mapping_path.open("rb") as mf:
            mf.seek(index * _MAPPING_ROW.size)
            raw = mf.read(_MAPPING_ROW.size)
            if len(raw) != _MAPPING_ROW.size:
                raise MediaError(f"mapping.bin 读取越界：index={index}")
            return _MAPPING_ROW.unpack(raw)

    def load_mapping_rows(self) -> list[tuple[int, int]]:
        """读取已提交的 [0, committed_frames) 映射行 [(rep_idx, is_infer), ...]。"""
        if self.committed_frames <= 0:
            return []
        if not self.mapping_path.is_file():
            raise MediaError("检查点缺少 mapping.bin")
        expected = self.committed_frames * _MAPPING_ROW.size
        with self.mapping_path.open("rb") as mf:
            data = mf.read(expected)
        if len(data) != expected:
            raise MediaError(f"mapping.bin 大小不匹配：expected={expected}, got={len(data)}")
        return list(_MAPPING_ROW.iter_unpack(data))

    def ensure_init(self, init_bytes: bytes) -> fmp4.Init:
        parsed = fmp4.Init.parse(init_bytes)
        if parsed.timescale != self.timescale:
            raise MediaError(f"fMP4 时间基 {parsed.timescale} 与计划 {self.timescale} 不兼容")
        if self.init_parsed is not None:
            self.init_parsed.compatible(parsed)
            return self.init_parsed
        self.ckpt_dir.mkdir(parents=True, exist_ok=True)
        atomic_bytes(self.init_path, init_bytes)
        self.init_bytes = init_bytes
        self.init_parsed = parsed
        return parsed

    def commit_fragment(
        self,
        init_bytes: bytes,
        frag_bytes: bytes,
        *,
        seq: int,
        dts: int,
        frames: int,
        last_rep_idx: int | None,
        last_rep_bytes: bytes | None,
        mapping_delta: Sequence[tuple[int, int]] | None = None,
    ) -> dict[str, Any]:
        """原子追加单个已验证闭合 GOP 碎片并同步刷新检查点清单。"""
        est_write = len(frag_bytes) + (len(last_rep_bytes) if last_rep_bytes else 0) + (
            len(mapping_delta) * _MAPPING_ROW.size if mapping_delta is not None else 0
        ) + 65536
        try:
            ensure_disk_space(
                self.ckpt_dir,
                est_write,
                safety_floor=self.safety_floor,
                label="检查点目录",
            )
        except DiskSpaceError as exc:
            exc.progress_saved = self.committed_frames > 0
            raise
        self.ckpt_dir.mkdir(parents=True, exist_ok=True)
        self.ensure_init(init_bytes)
        if seq != self.next_seq_num or dts != self.next_dts:
            raise MediaError(
                f"提交碎片序号或 DTS 不连续：seq={seq}/{self.next_seq_num}, dts={dts}/{self.next_dts}"
            )
        if self.workflow_mode == "direct_3stage":
            if mapping_delta is None or len(mapping_delta) != frames:
                raise MediaError(
                    f"direct_3stage 提交碎片必须携带等长 mapping_delta：got={None if mapping_delta is None else len(mapping_delta)}, expected={frames}"
                )

        frag_sha = hashlib.sha256(frag_bytes).hexdigest()
        try:
            mode = "r+b" if self.stream_path.is_file() else "wb"
            with self.stream_path.open(mode) as stream_file:
                stream_file.seek(self.stream_bytes)
                stream_file.write(frag_bytes)
                stream_file.truncate(self.stream_bytes + len(frag_bytes))
                stream_file.flush()
                os.fsync(stream_file.fileno())

            if mapping_delta is not None:
                buf = bytearray(len(mapping_delta) * _MAPPING_ROW.size)
                for i, (rep_idx, is_infer) in enumerate(mapping_delta):
                    _MAPPING_ROW.pack_into(buf, i * _MAPPING_ROW.size, int(rep_idx), 1 if is_infer else 0)
                m_mode = "r+b" if self.mapping_path.is_file() else "wb"
                base_offset = self.committed_frames * _MAPPING_ROW.size
                with self.mapping_path.open(m_mode) as mf:
                    mf.seek(base_offset)
                    mf.write(buf)
                    mf.truncate(base_offset + len(buf))
                    mf.flush()
                    os.fsync(mf.fileno())

            if last_rep_idx is not None and last_rep_bytes is not None:
                atomic_bytes(self.last_rep_path, last_rep_bytes)
                self.last_rep_idx = last_rep_idx
                self.last_rep_sha256 = hashlib.sha256(last_rep_bytes).hexdigest()
                self.last_rep_size = len(last_rep_bytes)

            entry = {
                "seq": seq,
                "offset": self.stream_bytes,
                "length": len(frag_bytes),
                "frames": frames,
                "dts": dts,
                "sha256": frag_sha,
            }
            self.fragments.append(entry)
            self.stream_bytes += len(frag_bytes)
            self.committed_frames += frames
            self.next_seq_num += 1
            self.next_dts += frames * self.step
            self._write_manifest()
        except OSError as exc:
            if is_enospc(exc):
                raise DiskSpaceError(
                    f"检查点写入失败，磁盘空间不足：{self.ckpt_dir}（{exc}）",
                    target_path=str(self.ckpt_dir),
                    progress_saved=self.committed_frames > 0,
                ) from exc
            raise

        return {
            "committed_frames": self.committed_frames,
            "fragment_count": len(self.fragments),
            "next_seq_num": self.next_seq_num,
            "next_dts": self.next_dts,
            "checkpoint_bytes": self.total_bytes(),
        }

    def load_last_rep(self, expected_rep_idx: int, expected_size: int) -> bytes | None:
        """读取并校验上次保存的跨 GOP 代表帧超分字节，缺失或损坏返回 None。"""
        if self.last_rep_idx != expected_rep_idx:
            return None
        if self.last_rep_size != expected_size or not self.last_rep_sha256:
            return None
        if not self.last_rep_path.is_file():
            return None
        try:
            payload = self.last_rep_path.read_bytes()
        except OSError:
            return None
        if len(payload) != expected_size:
            return None
        if hashlib.sha256(payload).hexdigest() != self.last_rep_sha256:
            return None
        return payload

    def assemble_mp4(self, target_path: Path) -> Path:
        """合并 init.mp4 与已提交的 stream.m4s 碎片为完整临时 MP4 视频轨。"""
        if not self.init_path.is_file() or not self.stream_path.is_file():
            raise MediaError("检查点文件不完整，无法合并编码视频流")
        expected_bytes = self.init_path.stat().st_size + self.stream_bytes
        try:
            ensure_disk_space(
                target_path,
                expected_bytes,
                safety_floor=self.safety_floor,
                label="合并视频轨",
            )
        except DiskSpaceError as exc:
            exc.progress_saved = self.committed_frames > 0
            raise
        target_path.parent.mkdir(parents=True, exist_ok=True)
        safe_unlink(target_path)
        try:
            with target_path.open("xb") as dst:
                with self.init_path.open("rb") as init_f:
                    shutil.copyfileobj(init_f, dst, length=4 * 1024 * 1024)
                remaining = self.stream_bytes
                with self.stream_path.open("rb") as stream_f:
                    while remaining > 0:
                        chunk = stream_f.read(min(remaining, 4 * 1024 * 1024))
                        if not chunk:
                            raise MediaError("检查点 stream.m4s 字节不足")
                        dst.write(chunk)
                        remaining -= len(chunk)
                dst.flush()
                os.fsync(dst.fileno())
        except OSError as exc:
            safe_unlink(target_path)
            if is_enospc(exc):
                raise DiskSpaceError(
                    f"合并视频轨时磁盘空间不足：{target_path.parent}（{exc}）",
                    target_path=str(target_path.parent),
                    progress_saved=self.committed_frames > 0,
                ) from exc
            raise
        return target_path
