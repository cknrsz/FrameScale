"""媒体探测、FFmpeg 管道、精准抽帧、缩略图生成、编码与严格输出校验。"""
from __future__ import annotations

import bisect
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from threading import Thread
from typing import Any, Callable, Iterator

import numpy as np

from framescale import config
from framescale.common import (
    DEFAULT_DISK_SAFETY_FLOOR_BYTES,
    LOG,
    SUBPROCESS_FLAGS,
    CancelledError,
    DiskSpaceError,
    EnvironmentError,
    MediaError,
    PausedError,
    VfrMediaError,
    atomic_bytes,
    command,
    ensure_disk_space,
    is_enospc,
    phase,
    safe_replace,
    safe_unlink,
)

try:
    import av as _av
    from av.video.reformatter import Colorspace as _AvColorspace
except Exception:
    _av = None
    _AvColorspace = None


class DecodeAbortedError(Exception):
    """预览解码被最新请求抢占、主动释放或客户端断开而提前中止。"""


def pyav_available() -> bool:
    """检查当前运行环境是否可用 PyAV（libav 进程内解码）。"""
    return _av is not None

COLORS = {
    "color_range": "-color_range",
    "color_space": "-colorspace",
    "color_transfer": "-color_trc",
    "color_primaries": "-color_primaries",
    "chroma_location": "-chroma_sample_location",
}
SIGNATURE = (
    "codec_name",
    "width",
    "height",
    "pix_fmt",
    "profile",
    "level",
    "has_b_frames",
    "sample_aspect_ratio",
    "field_order",
    *COLORS,
    "extradata_hash",
)
EMPTY = {None, "unknown", "unspecified", "N/A"}
FRAME_FIELDS = (
    "pts,best_effort_timestamp,duration,pkt_duration,key_frame,width,height,pix_fmt,"
    "interlaced_frame,color_range,color_space,color_transfer,color_primaries,"
    "chroma_location"
)


def ffmpeg_base(cfg: config.AppConfig | None = None) -> list[str]:
    exe = cfg.ffmpeg_bin if cfg is not None else config.resolve_tool(config.FFMPEG_COMMAND, "FFMPEG_BIN")
    return [exe, "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin"]


def ffprobe_base(cfg: config.AppConfig | None = None) -> list[str]:
    exe = cfg.ffprobe_bin if cfg is not None else config.resolve_tool(config.FFPROBE_COMMAND, "FFPROBE_BIN")
    return [exe, "-v", "error", "-of", "json"]


def automatic_encoder_threads() -> int:
    if hasattr(os, "sched_getaffinity"):
        cpus = len(os.sched_getaffinity(0))
    else:
        cpus = getattr(os, "process_cpu_count", os.cpu_count)()
    return max(1, (cpus or 1) - 2)


@dataclass(frozen=True)
class Encoding:
    codec: str = config.VIDEO_CODEC
    pixel_format: str = config.PIXEL_FORMAT
    crf: int = config.CRF
    preset: str = config.X264_PRESET
    refs: int = config.REFERENCE_FRAMES
    b_frames: int = config.MAX_B_FRAMES
    gop_seconds: int = 2
    threads: int | None = None
    cq: int = config.NVENC_CQ

    def parameters(self, fps: Fraction) -> dict:
        if self.codec not in {"libx264", "h264_nvenc"} or self.pixel_format != "yuv420p" or self.b_frames != 0:
            raise MediaError("分段/流式编码要求 H.264、yuv420p、B 帧为 0")
        if not (1 <= self.refs <= 16 and self.gop_seconds > 0):
            raise MediaError("refs 或 GOP 超出支持范围")
        if self.threads is not None and (type(self.threads) is not int or self.threads < 1):
            raise MediaError("编码线程数须为正整数")
        options = asdict(self)
        if self.codec == "libx264":
            del options["cq"]
            options["threads"] = automatic_encoder_threads() if self.threads is None else self.threads
        else:
            if not 1 <= self.cq <= 51:
                raise MediaError("NVENC CQ 须在 1 至 51 之间")
            for key in ("crf", "refs", "threads"):
                del options[key]
            options.update(rc="vbr", bitrate=0, forced_idr=1)
        return options | {
            "gop": max(1, round(fps * self.gop_seconds)),
            "open_gop": 0,
            "scenecut": 0,
            "track_timescale": track_timescale(fps),
        }

    def ffmpeg_args(self, fps: Fraction) -> list:
        options = self.parameters(fps)
        args = [
            "-c:v",
            self.codec,
            "-pix_fmt",
            "+" + self.pixel_format,
            "-preset",
            self.preset,
            "-g",
            options["gop"],
            "-bf",
            self.b_frames,
        ]
        if self.codec == "libx264":
            return args + [
                "-crf",
                self.crf,
                "-refs",
                self.refs,
                "-x264-params",
                "open-gop=0:scenecut=0",
                "-threads",
                options["threads"],
            ]
        return args + [
            "-rc",
            options["rc"],
            "-cq",
            self.cq,
            "-b:v",
            options["bitrate"],
            "-forced-idr",
            options["forced_idr"],
            "-no-scenecut",
            1,
            "-flags",
            "+cgop",
        ]

    def check_available(self, cfg: config.AppConfig | None = None) -> None:
        base = ffmpeg_base(cfg)
        if self.codec == "h264_nvenc":
            command(
                [
                    *base,
                    "-f",
                    "lavfi",
                    "-i",
                    "color=s=640x360:r=24",
                    *self.ffmpeg_args(Fraction(24)),
                    "-frames:v",
                    1,
                    "-f",
                    "null",
                    "-",
                ],
                error=EnvironmentError,
                timeout=30,
            )
        else:
            out = command([base[0], "-hide_banner", "-h", "encoder=libx264"], error=EnvironmentError, timeout=15)
            if b"Encoder libx264" not in out:
                raise EnvironmentError("FFmpeg 缺少 libx264 编码器")


def check_encoder(codec: str, cfg: config.AppConfig | None = None) -> dict[str, object]:
    """检测指定编码器是否可用（不抛异常，用于 check/API 状态展示）。"""
    preset = (cfg.nvenc_preset if cfg is not None else config.NVENC_PRESET) if codec == "h264_nvenc" else (
        cfg.x264_preset if cfg is not None else config.X264_PRESET
    )
    enc = Encoding(codec=codec, preset=preset)
    try:
        enc.check_available(cfg)
        return {"available": True, "detail": f"{codec} (preset={preset}) 可用"}
    except Exception as exc:
        return {"available": False, "detail": str(exc).splitlines()[-1] if str(exc) else repr(exc)}


def resolve_encoding_with_fallback(
    encoding: Encoding,
    cfg: config.AppConfig | None = None,
) -> tuple[Encoding, str | None]:
    """校验编码器可用性；当 h264_nvenc 不可用时自动稳定回退到 CPU libx264。"""
    if encoding.codec == "h264_nvenc":
        try:
            encoding.check_available(cfg)
            return encoding, None
        except Exception as exc:
            reason = str(exc).splitlines()[-1] if str(exc) else repr(exc)
            x264_preset = cfg.x264_preset if cfg is not None else config.X264_PRESET
            fallback = Encoding(
                codec="libx264",
                crf=int(encoding.crf),
                cq=int(encoding.cq),
                preset=str(x264_preset),
                refs=int(encoding.refs),
                b_frames=int(encoding.b_frames),
                gop_seconds=int(encoding.gop_seconds),
                threads=encoding.threads,
            )
            LOG.warning(
                "当前环境不可用 h264_nvenc（%s），已自动回退使用 CPU libx264 编码（preset=%s, crf=%d）",
                reason,
                fallback.preset,
                fallback.crf,
            )
            fallback.check_available(cfg)
            return fallback, reason
    encoding.check_available(cfg)
    return encoding, None


@dataclass(frozen=True)
class Media:
    stream: dict
    info: dict
    fps: Fraction
    frames: int
    pts: tuple[int, ...] = ()
    keyframes: tuple[int, ...] = ()
    scale_override: int | None = None
    probed: bool = True
    media_type: str = "video"
    stream_index: int = 0
    cover_streams: tuple[dict, ...] = ()

    @property
    def is_image(self) -> bool:
        return self.media_type == "image"

    @property
    def has_cover(self) -> bool:
        return bool(self.cover_streams)

    @property
    def size(self) -> tuple[int, int]:
        return self.stream["width"], self.stream["height"]

    @property
    def default_scale(self) -> int:
        return scale_for_height(self.size[1])

    @property
    def scale(self) -> int:
        return self.default_scale if self.scale_override is None else self.scale_override

    @property
    def duration_s(self) -> float:
        return float(self.frames / self.fps) if self.fps > 0 else 0.0

    @property
    def colors(self) -> dict:
        return {key: self.stream[key] for key in COLORS if self.stream.get(key) not in EMPTY}


def resolve_scale(height: int, scale_mode: str = "auto") -> int:
    if scale_mode == "auto":
        return scale_for_height(height)
    if scale_mode in {"2", "3", "4"}:
        return int(scale_mode)
    raise MediaError(f"不支持的倍率配置：{scale_mode}")


def output_paths(
    input_path: Path,
    output_dir: Path,
    scale: int,
    *,
    output_format: str | None = None,
    media_type: str = "video",
) -> tuple[Path, Path]:
    if media_type == "image":
        if output_format is not None:
            fmt = str(output_format).strip().lower().lstrip(".")
            if fmt not in config.SUPPORTED_IMAGE_OUTPUT_FORMATS:
                raise MediaError(f"不支持的输出图片格式：{output_format}")
        else:
            fmt = config.DEFAULT_IMAGE_OUTPUT_FORMAT
        extension = ".jpg" if fmt == "jpeg" else f".{fmt}"
    elif output_format is not None:
        fmt = str(output_format).strip().lower().lstrip(".")
        if fmt not in config.SUPPORTED_OUTPUT_FORMATS:
            raise MediaError(f"不支持的输出视频格式：{output_format}")
        extension = f".{fmt}"
    else:
        extension = input_path.suffix.lower() if input_path.suffix.lower() in {".mp4", ".mkv"} else ".mkv"
    final_path = output_dir / f"{input_path.stem}_x{scale}{extension}"
    temp_path = final_path.with_name(f"{final_path.stem}.part{final_path.suffix}")
    return final_path, temp_path


def scale_for_height(height: int) -> int:
    return 4 if height < 540 else 2


def track_timescale(fps: Fraction) -> int:
    return fps.numerator * max(1, (10_000 + fps.numerator - 1) // fps.numerator)


def output_size(size: tuple[int, int], scale: int) -> tuple[int, int]:
    width, height = (value * scale for value in size)
    if width % 2 or height % 2:
        raise MediaError(f"输出 {width}×{height} 含奇数宽高，yuv420p 无法编码")
    return width, height


def probe(path: Path, *args, cfg: config.AppConfig | None = None) -> dict:
    return json.loads(command([*ffprobe_base(cfg), *args, path]))


def describe(path: Path, *, cfg: config.AppConfig | None = None) -> dict:
    return probe(path, "-show_streams", "-show_format", "-show_chapters", "-show_data_hash", "sha256", cfg=cfg)


STANDARD_CFR_RATES: tuple[Fraction, ...] = (
    Fraction(24000, 1001),
    Fraction(24, 1),
    Fraction(25, 1),
    Fraction(30000, 1001),
    Fraction(30, 1),
    Fraction(50, 1),
    Fraction(60000, 1001),
    Fraction(60, 1),
)


def _is_cover_video_stream(stream: dict) -> bool:
    """判断视频流是否为内嵌封面或时间缩略图流（attached_pic / timed_thumbnails）。"""
    if stream.get("codec_type") != "video":
        return False
    disp = stream.get("disposition") or {}
    return bool(disp.get("attached_pic") or disp.get("timed_thumbnails"))


def cover_streams(info: dict) -> list[dict]:
    """提取全部内嵌封面视频流（attached_pic / timed_thumbnails）。"""
    return [stream for stream in info.get("streams", []) if _is_cover_video_stream(stream)]


def classify_video_streams(info: dict) -> tuple[dict, list[dict]]:
    """将视频流拆分为主视频流与封面流；仅当主视频流恰好为 1 条时放行。"""
    main_streams: list[dict] = []
    covers: list[dict] = []
    for stream in info.get("streams", []):
        if stream.get("codec_type") != "video":
            continue
        if _is_cover_video_stream(stream):
            covers.append(stream)
        else:
            main_streams.append(stream)
    if len(main_streams) != 1:
        raise MediaError("仅支持一个主视频流，额外常规视频流暂不支持")
    return main_streams[0], covers


def video_stream(info: dict) -> dict:
    return classify_video_streams(info)[0]


def packet_rows(
    path: Path,
    *,
    stream_index: int | None = None,
    allow_missing_pts: bool = False,
    cfg: config.AppConfig | None = None,
) -> list[dict]:
    """仅解封装不解码地提取指定视频流的包 PTS / duration / keyframe 标记（紧凑 compact 输出）。"""
    exe = cfg.ffprobe_bin if cfg is not None else config.resolve_tool(config.FFPROBE_COMMAND, "FFPROBE_BIN")
    selector = str(stream_index) if stream_index is not None else "v:0"
    raw = command(
        [
            exe,
            "-v",
            "error",
            "-select_streams",
            selector,
            "-show_packets",
            "-show_entries",
            "packet=pts,duration,flags",
            "-of",
            "compact=p=0:nk=0",
            path,
        ]
    )
    rows: list[dict] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        pts: int | None = None
        duration: int | None = None
        flags = ""
        for part in line.split("|"):
            key, sep, val = part.partition("=")
            if not sep:
                continue
            if key == "pts" and val and val != "N/A":
                try:
                    pts = int(val)
                except ValueError as exc:
                    raise MediaError(f"无法解析视频包 PTS：{val}") from exc
            elif key == "duration" and val and val != "N/A":
                try:
                    duration = int(val)
                except ValueError as exc:
                    raise MediaError(f"无法解析视频包 duration：{val}") from exc
            elif key == "flags":
                flags = val
        rows.append({"pts": pts, "duration": duration, "key_frame": "K" in flags})
    if not allow_missing_pts:
        if any(r["pts"] is None for r in rows):
            raise VfrMediaError("视频包缺少有效 PTS，无法验证 CFR")
        # 存在 B 帧时包输出按解码序（DTS），需按显示序（PTS）排序后再校验 CFR 与关键帧索引
        rows.sort(key=lambda r: r["pts"])
    return rows


def timing_packets(stream: dict, rows: list[dict], fps: Fraction) -> None:
    tick = Fraction(stream["time_base"])
    step = 1 / fps
    if not rows or tick >= step / 2:
        raise MediaError("无视频帧，或时间基太粗，无法验证 CFR")
    if stream.get("start_pts") not in (0, None):
        raise VfrMediaError("视频流具有非零起始时间戳")
    last = -1
    for index, row in enumerate(rows):
        pts = row.get("pts")
        if pts is None or pts <= last or abs(pts * tick - index * step) > tick / 2:
            raise VfrMediaError(f"VFR、非零起点或异常 PTS：帧 {index}，PTS {pts}，帧率 {fps}")
        duration = row.get("duration")
        if duration and abs(duration * tick - step) > tick:
            raise VfrMediaError(f"帧 {index} 的显示时长异常")
        last = pts
    declared = stream.get("duration_ts")
    if declared is not None and abs(declared * tick - len(rows) * step) > tick:
        raise VfrMediaError("视频流声明的时长与 CFR 帧数不符")


def frame_rows(
    path: Path,
    *,
    stream_index: int | None = None,
    cfg: config.AppConfig | None = None,
) -> list[dict]:
    selector = str(stream_index) if stream_index is not None else "v:0"
    return probe(
        path,
        "-select_streams",
        selector,
        "-show_frames",
        "-show_entries",
        f"frame={FRAME_FIELDS}",
        cfg=cfg,
    ).get("frames", [])


def timing(stream: dict, rows: list[dict], fps: Fraction, *, source: bool = False) -> None:
    tick = Fraction(stream["time_base"])
    step = 1 / fps
    if not rows or tick >= step / 2:
        raise MediaError("无视频帧，或时间基太粗，无法验证 CFR")
    if stream.get("start_pts") not in (0, None):
        raise VfrMediaError("视频流具有非零起始时间戳")
    last = -1
    for index, row in enumerate(rows):
        pts = row.get("pts")
        if (
            pts is None
            or pts != row.get("best_effort_timestamp")
            or pts <= last
            or abs(pts * tick - index * step) > tick / 2
        ):
            raise VfrMediaError(f"VFR、非零起点或异常 PTS：帧 {index}，PTS {pts}，帧率 {fps}")
        if (row["width"], row["height"], row["pix_fmt"]) != (
            stream["width"],
            stream["height"],
            stream["pix_fmt"],
        ):
            raise MediaError(f"帧 {index} 的编码尺寸或像素格式中途变化")
        if row.get("interlaced_frame"):
            raise MediaError("隔行扫描视频暂不支持")
        if source and any(row.get(key) not in EMPTY | {stream.get(key)} for key in COLORS):
            raise MediaError(f"帧 {index} 的色彩属性与流声明不一致")
        duration = row.get("duration", row.get("pkt_duration"))
        if duration and abs(duration * tick - step) > tick:
            raise VfrMediaError(f"帧 {index} 的显示时长异常")
        last = pts
    declared = stream.get("duration_ts")
    if declared is not None and abs(declared * tick - len(rows) * step) > tick:
        raise VfrMediaError("视频流声明的时长与 CFR 帧数不符")


def _parse_positive_fraction(raw: Any) -> Fraction | None:
    try:
        val = Fraction(str(raw))
        return val if val > 0 else None
    except (ValueError, ZeroDivisionError, TypeError):
        return None


def snap_standard_fps(
    avg_fps: Fraction | float,
    *,
    median_interval_s: float | None = None,
) -> Fraction:
    """将平均帧率或中位帧间隔吸附到最接近的标准恒定帧率，非标准帧率四舍五入取整。"""
    avg_val = float(avg_fps) if avg_fps and float(avg_fps) > 0 else 0.0
    med_fps = (1.0 / median_interval_s) if (median_interval_s is not None and median_interval_s > 0) else 0.0
    if avg_val > 0 and med_fps > 0:
        # 若均值被长静帧严重拉偏（与中位帧率差异超过 25%），优先信任中位帧间隔
        measured = med_fps if abs(avg_val - med_fps) / med_fps > 0.25 else avg_val
    else:
        measured = avg_val or med_fps
    if measured <= 0:
        return Fraction(24, 1)

    closest = min(STANDARD_CFR_RATES, key=lambda r: abs(measured - float(r)) / float(r))
    if abs(measured - float(closest)) / float(closest) <= 0.04:
        return closest
    return Fraction(max(1, round(measured)), 1)


def probe_vfr_target_fps(
    path: Path,
    info: dict,
    stream: dict,
    *,
    cfg: config.AppConfig | None = None,
) -> tuple[Fraction, int]:
    """探测 VFR 视频的目标吸附标准帧率与估算输出总帧数。"""
    avg_frac = _parse_positive_fraction(stream.get("avg_frame_rate"))
    nom_frac = _parse_positive_fraction(stream.get("r_frame_rate"))
    base_fps = avg_frac or nom_frac or Fraction(24, 1)

    median_interval_s: float | None = None
    packet_count = 0
    try:
        rows = packet_rows(
            path,
            stream_index=int(stream.get("index", 0)),
            allow_missing_pts=True,
            cfg=cfg,
        )
        packet_count = len(rows)
        pts_list = sorted(int(r["pts"]) for r in rows if r.get("pts") is not None)
        time_base = Fraction(str(stream["time_base"])) if stream.get("time_base") else None
        if time_base and len(pts_list) >= 2:
            deltas = [b - a for a, b in zip(pts_list, pts_list[1:]) if b > a]
            if deltas:
                deltas.sort()
                mid = len(deltas) // 2
                med_ticks = deltas[mid] if len(deltas) % 2 else (deltas[mid - 1] + deltas[mid]) / 2.0
                if med_ticks > 0:
                    median_interval_s = float(med_ticks * time_base)
    except Exception as exc:
        LOG.debug("采样 VFR 包间隔失败，回退 avg_frame_rate (%s)：%s", path.name, exc)

    target_fps = snap_standard_fps(base_fps, median_interval_s=median_interval_s)
    dur_s = 0.0
    duration_ts = stream.get("duration_ts")
    time_base_raw = stream.get("time_base")
    if duration_ts is not None and time_base_raw:
        try:
            dur_s = float(Fraction(int(duration_ts)) * Fraction(str(time_base_raw)))
        except (ValueError, ZeroDivisionError, TypeError):
            pass
    if dur_s <= 0:
        for raw_dur in (stream.get("duration"), (info.get("format") or {}).get("duration")):
            if raw_dur is not None and raw_dur != "N/A":
                try:
                    val = float(raw_dur)
                    if val > 0:
                        dur_s = val
                        break
                except (ValueError, TypeError):
                    pass
    if dur_s > 0:
        est_frames = max(1, round(dur_s * float(target_fps)))
    elif packet_count > 0:
        est_frames = packet_count
    else:
        est_frames = _estimate_frame_count(info, stream, target_fps)
    return target_fps, max(1, est_frames)


def select_cfr_encoder(cfg: config.AppConfig | None = None) -> tuple[str, list[str]]:
    """选择 VFR→CFR 转换编码器：优先高速高画质 h264_nvenc，不可用时回退 libx264。"""
    try:
        Encoding(codec="h264_nvenc", preset="p2", cq=15, b_frames=0).check_available(cfg)
        return (
            "h264_nvenc",
            ["-c:v", "h264_nvenc", "-preset", "p2", "-rc", "vbr", "-cq", "15", "-b:v", "0", "-bf", "0"],
        )
    except Exception as exc:
        LOG.info("VFR→CFR 转换检测 h264_nvenc 不可用（%s），自动回退 libx264", exc)
    return (
        "libx264",
        ["-c:v", "libx264", "-preset", "veryfast", "-crf", "15", "-bf", "0"],
    )


def _parse_out_time_us(fields: dict[str, str]) -> float | None:
    for key in ("out_time_us", "out_time_ms"):
        raw = fields.get(key)
        if raw and raw != "N/A":
            try:
                val = float(raw)
                if val >= 0:
                    return val
            except ValueError:
                pass
    return None


def convert_vfr_to_cfr(
    source_path: Path,
    target_path: Path,
    *,
    stream: dict,
    target_fps: Fraction,
    estimated_frames: int,
    cfg: config.AppConfig | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    pause_event: threading.Event | None = None,
    disk_check: Callable[[], None] | None = None,
) -> Path:
    """将 VFR 视频的主视频流转为纯视频轨 CFR 中间文件（支持进度上报、暂停/取消中断清理与磁盘水位线）。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = target_path.with_name(f"{target_path.stem}.part{target_path.suffix}")
    safe_unlink(part_path)

    est_total = max(1, int(estimated_frames))
    if disk_check is not None:
        disk_check()
    else:
        reserve_bytes = int((cfg.reserve_gib if cfg is not None else 2.0) * (1024**3))
        ensure_disk_space(
            target_path.parent,
            max(64 * 1024 * 1024, int(source_path.stat().st_size)),
            reserve_bytes,
            safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
            label="帧率转换临时目录",
        )

    codec_name, enc_args = select_cfr_encoder(cfg)
    stream_idx = int(stream.get("index", 0))
    gop = max(1, round(float(target_fps) * 2))
    timescale = track_timescale(target_fps)

    color_args: list[str] = []
    for key, flag in COLORS.items():
        val = stream.get(key)
        if val not in EMPTY:
            color_args.extend([flag, str(val)])

    cmd = [
        *ffmpeg_base(cfg),
        "-y",
        "-progress",
        "pipe:1",
        "-stats_period",
        "0.5",
        "-noautorotate",
        "-i",
        str(source_path),
        "-map",
        f"0:{stream_idx}",
        "-an",
        "-sn",
        "-dn",
        "-pix_fmt",
        "yuv420p",
        "-fps_mode",
        "cfr",
        "-r",
        f"{target_fps.numerator}/{target_fps.denominator}",
        "-g",
        str(gop),
        "-video_track_timescale",
        str(timescale),
        *color_args,
        *enc_args,
        "-avoid_negative_ts",
        "make_zero",
        "-movflags",
        "+faststart",
        str(part_path),
    ]
    LOG.info(
        "开始 VFR→CFR 转换：%s -> %s（流=0:%d，目标帧率=%s，估算=%d 帧，编码器=%s，GOP=%d）",
        source_path.name,
        target_path.name,
        stream_idx,
        target_fps,
        est_total,
        codec_name,
        gop,
    )

    started_at = time.monotonic()
    last_done = 0
    kwargs: dict[str, Any] = {"creationflags": SUBPROCESS_FLAGS} if os.name == "nt" else {}
    with phase(f"VFR→CFR 转换 {source_path.name} ({target_fps} fps)"), tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            **kwargs,
        )

        def _watch_progress() -> None:
            nonlocal last_done
            assert proc.stdout is not None
            try:
                for fields in ffmpeg_progress(proc.stdout):
                    raw_frame = fields.get("frame", "0").strip()
                    frame_num = int(raw_frame) if raw_frame.isdecimal() else last_done
                    done = max(last_done, frame_num)
                    last_done = done
                    speed_raw = fields.get("speed", "").strip() or None
                    elapsed = max(0.05, time.monotonic() - started_at)
                    fps_rate = round(done / elapsed, 2) if done > 0 else None
                    eff_total = max(est_total, done)
                    pct = min(99.9, (done / eff_total) * 100.0) if eff_total > 0 else 0.0
                    eta_s: float | None = None
                    if fps_rate and fps_rate > 0 and done < eff_total:
                        eta_s = round((eff_total - done) / fps_rate, 1)
                    elif speed_raw and speed_raw.endswith("x"):
                        try:
                            spd = float(speed_raw[:-1])
                            out_us = _parse_out_time_us(fields)
                            total_s = eff_total / float(target_fps)
                            if spd > 0 and out_us is not None:
                                rem_s = max(0.0, total_s - out_us / 1_000_000.0)
                                eta_s = round(rem_s / spd, 1)
                        except (ValueError, ZeroDivisionError):
                            pass
                    if on_progress is not None:
                        on_progress(
                            {
                                "stage": "converting_cfr",
                                "phase": "converting_cfr",
                                "done": done,
                                "total": eff_total,
                                "cfr_done": done,
                                "cfr_total": eff_total,
                                "cfr_percent": round(pct, 1),
                                "cfr_fps": str(target_fps),
                                "speed": speed_raw,
                                "eta_s": eta_s,
                                "encoder": codec_name,
                            }
                        )
            except Exception:
                pass

        reporter = Thread(target=_watch_progress, daemon=True, name="vfr-to-cfr-progress")
        reporter.start()
        last_disk_check = time.monotonic()
        try:
            if on_progress is not None:
                on_progress(
                    {
                        "stage": "converting_cfr",
                        "phase": "converting_cfr",
                        "done": 0,
                        "total": est_total,
                        "cfr_done": 0,
                        "cfr_total": est_total,
                        "cfr_percent": 0.0,
                        "cfr_fps": str(target_fps),
                        "speed": None,
                        "eta_s": None,
                        "encoder": codec_name,
                    }
                )
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    proc.kill()
                    proc.wait(timeout=5.0)
                    raise CancelledError("帧率转换已取消")
                if pause_event is not None and pause_event.is_set():
                    proc.kill()
                    proc.wait(timeout=5.0)
                    raise PausedError("帧率转换已暂停（未完成的转换文件已清理）")
                now = time.monotonic()
                if now - last_disk_check >= 1.0:
                    last_disk_check = now
                    try:
                        if disk_check is not None:
                            disk_check()
                        else:
                            reserve_bytes = int((cfg.reserve_gib if cfg is not None else 2.0) * (1024**3))
                            ensure_disk_space(
                                target_path.parent,
                                0,
                                reserve_bytes,
                                safety_floor=DEFAULT_DISK_SAFETY_FLOOR_BYTES,
                                label="帧率转换临时目录",
                            )
                    except DiskSpaceError:
                        proc.kill()
                        proc.wait(timeout=5.0)
                        raise
                time.sleep(0.15)
            status = proc.wait()
            reporter.join(timeout=3.0)
            errors.seek(0)
            detail = errors.read().decode("utf-8", "replace")
            if status or detail:
                msg = f"VFR→CFR 转换失败 ({status})：{detail[-4000:]}"
                if is_enospc(detail):
                    raise DiskSpaceError(msg, target_path=str(target_path.parent), progress_saved=False)
                raise MediaError(msg)
        except BaseException:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5.0)
                except Exception:
                    pass
            reporter.join(timeout=2.0)
            safe_unlink(part_path)
            raise

    # 转换完成后立即验证输出确实满足 CFR 规范，再原子提交
    try:
        inspect_source(part_path, cfg=cfg)
        safe_replace(part_path, target_path)
    except BaseException:
        safe_unlink(part_path)
        raise
    return target_path


def _validate_stream_and_fps(
    info: dict,
    scale_override: int | None,
    *,
    allow_vfr: bool = False,
) -> tuple[dict, list[dict], Fraction]:
    """执行容器/流级校验并解析有理数帧率（不含 packet_rows 包级扫描）。"""
    stream, covers = classify_video_streams(info)
    effective_scale = scale_for_height(stream["height"]) if scale_override is None else scale_override
    output_size((stream["width"], stream["height"]), effective_scale)
    if stream["pix_fmt"] != "yuv420p" or stream.get("field_order") not in EMPTY | {"progressive"}:
        raise MediaError("仅支持 8 位渐进 yuv420p 解码帧")
    if stream.get("color_transfer") in {"smpte2084", "arib-std-b67"}:
        raise MediaError("HDR 传输函数暂不支持")
    if stream.get("color_range") not in EMPTY | {"tv"}:
        raise MediaError("全范围 YUV 暂不支持")
    if stream.get("side_data_list") or stream.get("tags", {}).get("rotate", "0") != "0":
        raise MediaError("显示旋转、HDR 或其他视频流 side data 暂不支持")
    if any(item["codec_type"] not in {"video", "audio", "subtitle", "attachment"} for item in info["streams"]):
        raise MediaError("发现数据流或其他无法保真的媒体流")
    try:
        fps = Fraction(stream["avg_frame_rate"])
        nominal = Fraction(stream["r_frame_rate"])
    except (ValueError, ZeroDivisionError, KeyError) as exc:
        if allow_vfr:
            fallback_fps = _parse_positive_fraction(stream.get("avg_frame_rate")) or _parse_positive_fraction(
                stream.get("r_frame_rate")
            )
            if fallback_fps is not None:
                return stream, covers, snap_standard_fps(fallback_fps)
        raise VfrMediaError("无法得到可信的有理数帧率") from exc
    if fps <= 0 or fps != nominal or fps.numerator > 120_000:
        if allow_vfr and (fps > 0 or nominal > 0):
            return stream, covers, snap_standard_fps(fps if fps > 0 else nominal)
        raise VfrMediaError(f"帧率声明不兼容：avg={fps}，r={nominal}")
    return stream, covers, fps


def _estimate_frame_count(info: dict, stream: dict, fps: Fraction) -> int:
    """从容器/流级元数据估算总帧数（不执行 packet_rows 扫描）。"""
    nb = stream.get("nb_frames")
    if nb is not None:
        nb_str = str(nb).strip()
        if nb_str.isdecimal() and int(nb_str) > 0:
            return int(nb_str)
    duration_ts = stream.get("duration_ts")
    time_base = stream.get("time_base")
    if duration_ts is not None and time_base:
        try:
            dur = float(Fraction(int(duration_ts)) * Fraction(str(time_base)))
            if dur > 0 and fps > 0:
                return max(1, round(dur * float(fps)))
        except (ValueError, ZeroDivisionError, TypeError):
            pass
    for raw_dur in (stream.get("duration"), (info.get("format") or {}).get("duration")):
        if raw_dur is not None and raw_dur != "N/A":
            try:
                dur = float(raw_dur)
                if dur > 0 and fps > 0:
                    return max(1, round(dur * float(fps)))
            except (ValueError, TypeError):
                pass
    return 0


def inspect_image(
    path: Path,
    *,
    scale_override: int | None = None,
) -> Media:
    """读取图片尺寸与基础格式元数据（支持 EXIF 方向校正与奇数宽高）。"""
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            width, height = int(img.width), int(img.height)
            fmt_name = (raw_img.format or path.suffix.lstrip(".") or "image").lower()
            mode = str(raw_img.mode)
    except Exception as exc:
        raise MediaError(f"无法读取图片文件：{path.name}（{exc}）") from exc
    if width <= 0 or height <= 0:
        raise MediaError(f"图片尺寸无效：{width}×{height}")
    stream = {
        "codec_type": "image",
        "codec_name": fmt_name,
        "width": width,
        "height": height,
        "pix_fmt": mode,
        "sample_aspect_ratio": "1:1",
    }
    return Media(
        stream=stream,
        info={"format": {"format_name": fmt_name}, "streams": [stream]},
        fps=Fraction(1),
        frames=1,
        pts=(0,),
        keyframes=(0,),
        scale_override=scale_override,
        probed=True,
        media_type="image",
    )


def _image_has_alpha(img: Any) -> bool:
    if img.mode in {"RGBA", "LA", "PA"}:
        return True
    if img.mode == "P" and "transparency" in img.info:
        return True
    return False


def image_to_rgb_and_alpha(path: Path) -> tuple[tuple[int, int], bytes, bytes | None, str]:
    """读取图片并拆分为 RGB24 原始字节与可选 Alpha 通道（已应用 EXIF 方向）。"""
    from PIL import Image, ImageOps

    try:
        with Image.open(path) as raw_img:
            orig_mode = str(raw_img.mode)
            has_alpha = _image_has_alpha(raw_img)
            img = ImageOps.exif_transpose(raw_img)
            if has_alpha:
                rgba = img.convert("RGBA")
                r, g, b, a = rgba.split()
                rgb = Image.merge("RGB", (r, g, b))
                return (int(rgb.width), int(rgb.height)), rgb.tobytes(), a.tobytes(), orig_mode
            rgb = img.convert("RGB")
            return (int(rgb.width), int(rgb.height)), rgb.tobytes(), None, orig_mode
    except Exception as exc:
        raise MediaError(f"无法解码图片文件：{path.name}（{exc}）") from exc


def rgb_nut_writer(path: Path, size: tuple[int, int], *, cfg: config.AppConfig | None = None):
    """将单帧 RGB24 原始像素打包为 rawvideo-in-NUT（供 Video2X 无损色彩超分）。"""
    width, height = size
    return media_pipe(
        [
            *ffmpeg_base(cfg),
            "-y",
            "-f",
            "rawvideo",
            "-pixel_format",
            "rgb24",
            "-video_size",
            f"{width}x{height}",
            "-framerate",
            "1",
            "-i",
            "pipe:0",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "copy",
            "-f",
            "nut",
            path,
        ],
        write=True,
    )


def read_nut_rgb24_frame(path: Path, size: tuple[int, int], *, cfg: config.AppConfig | None = None) -> bytes:
    """从单帧 RGB24 NUT 文件读出精确的 RGB24 字节流并校验长度。"""
    expected = int(size[0]) * int(size[1]) * 3
    with media_pipe(
        [
            *ffmpeg_base(cfg),
            "-i",
            path,
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "+rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
    ) as pipe:
        data = read_frame(pipe, expected)
        if pipe.read(1):
            raise MediaError(f"图片超分输出包含多余字节：{path.name}")
        return data


def save_upscaled_image(
    rgb_bytes: bytes,
    out_size: tuple[int, int],
    target_path: Path,
    *,
    alpha_bytes: bytes | None = None,
    in_size: tuple[int, int] | None = None,
    output_format: str = config.DEFAULT_IMAGE_OUTPUT_FORMAT,
) -> Path:
    """将超分后的 RGB24 像素与可选 Alpha 通道合成为目标图片并原子落盘（默认 PNG）。"""
    from PIL import Image

    fmt = str(output_format or config.DEFAULT_IMAGE_OUTPUT_FORMAT).strip().lower().lstrip(".")
    if fmt not in config.SUPPORTED_IMAGE_OUTPUT_FORMATS:
        raise MediaError(f"不支持的输出图片格式：{output_format}")
    pil_fmt = "JPEG" if fmt in {"jpg", "jpeg"} else fmt.upper()

    rgb_img = Image.frombytes("RGB", out_size, rgb_bytes)
    if alpha_bytes is not None and in_size is not None:
        alpha_img = Image.frombytes("L", in_size, alpha_bytes)
        if alpha_img.size != out_size:
            alpha_img = alpha_img.resize(out_size, Image.Resampling.LANCZOS)
        if pil_fmt == "JPEG":
            bg = Image.new("RGB", out_size, (255, 255, 255))
            bg.paste(rgb_img, mask=alpha_img)
            out_img = bg
        else:
            out_img = Image.merge("RGBA", (*rgb_img.split(), alpha_img))
    else:
        out_img = rgb_img

    buf = io.BytesIO()
    save_kwargs: dict[str, Any] = {"format": pil_fmt}
    if pil_fmt in {"JPEG", "WEBP"}:
        save_kwargs["quality"] = 95
    out_img.save(buf, **save_kwargs)
    atomic_bytes(target_path, buf.getvalue())
    return target_path


def validate_upscaled_image(path: Path, expected_size: tuple[int, int]) -> dict[str, Any]:
    """校验超分输出图片存在、可完整解码且尺寸匹配预期。"""
    from PIL import Image

    if not path.is_file() or path.stat().st_size == 0:
        raise MediaError(f"输出图片不存在或为空：{path}")
    try:
        with Image.open(path) as img:
            img.load()
            actual_size = (int(img.width), int(img.height))
            fmt = (img.format or path.suffix.lstrip(".")).lower()
            mode = str(img.mode)
    except Exception as exc:
        raise MediaError(f"输出图片完整性校验失败：{path.name}（{exc}）") from exc
    if actual_size != expected_size:
        raise MediaError(f"输出图片尺寸不符：{actual_size}，预期 {expected_size}")
    return {
        "width": actual_size[0],
        "height": actual_size[1],
        "format": fmt,
        "mode": mode,
        "size_bytes": path.stat().st_size,
    }


def extract_image_preview_bytes(
    path: Path,
    *,
    fmt: str = "jpeg",
    quality: int = 85,
    max_width: int | None = None,
    bg_color: tuple[int, int, int] = (13, 19, 27),
) -> bytes:
    """将本地图片编码为缩略图/预览字节（支持 EXIF 方向校正与透明底合成）。"""
    from PIL import Image, ImageOps

    fmt_lower = "jpeg" if fmt.lower() == "jpg" else fmt.lower()
    if fmt_lower not in {"jpeg", "png", "webp"}:
        raise MediaError(f"不支持的图片格式：{fmt}")
    try:
        with Image.open(path) as raw_img:
            has_alpha = _image_has_alpha(raw_img)
            img = ImageOps.exif_transpose(raw_img)
            if has_alpha:
                rgba = img.convert("RGBA")
                if fmt_lower == "jpeg":
                    bg = Image.new("RGB", rgba.size, bg_color)
                    bg.paste(rgba, mask=rgba.split()[3])
                    img = bg
                else:
                    img = rgba
            elif img.mode not in {"RGB", "RGBA"}:
                img = img.convert("RGB")
            if max_width is not None and img.width > max_width:
                target_h = max(1, round(img.height * (max_width / img.width)))
                img = img.resize((max_width, target_h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            save_kwargs: dict[str, Any] = {"format": fmt_lower.upper()}
            if fmt_lower in {"jpeg", "webp"}:
                save_kwargs["quality"] = quality
            img.save(buf, **save_kwargs)
            return buf.getvalue()
    except Exception as exc:
        raise MediaError(f"无法生成图片预览：{path.name}（{exc}）") from exc


def inspect_source_light(
    path: Path,
    *,
    scale_override: int | None = None,
    cfg: config.AppConfig | None = None,
) -> Media:
    """轻量元数据探测：仅调用 describe 读取容器/流级元数据并做流级校验，不执行 packet_rows 扫描。"""
    if path.suffix.lower() in config.SUPPORTED_IMAGE_EXTENSIONS:
        return inspect_image(path, scale_override=scale_override)
    info = describe(path, cfg=cfg)
    stream, covers, fps = _validate_stream_and_fps(info, scale_override, allow_vfr=True)
    estimated_frames = _estimate_frame_count(info, stream, fps)
    return Media(
        stream=stream,
        info=info,
        fps=fps,
        frames=estimated_frames,
        pts=(),
        keyframes=(),
        scale_override=scale_override,
        probed=False,
        stream_index=int(stream.get("index", 0)),
        cover_streams=tuple(covers),
    )


def inspect_source(
    path: Path,
    *,
    scale_override: int | None = None,
    cfg: config.AppConfig | None = None,
) -> Media:
    """完整包级深度探测：执行流级校验 + packet_rows + timing_packets 精确校验 CFR/PTS/keyframes。"""
    if path.suffix.lower() in config.SUPPORTED_IMAGE_EXTENSIONS:
        return inspect_image(path, scale_override=scale_override)
    info = describe(path, cfg=cfg)
    stream, covers, fps = _validate_stream_and_fps(info, scale_override, allow_vfr=False)
    stream_idx = int(stream.get("index", 0))
    rows = packet_rows(path, stream_index=stream_idx, cfg=cfg)
    timing_packets(stream, rows, fps)
    return Media(
        stream=stream,
        info=info,
        fps=fps,
        frames=len(rows),
        pts=tuple(row["pts"] for row in rows),
        keyframes=tuple(index for index, row in enumerate(rows) if row.get("key_frame")),
        scale_override=scale_override,
        probed=True,
        stream_index=stream_idx,
        cover_streams=tuple(covers),
    )


def frame_bytes(size: tuple[int, int]) -> int:
    width, height = size
    return width * height + 2 * ((width + 1) // 2) * ((height + 1) // 2)


def ffmpeg_progress(stream):
    fields = {}
    with stream:
        for line in stream:
            key, _, value = line.decode("ascii", "replace").strip().partition("=")
            fields[key] = value.strip()
            if key == "progress":
                yield fields
                fields = {}


def _consume_encoding_progress(stream, codec: str, total: int, callback: Callable[[int, str], None]) -> None:
    for fields in ffmpeg_progress(stream):
        raw_frame = fields.get("frame", "0")
        frame_num = int(raw_frame) if raw_frame.isdecimal() else 0
        speed = fields.get("speed", "N/A")
        callback(min(frame_num, total), speed)


@contextmanager
def media_pipe(args, *, write: bool = False, progress_cb=None):
    args = list(map(str, args))
    LOG.debug("%s", args)
    kwargs = {"creationflags": SUBPROCESS_FLAGS} if os.name == "nt" else {}
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if write else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if write and progress_cb is None else subprocess.PIPE,
            stderr=errors,
            **kwargs,
        )
        pipe = proc.stdin if write else proc.stdout
        reporter = None
        try:
            if progress_cb is not None:
                codec, total, callback = progress_cb
                reporter = Thread(target=_consume_encoding_progress, args=(proc.stdout, codec, total, callback))
                reporter.start()
            yield pipe
            pipe.close()
            status = proc.wait()
            errors.seek(0)
            detail = errors.read().decode("utf-8", "replace")
            if status or detail:
                raise MediaError(f"FFmpeg 管道错误 ({status})：{detail[-4000:]}")
        except BaseException as exc:
            proc.kill()
            try:
                pipe.close()
            except BrokenPipeError:
                pass
            proc.wait()
            if isinstance(exc, BrokenPipeError):
                errors.seek(0)
                raise MediaError(errors.read().decode("utf-8", "replace")[-4000:]) from exc
            raise
        finally:
            if reporter is not None:
                reporter.join()


def raw_args(size: tuple[int, int], fps: Fraction) -> list[str]:
    width, height = size
    return [
        "-f",
        "rawvideo",
        "-pixel_format",
        "yuv420p",
        "-video_size",
        f"{width}x{height}",
        "-framerate",
        str(fps),
        "-i",
        "pipe:0",
    ]


def raw_reader(
    path: Path,
    count: int | None = None,
    *,
    stream_index: int | None = None,
    cfg: config.AppConfig | None = None,
):
    limit = [] if count is None else ["-frames:v", str(count)]
    map_spec = f"0:{stream_index}" if stream_index is not None else "0:v:0"
    return media_pipe(
        [
            *ffmpeg_base(cfg),
            "-noautorotate",
            "-i",
            path,
            "-map",
            map_spec,
            *limit,
            "-fps_mode",
            "passthrough",
            "-threads",
            "2",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "+yuv420p",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
    )


def raw_reader_from(
    path: Path,
    source: Media,
    start_frame: int = 0,
    count: int | None = None,
    *,
    cfg: config.AppConfig | None = None,
):
    """从指定帧号精准起步顺序解码原始 yuv420p 帧（使用关键帧前移 seek + trim=start_pts）。"""
    if start_frame <= 0:
        return raw_reader(path, count=count, stream_index=source.stream_index, cfg=cfg)
    if start_frame >= source.frames:
        raise MediaError(f"起始帧越界：{start_frame} >= {source.frames}")
    keys = source.keyframes
    key_at = bisect.bisect_right(keys, start_frame) - 1
    kf_index = keys[key_at] if key_at >= 0 else 0
    time_base = Fraction(source.stream["time_base"])
    micros = max(0, int(source.pts[kf_index] * time_base * 1_000_000) - 1000)
    seek = ["-ss", f"{micros // 1_000_000}.{micros % 1_000_000:06d}"]
    filters = ["-vf", f"trim=start_pts={source.pts[start_frame]}"]
    limit = [] if count is None else ["-frames:v", str(count)]
    return media_pipe(
        [
            *ffmpeg_base(cfg),
            "-filter_threads",
            "1",
            "-copyts",
            *seek,
            "-noautorotate",
            "-i",
            path,
            "-map",
            f"0:{source.stream_index}",
            *filters,
            *limit,
            "-fps_mode",
            "passthrough",
            "-threads",
            "2",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "+yuv420p",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
    )


def read_frame(pipe, size: int) -> bytes:
    data = pipe.read(size)
    if len(data) != size:
        raise MediaError(f"原始帧读取不完整：{len(data)}/{size} B")
    return data


def lossless_writer(path: Path, size: tuple[int, int], fps: Fraction, *, cfg: config.AppConfig | None = None):
    return media_pipe(
        [
            *ffmpeg_base(cfg),
            *raw_args(size, fps),
            "-fps_mode",
            "passthrough",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-slicecrc",
            "1",
            "-threads",
            "2",
            "-f",
            "nut",
            path,
        ],
        write=True,
    )


def raw_nut_writer(path: Path, size: tuple[int, int], fps: Fraction, *, cfg: config.AppConfig | None = None):
    """快速将原始 yuv420p 帧打包为 rawvideo-in-NUT（无压缩开销，直接喂给 Video2X）。"""
    return media_pipe(
        [
            *ffmpeg_base(cfg),
            *raw_args(size, fps),
            "-fps_mode",
            "passthrough",
            "-c:v",
            "copy",
            "-f",
            "nut",
            path,
        ],
        write=True,
    )


def extract_frame_raw(
    path: Path,
    source: Media,
    index: int,
    *,
    cfg: config.AppConfig | None = None,
) -> bytes:
    """使用 -copyts + 关键帧前移 1000µs + trim=start_pts 精准抽取单帧 yuv420p 字节。"""
    if not 0 <= index < source.frames:
        raise MediaError(f"帧号越界：{index}（总帧数 {source.frames}）")
    seek: list[str] = []
    filters: list[str] = []
    if index > 0:
        keys = source.keyframes
        key_at = bisect.bisect_right(keys, index) - 1
        kf_index = keys[key_at] if key_at >= 0 else 0
        time_base = Fraction(source.stream["time_base"])
        micros = max(0, int(source.pts[kf_index] * time_base * 1_000_000) - 1000)
        seek = ["-ss", f"{micros // 1_000_000}.{micros % 1_000_000:06d}"]
        filters = ["-vf", f"trim=start_pts={source.pts[index]}"]

    size_bytes = frame_bytes(source.size)
    with media_pipe(
        [
            *ffmpeg_base(cfg),
            "-filter_threads",
            "1",
            "-copyts",
            *seek,
            "-noautorotate",
            "-i",
            path,
            "-map",
            f"0:{source.stream_index}",
            *filters,
            "-frames:v",
            "1",
            "-fps_mode",
            "passthrough",
            "-threads",
            "1",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "+yuv420p",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
    ) as pipe:
        data = read_frame(pipe, size_bytes)
        if pipe.read(1):
            raise MediaError(f"单帧抽取返回了额外字节：frame={index}")
        return data


def _av_frame_to_yuv420p_bytes(frame: Any) -> bytes:
    """将 PyAV VideoFrame 转为紧凑 yuv420p 字节（剥离 plane stride 填充，与 FFmpeg rawvideo 逐字节一致）。"""
    if frame.format.name != "yuv420p":
        frame = frame.reformat(format="yuv420p")
    w, h = int(frame.width), int(frame.height)
    cw, ch = (w + 1) // 2, (h + 1) // 2
    parts: list[bytes] = []
    for p_idx, (pw, ph) in enumerate(((w, h), (cw, ch), (cw, ch))):
        plane = frame.planes[p_idx]
        stride = int(plane.line_size)
        if stride == pw:
            parts.append(bytes(plane))
        else:
            mv = memoryview(plane)
            parts.append(b"".join(bytes(mv[r * stride : r * stride + pw]) for r in range(ph)))
    return b"".join(parts)


def _av_colorspace(color_space: str | None) -> Any:
    if _AvColorspace is None:
        return None
    if color_space == "bt709":
        return _AvColorspace.ITU709
    return _AvColorspace.ITU601


def _av_frame_to_image_bytes(
    frame: Any,
    *,
    fmt: str = "jpeg",
    quality: int = 88,
    max_width: int | None = None,
    color_space: str | None = None,
    fast_resize: bool = False,
    reformatter: Any | None = None,
    buffer: io.BytesIO | None = None,
) -> bytes:
    """使用 libswscale 直接将 PyAV VideoFrame 缩放并转换为 JPEG/PNG/WebP 字节（优先复用 Reformatter 零拷贝路径）。"""
    fmt_lower = "jpeg" if fmt.lower() == "jpg" else fmt.lower()
    if fmt_lower not in {"jpeg", "png", "webp"}:
        raise MediaError(f"不支持的图片格式：{fmt}")
    reformat_kwargs: dict[str, Any] = {}
    av_cs = _av_colorspace(color_space)
    if av_cs is not None:
        reformat_kwargs["src_colorspace"] = av_cs
    target_w = int(frame.width)
    target_h = int(frame.height)
    if max_width is not None and target_w > int(max_width):
        target_w = int(max_width)
        target_h = max(2, round(int(frame.height) * (target_w / int(frame.width))))
        if target_w % 2:
            target_w = max(2, target_w - 1)
        if target_h % 2:
            target_h = max(2, target_h - 1)
        reformat_kwargs["width"] = target_w
        reformat_kwargs["height"] = target_h
        reformat_kwargs["interpolation"] = "FAST_BILINEAR" if fast_resize else "LANCZOS"

    image = None
    rgb_frame = None
    if reformatter is not None:
        try:
            from PIL import Image

            rgb_frame = reformatter.reformat(frame, format="rgb24", **reformat_kwargs)
            plane = rgb_frame.planes[0]
            image = Image.frombuffer(
                "RGB",
                (int(rgb_frame.width), int(rgb_frame.height)),
                memoryview(plane),
                "raw",
                "RGB",
                int(plane.line_size),
                1,
            )
        except Exception:
            rgb_frame = None
            image = None

    if image is None:
        image = frame.to_image(**reformat_kwargs)

    buf = buffer if buffer is not None else io.BytesIO()
    if buffer is not None:
        buf.seek(0)
        buf.truncate(0)
    save_kwargs: dict[str, Any] = {"format": fmt_lower.upper()}
    if fmt_lower in {"jpeg", "webp"}:
        save_kwargs["quality"] = quality
    image.save(buf, **save_kwargs)
    return buf.getvalue()


def _estimate_av_frame_bytes(frame: Any, fallback_size: tuple[int, int]) -> int:
    try:
        total = sum(int(p.buffer_size) for p in frame.planes)
        if total > 0:
            return total
    except Exception:
        pass
    return frame_bytes(fallback_size)


class _PyAVFrameDecoder:
    """单视频进程内常驻 PyAV 解码器（多线程软解、受控活跃 GOP 帧 LRU、顺序步进零 seek、B 帧按 PTS 匹配）。"""

    _SEQ_STEP_LIMIT = 12
    DEFAULT_RAW_FRAME_CACHE_BYTES = 160 * 1024 * 1024

    def __init__(
        self,
        path: Path,
        source: Media,
        file_sig: tuple[int, int],
        *,
        max_frame_cache_bytes: int = DEFAULT_RAW_FRAME_CACHE_BYTES,
    ) -> None:
        if _av is None:
            raise EnvironmentError("当前环境未安装 PyAV")
        self.path = path
        self.file_sig = file_sig
        self.size = source.size
        self.pts = source.pts
        self.keyframes = source.keyframes
        self.stream_index = int(source.stream_index)
        self._pts_to_idx: dict[int, int] = {int(p): i for i, p in enumerate(self.pts)}
        self._max_frame_cache_bytes = max(0, int(max_frame_cache_bytes))
        self._frame_cache: OrderedDict[int, tuple[Any, int]] = OrderedDict()
        self._frame_cache_bytes = 0
        self._lock = threading.Lock()
        self._closing = False
        self._closed = False
        self._container: Any = None
        self._stream: Any = None
        self._codec_ctx: Any = None
        self._gen: Iterator[Any] | None = None
        # _cursor_idx strictly tracks the current decoder generator position (never mutated on LRU hit).
        self._cursor_idx: int | None = None
        self._last_raw_idx: int | None = None
        self._last_raw: bytes | None = None
        self._reformatter: Any = None
        self._encode_buf = io.BytesIO()
        self._open()

    def _open(self) -> None:
        container = _av.open(str(self.path), mode="r")
        try:
            streams = list(container.streams.video)
            if not streams:
                raise MediaError(f"视频文件不含视频流：{self.path}")
            stream = next((s for s in streams if int(getattr(s, "index", -1)) == self.stream_index), None)
            if stream is None:
                stream = next(
                    (
                        s
                        for s in streams
                        if not (
                            (getattr(s, "disposition", None) or {}).get("attached_pic")
                            or (getattr(s, "disposition", None) or {}).get("timed_thumbnails")
                        )
                    ),
                    streams[0],
                )
            codec_ctx = getattr(stream, "cctx", None) or getattr(stream, "codec_context", None)
            if codec_ctx is not None:
                try:
                    codec_ctx.thread_type = "AUTO"
                except Exception:
                    pass
                try:
                    codec_ctx.thread_count = 0
                except Exception:
                    pass
            reformatter_cls = getattr(getattr(_av, "video", None), "reformatter", None)
            if reformatter_cls is not None and hasattr(reformatter_cls, "VideoReformatter"):
                try:
                    self._reformatter = reformatter_cls.VideoReformatter()
                except Exception:
                    self._reformatter = None
            self._container = container
            self._stream = stream
            self._codec_ctx = codec_ctx
        except Exception:
            try:
                container.close()
            except Exception:
                pass
            raise

    def _cache_put_locked(self, index: int, frame: Any) -> None:
        if self._max_frame_cache_bytes <= 0 or frame is None:
            return
        est_bytes = _estimate_av_frame_bytes(frame, self.size)
        if est_bytes > self._max_frame_cache_bytes:
            return
        prev = self._frame_cache.pop(index, None)
        if prev is not None:
            self._frame_cache_bytes = max(0, self._frame_cache_bytes - prev[1])
        self._frame_cache[index] = (frame, est_bytes)
        self._frame_cache.move_to_end(index)
        self._frame_cache_bytes += est_bytes
        while self._frame_cache_bytes > self._max_frame_cache_bytes and len(self._frame_cache) > 1:
            _, (_, evicted_bytes) = self._frame_cache.popitem(last=False)
            self._frame_cache_bytes = max(0, self._frame_cache_bytes - evicted_bytes)

    def _cache_get_locked(self, index: int) -> Any | None:
        item = self._frame_cache.get(index)
        if item is None:
            return None
        self._frame_cache.move_to_end(index)
        return item[0]

    def _clear_frame_cache_locked(self) -> None:
        self._frame_cache.clear()
        self._frame_cache_bytes = 0

    def frame_cache_stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._frame_cache),
                "bytes": self._frame_cache_bytes,
                "max_bytes": self._max_frame_cache_bytes,
            }

    def mark_closing(self) -> None:
        self._closing = True

    def close(self) -> None:
        self._closing = True
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._gen = None
            self._cursor_idx = None
            self._last_raw_idx = None
            self._last_raw = None
            self._clear_frame_cache_locked()
            self._reformatter = None
            container = self._container
            self._container = None
            self._stream = None
            self._codec_ctx = None
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass

    def _iter_frames(self) -> Iterator[Any]:
        assert self._container is not None and self._stream is not None
        for packet in self._container.demux(self._stream):
            if packet.dts is None and packet.pts is None and packet.size == 0:
                continue
            for frame in packet.decode():
                yield frame
        # 冲刷解码器内部 B 帧延迟队列，确保视频尾部最后几帧不丢失
        if self._codec_ctx is not None:
            for frame in self._codec_ctx.decode(None):
                yield frame

    def _nearest_keyframe_index(self, index: int) -> int:
        if not self.keyframes:
            return 0
        key_at = bisect.bisect_right(self.keyframes, index) - 1
        return self.keyframes[key_at] if key_at >= 0 else 0

    def _check_abort(self, should_abort: Callable[[], bool] | None) -> None:
        if self._closing or self._closed:
            raise DecodeAbortedError("解码器正在关闭")
        if should_abort is not None and should_abort():
            raise DecodeAbortedError("解码请求已过期或被取消")

    def _advance_to_pts(
        self,
        target_pts: int,
        target_idx: int,
        should_abort: Callable[[], bool] | None,
    ) -> tuple[Any | None, bool]:
        """从当前生成器顺序解码直到匹配 target_pts，沿途保留活跃 GOP 帧到受控内存 LRU。"""
        assert self._gen is not None
        while True:
            self._check_abort(should_abort)
            try:
                frame = next(self._gen)
            except StopIteration:
                self._gen = None
                return None, False
            f_pts = frame.pts if frame.pts is not None else frame.dts
            if f_pts is None:
                continue
            f_pts_i = int(f_pts)
            mapped_idx = self._pts_to_idx.get(f_pts_i)
            if mapped_idx is not None:
                self._cursor_idx = mapped_idx
                self._cache_put_locked(mapped_idx, frame)
            if f_pts_i == target_pts:
                self._cursor_idx = target_idx
                self._cache_put_locked(target_idx, frame)
                return frame, False
            if f_pts_i > target_pts:
                return None, True

    def _seek_and_decode(
        self,
        seek_pts: int,
        target_pts: int,
        target_idx: int,
        should_abort: Callable[[], bool] | None,
    ) -> tuple[Any | None, bool]:
        assert self._container is not None and self._stream is not None
        self._gen = None
        self._cursor_idx = None
        self._container.seek(int(seek_pts), stream=self._stream, backward=True, any_frame=False)
        self._gen = self._iter_frames()
        return self._advance_to_pts(target_pts, target_idx, should_abort)

    def _decode_video_frame_locked(
        self,
        index: int,
        should_abort: Callable[[], bool] | None,
    ) -> Any:
        self._check_abort(should_abort)
        if not 0 <= index < len(self.pts):
            raise MediaError(f"帧号越界：{index}（总帧数 {len(self.pts)}）")
        if self._closed or self._container is None:
            raise DecodeAbortedError("解码器已关闭")

        cached_frame = self._cache_get_locked(index)
        if cached_frame is not None:
            return cached_frame

        target_pts = int(self.pts[index])
        kf_idx = self._nearest_keyframe_index(index)
        # 顺序步进（含 +1 步进、同 GOP 向前跳、以及 <=12 帧小步前进）直接继续解码，避免冗余 seek
        if self._gen is not None and self._cursor_idx is not None and self._cursor_idx < index:
            same_gop_forward = kf_idx <= self._cursor_idx
            small_step_forward = (index - self._cursor_idx) <= self._SEQ_STEP_LIMIT
            if same_gop_forward or small_step_forward:
                frame, _overshot = self._advance_to_pts(target_pts, index, should_abort)
                if frame is not None:
                    return frame

        # 精确关键帧回退 seek；若极端容器出现前冲（pts > target_pts），再兜底回到更早关键帧 / 0 号帧重扫
        kf_pts = int(self.pts[kf_idx])
        frame, overshot = self._seek_and_decode(kf_pts, target_pts, index, should_abort)
        if frame is not None:
            return frame

        if overshot or kf_idx > 0:
            self._check_abort(should_abort)
            prev_kf_candidates: list[int] = []
            if kf_idx > 0:
                key_at = bisect.bisect_left(self.keyframes, kf_idx) - 1
                if key_at >= 0:
                    prev_kf_candidates.append(int(self.pts[self.keyframes[key_at]]))
            if not prev_kf_candidates or prev_kf_candidates[-1] > int(self.pts[0]):
                prev_kf_candidates.append(int(self.pts[0]))
            for fallback_pts in prev_kf_candidates:
                self._check_abort(should_abort)
                frame, _ = self._seek_and_decode(fallback_pts, target_pts, index, should_abort)
                if frame is not None:
                    return frame

        self._gen = None
        self._cursor_idx = None
        raise MediaError(f"PyAV 未能精确解码目标帧：{index} (pts={target_pts})")

    def decode_frame_raw(self, index: int, *, should_abort: Callable[[], bool] | None = None) -> bytes:
        with self._lock:
            self._check_abort(should_abort)
            if self._last_raw_idx == index and self._last_raw is not None:
                return self._last_raw
            frame = self._decode_video_frame_locked(index, should_abort)
            self._check_abort(should_abort)
            raw = _av_frame_to_yuv420p_bytes(frame)
            self._last_raw_idx = index
            self._last_raw = raw
            return raw

    def decode_frame_image(
        self,
        index: int,
        *,
        fmt: str = "jpeg",
        quality: int = 85,
        max_width: int | None = None,
        color_space: str | None = None,
        fast_resize: bool = True,
        should_abort: Callable[[], bool] | None = None,
    ) -> bytes:
        with self._lock:
            frame = self._decode_video_frame_locked(index, should_abort)
            self._check_abort(should_abort)
            return _av_frame_to_image_bytes(
                frame,
                fmt=fmt,
                quality=quality,
                max_width=max_width,
                color_space=color_space,
                fast_resize=fast_resize,
                reformatter=self._reformatter,
                buffer=self._encode_buf,
            )


class _DecoderPoolEntry:
    __slots__ = ("decoder", "path", "file_sig", "last_used")

    def __init__(self, decoder: _PyAVFrameDecoder, path: Path, file_sig: tuple[int, int]) -> None:
        self.decoder = decoder
        self.path = path
        self.file_sig = file_sig
        self.last_used = time.monotonic()


class ResidentFrameDecoderPool:
    """按 video_id 管理的进程内常驻解码器池（线程安全、LRU 限制句柄数、空闲超时回收、PyAV 失败自动回退 FFmpeg）。"""

    def __init__(self, *, idle_timeout_s: float = 120.0, max_open: int = 4) -> None:
        self.idle_timeout_s = max(0.0, float(idle_timeout_s))
        self.max_open = max(1, int(max_open))
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, _DecoderPoolEntry] = OrderedDict()
        self._stop_event = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    def _ensure_reaper_locked(self) -> None:
        if self.idle_timeout_s <= 0 or self._stop_event.is_set():
            return
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_thread = threading.Thread(
            target=self._reaper_loop,
            daemon=True,
            name="preview-decoder-reaper",
        )
        self._reaper_thread.start()

    def _reaper_loop(self) -> None:
        interval = max(0.2, min(10.0, self.idle_timeout_s / 2.0)) if self.idle_timeout_s > 0 else 5.0
        while not self._stop_event.wait(interval):
            try:
                self.evict_idle()
            except Exception:
                pass

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int]:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))

    def active_count(self) -> int:
        with self._lock:
            return len(self._entries)

    def has_decoder(self, video_id: str) -> bool:
        with self._lock:
            return video_id in self._entries

    def configure(self, *, idle_timeout_s: float | None = None, max_open: int | None = None) -> None:
        to_close: list[_PyAVFrameDecoder] = []
        with self._lock:
            if idle_timeout_s is not None:
                self.idle_timeout_s = max(0.0, float(idle_timeout_s))
            if max_open is not None:
                self.max_open = max(1, int(max_open))
            while len(self._entries) > self.max_open:
                _, evicted = self._entries.popitem(last=False)
                evicted.decoder.mark_closing()
                to_close.append(evicted.decoder)
            if self.idle_timeout_s > 0 and self._entries:
                self._ensure_reaper_locked()
        for dec in to_close:
            dec.close()

    def evict_idle(self, *, now: float | None = None) -> int:
        if self.idle_timeout_s <= 0:
            return 0
        ts = time.monotonic() if now is None else now
        to_close: list[_PyAVFrameDecoder] = []
        with self._lock:
            stale_keys = [
                vid
                for vid, entry in self._entries.items()
                if (ts - entry.last_used) >= self.idle_timeout_s
            ]
            for vid in stale_keys:
                evicted = self._entries.pop(vid, None)
                if evicted is not None:
                    evicted.decoder.mark_closing()
                    to_close.append(evicted.decoder)
        for dec in to_close:
            dec.close()
        return len(to_close)

    def _get_or_open(self, video_id: str, path: Path, source: Media) -> _PyAVFrameDecoder:
        sig = self._file_sig(path)
        evicted_list: list[_PyAVFrameDecoder] = []
        with self._lock:
            entry = self._entries.get(video_id)
            if entry is not None:
                if entry.path == path and entry.file_sig == sig and not entry.decoder._closing:
                    entry.last_used = time.monotonic()
                    self._entries.move_to_end(video_id)
                    return entry.decoder
                self._entries.pop(video_id, None)
                entry.decoder.mark_closing()
                evicted_list.append(entry.decoder)
        for dec in evicted_list:
            dec.close()

        new_decoder = _PyAVFrameDecoder(path, source, sig)
        to_close_after: list[_PyAVFrameDecoder] = []
        with self._lock:
            # 并发创建竞态保护：若他人已放入有效句柄则关闭新建并复用旧句柄
            existing = self._entries.get(video_id)
            if existing is not None and existing.path == path and existing.file_sig == sig and not existing.decoder._closing:
                existing.last_used = time.monotonic()
                self._entries.move_to_end(video_id)
                chosen = existing.decoder
                new_decoder.mark_closing()
                to_close_after.append(new_decoder)
            else:
                if existing is not None:
                    existing.decoder.mark_closing()
                    to_close_after.append(existing.decoder)
                self._entries[video_id] = _DecoderPoolEntry(new_decoder, path, sig)
                self._entries.move_to_end(video_id)
                while len(self._entries) > self.max_open:
                    _, old_entry = self._entries.popitem(last=False)
                    old_entry.decoder.mark_closing()
                    to_close_after.append(old_entry.decoder)
                self._ensure_reaper_locked()
                chosen = new_decoder
        for dec in to_close_after:
            dec.close()
        return chosen

    def _discard_if_same(self, video_id: str, decoder: _PyAVFrameDecoder) -> None:
        removed: _PyAVFrameDecoder | None = None
        with self._lock:
            entry = self._entries.get(video_id)
            if entry is not None and entry.decoder is decoder:
                self._entries.pop(video_id, None)
                decoder.mark_closing()
                removed = decoder
        if removed is not None:
            removed.close()

    def _touch(self, video_id: str, decoder: _PyAVFrameDecoder) -> None:
        with self._lock:
            entry = self._entries.get(video_id)
            if entry is not None and entry.decoder is decoder:
                entry.last_used = time.monotonic()

    def extract_frame(
        self,
        video_id: str,
        path: Path,
        source: Media,
        index: int,
        *,
        cfg: config.AppConfig | None = None,
        should_abort: Callable[[], bool] | None = None,
    ) -> bytes:
        """优先使用常驻 PyAV 解码器提取单帧 yuv420p 字节；异常或缺失时安全回退 FFmpeg。"""
        if should_abort is not None and should_abort():
            raise DecodeAbortedError("解码请求已过期或被取消")
        if not 0 <= index < source.frames:
            raise MediaError(f"帧号越界：{index}（总帧数 {source.frames}）")
        if pyav_available() and source.pts and len(source.pts) == source.frames:
            decoder: _PyAVFrameDecoder | None = None
            try:
                decoder = self._get_or_open(video_id, path, source)
                raw = decoder.decode_frame_raw(index, should_abort=should_abort)
                self._touch(video_id, decoder)
                return raw
            except DecodeAbortedError:
                raise
            except Exception as exc:
                if decoder is not None:
                    self._discard_if_same(video_id, decoder)
                LOG.warning("PyAV 常驻解码失败，回退 FFmpeg 子进程 (%s frame=%d)：%s", video_id, index, exc)

        if should_abort is not None and should_abort():
            raise DecodeAbortedError("解码请求已过期或被取消")
        return extract_frame_raw(path, source, index, cfg=cfg)

    def extract_frame_image(
        self,
        video_id: str,
        path: Path,
        source: Media,
        index: int,
        *,
        fmt: str = "jpeg",
        quality: int = 85,
        max_width: int | None = None,
        fast_resize: bool = True,
        cfg: config.AppConfig | None = None,
        should_abort: Callable[[], bool] | None = None,
    ) -> bytes:
        """优先通过常驻 PyAV 解码器 + libswscale 直出预览图片字节；异常或缺失时安全回退 FFmpeg + PIL。"""
        if should_abort is not None and should_abort():
            raise DecodeAbortedError("解码请求已过期或被取消")
        if not 0 <= index < source.frames:
            raise MediaError(f"帧号越界：{index}（总帧数 {source.frames}）")
        color_space = source.colors.get("color_space")
        if pyav_available() and source.pts and len(source.pts) == source.frames:
            decoder: _PyAVFrameDecoder | None = None
            try:
                decoder = self._get_or_open(video_id, path, source)
                payload = decoder.decode_frame_image(
                    index,
                    fmt=fmt,
                    quality=quality,
                    max_width=max_width,
                    color_space=color_space,
                    fast_resize=fast_resize,
                    should_abort=should_abort,
                )
                self._touch(video_id, decoder)
                return payload
            except DecodeAbortedError:
                raise
            except Exception as exc:
                if decoder is not None:
                    self._discard_if_same(video_id, decoder)
                LOG.warning("PyAV 常驻预览编码失败，回退 FFmpeg 子进程 (%s frame=%d)：%s", video_id, index, exc)

        if should_abort is not None and should_abort():
            raise DecodeAbortedError("解码请求已过期或被取消")
        raw = extract_frame_raw(path, source, index, cfg=cfg)
        if should_abort is not None and should_abort():
            raise DecodeAbortedError("解码请求已过期或被取消")
        return yuv420p_to_image_bytes(
            raw,
            source.size,
            fmt=fmt,
            quality=quality,
            max_width=max_width,
            color_space=color_space,
            fast_resize=fast_resize,
        )

    def release(self, video_id: str) -> bool:
        """立即关闭指定视频的常驻解码器句柄（释放 Windows 文件锁）。"""
        with self._lock:
            entry = self._entries.pop(video_id, None)
            if entry is not None:
                entry.decoder.mark_closing()
        if entry is None:
            return False
        entry.decoder.close()
        return True

    def release_all(self) -> int:
        """立即关闭所有打开的常驻解码器句柄（池仍可继续复用）。"""
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
            for entry in entries:
                entry.decoder.mark_closing()
        for entry in entries:
            entry.decoder.close()
        return len(entries)

    def close(self) -> None:
        """停止空闲回收线程并关闭全部解码器句柄。"""
        self._stop_event.set()
        self.release_all()
        reaper = self._reaper_thread
        if reaper is not None and reaper.is_alive() and reaper is not threading.current_thread():
            reaper.join(timeout=1.0)
        self._reaper_thread = None


def yuv420p_to_rgb_array(
    raw_bytes: bytes,
    size: tuple[int, int],
    *,
    color_space: str | None = None,
) -> np.ndarray:
    """将 limited-range YUV420p 原始字节转为 uint8 RGB 数组。"""
    w, h = size
    cw, ch = (w + 1) // 2, (h + 1) // 2
    y_end = w * h
    u_end = y_end + cw * ch
    buf = np.frombuffer(raw_bytes, dtype=np.uint8)
    y = buf[:y_end].reshape(h, w).astype(np.float32)
    u = buf[y_end:u_end].reshape(ch, cw).repeat(2, axis=0).repeat(2, axis=1)[:h, :w].astype(np.float32)
    v = buf[u_end:].reshape(ch, cw).repeat(2, axis=0).repeat(2, axis=1)[:h, :w].astype(np.float32)

    y_scaled = (y - 16.0) * (255.0 / 219.0)
    u_c = u - 128.0
    v_c = v - 128.0
    if color_space == "bt709":
        r = y_scaled + 1.79274 * v_c
        g = y_scaled - 0.21325 * u_c - 0.53291 * v_c
        b = y_scaled + 2.11240 * u_c
    else:
        # 默认 BT.601 limited range
        r = y_scaled + 1.59603 * v_c
        g = y_scaled - 0.39176 * u_c - 0.81297 * v_c
        b = y_scaled + 2.01723 * u_c
    rgb = np.stack((r, g, b), axis=-1)
    return np.clip(rgb, 0, 255).astype(np.uint8)


def yuv420p_to_image_bytes(
    raw_bytes: bytes,
    size: tuple[int, int],
    *,
    fmt: str = "jpeg",
    quality: int = 88,
    max_width: int | None = None,
    color_space: str | None = None,
    fast_resize: bool = False,
) -> bytes:
    """将 yuv420p 原始帧编码为 JPEG/PNG/WebP 图片字节。"""
    fmt_lower = fmt.lower()
    if fmt_lower == "jpg":
        fmt_lower = "jpeg"
    if fmt_lower not in {"jpeg", "png", "webp"}:
        raise MediaError(f"不支持的图片格式：{fmt}")

    if _av is not None and size[0] % 2 == 0 and size[1] % 2 == 0:
        try:
            w, h = size
            arr = np.frombuffer(raw_bytes, dtype=np.uint8).reshape(h * 3 // 2, w)
            frame = _av.VideoFrame.from_ndarray(arr, format="yuv420p")
            return _av_frame_to_image_bytes(
                frame,
                fmt=fmt_lower,
                quality=quality,
                max_width=max_width,
                color_space=color_space,
                fast_resize=fast_resize,
            )
        except Exception:
            pass

    from PIL import Image

    rgb = yuv420p_to_rgb_array(raw_bytes, size, color_space=color_space)
    image = Image.fromarray(rgb, mode="RGB")
    if max_width is not None and image.width > max_width:
        target_h = max(2, round(image.height * (max_width / image.width)))
        resampling = Image.Resampling.BILINEAR if fast_resize else Image.Resampling.LANCZOS
        image = image.resize((max_width, target_h), resampling)
    buf = io.BytesIO()
    save_kwargs = {"format": fmt_lower.upper()}
    if fmt_lower in {"jpeg", "webp"}:
        save_kwargs["quality"] = quality
    image.save(buf, **save_kwargs)
    return buf.getvalue()


def extract_frame_image(
    path: Path,
    source: Media,
    index: int,
    *,
    fmt: str = "jpeg",
    quality: int = 88,
    cfg: config.AppConfig | None = None,
) -> bytes:
    raw = extract_frame_raw(path, source, index, cfg=cfg)
    return yuv420p_to_image_bytes(
        raw,
        source.size,
        fmt=fmt,
        quality=quality,
        color_space=source.colors.get("color_space"),
    )


def pick_thumbnail_frame_index(source: Media) -> int:
    """选择缩略图帧号：优先取约 1s 或 8% 位置，避免黑屏片头。"""
    if source.frames <= 1:
        return 0
    fps_int = max(1, round(float(source.fps)))
    if source.frames >= fps_int * 2:
        candidate = max(fps_int, int(source.frames * 0.08))
    else:
        candidate = max(0, int(source.frames * 0.1))
    return min(source.frames - 1, candidate)


def _extract_cover_thumbnail_bytes(
    path: Path,
    cover_stream: dict,
    *,
    width: int = 240,
    cfg: config.AppConfig | None = None,
) -> bytes:
    """提取内嵌封面流并缩放编码为缩略图 JPEG 字节。"""
    from PIL import Image, ImageOps

    cover_idx = int(cover_stream["index"])
    raw_img_bytes = b""
    # 优先无损拷贝单包封面字节，避免多余编解码
    try:
        raw_img_bytes = command(
            [
                *ffmpeg_base(cfg),
                "-i",
                path,
                "-map",
                f"0:{cover_idx}",
                "-frames:v",
                "1",
                "-c:v",
                "copy",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            timeout=15,
        )
    except Exception:
        raw_img_bytes = b""

    if not raw_img_bytes:
        raw_img_bytes = command(
            [
                *ffmpeg_base(cfg),
                "-i",
                path,
                "-map",
                f"0:{cover_idx}",
                "-frames:v",
                "1",
                "-c:v",
                "mjpeg",
                "-q:v",
                "4",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            timeout=15,
        )

    if not raw_img_bytes:
        raise MediaError("封面流数据为空")

    with Image.open(io.BytesIO(raw_img_bytes)) as raw_img:
        img = ImageOps.exif_transpose(raw_img)
        if img.mode in {"RGBA", "LA", "PA"} or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (13, 19, 27))
            bg.paste(rgba, mask=rgba.split()[3])
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")
        if width > 0 and img.width > width:
            target_h = max(1, round(img.height * (width / img.width)))
            img = img.resize((width, target_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def _extract_thumbnail_raw_fast(
    path: Path,
    source: Media,
    *,
    cfg: config.AppConfig | None = None,
) -> bytes:
    """无 PTS/关键帧索引时使用快速 -ss 抽取单帧 yuv420p 字节（失败自动回退首帧）。"""
    size_bytes = frame_bytes(source.size)
    seek_candidates: list[list[str]] = []
    if source.duration_s > 0.2:
        seek_s = min(1.0, source.duration_s * 0.08)
        seek_candidates.append(["-ss", f"{seek_s:.3f}"])
    seek_candidates.append([])

    last_exc: Exception | None = None
    for seek in seek_candidates:
        try:
            with media_pipe(
                [
                    *ffmpeg_base(cfg),
                    *seek,
                    "-noautorotate",
                    "-i",
                    path,
                    "-map",
                    f"0:{source.stream_index}",
                    "-frames:v",
                    "1",
                    "-fps_mode",
                    "passthrough",
                    "-threads",
                    "1",
                    "-c:v",
                    "rawvideo",
                    "-pix_fmt",
                    "+yuv420p",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ]
            ) as pipe:
                return read_frame(pipe, size_bytes)
        except Exception as exc:
            last_exc = exc
    raise MediaError(f"快速抽取缩略图失败：{last_exc}") from last_exc


def generate_thumbnail(
    path: Path,
    source: Media,
    target_path: Path,
    *,
    width: int = 240,
    cfg: config.AppConfig | None = None,
) -> Path:
    """抽取 1 张宽约 240px 的静态缩略图并落盘缓存（视频存在封面流时优先使用封面流）。"""
    if source.is_image or path.suffix.lower() in config.SUPPORTED_IMAGE_EXTENSIONS:
        jpg_bytes = extract_image_preview_bytes(path, fmt="jpeg", quality=85, max_width=width)
        atomic_bytes(target_path, jpg_bytes)
        return target_path
    if source.cover_streams:
        ordered_covers = sorted(
            source.cover_streams,
            key=lambda s: 0 if (s.get("disposition") or {}).get("attached_pic") else 1,
        )
        for cov in ordered_covers:
            try:
                jpg_bytes = _extract_cover_thumbnail_bytes(path, cov, width=width, cfg=cfg)
                atomic_bytes(target_path, jpg_bytes)
                return target_path
            except Exception as exc:
                LOG.warning("封面流缩略图提取失败，静默回退正片抽帧（%s stream=%s）：%s", path.name, cov.get("index"), exc)
    if source.probed and source.pts:
        index = pick_thumbnail_frame_index(source)
        raw = extract_frame_raw(path, source, index, cfg=cfg)
    else:
        raw = _extract_thumbnail_raw_fast(path, source, cfg=cfg)
    jpg_bytes = yuv420p_to_image_bytes(
        raw,
        source.size,
        fmt="jpeg",
        quality=82,
        max_width=width,
        color_space=source.colors.get("color_space"),
    )
    atomic_bytes(target_path, jpg_bytes)
    return target_path


def encoder_arguments(media: Media, scale: int, encoding: Encoding) -> list:
    options = encoding.parameters(media.fps)
    sar = media.stream.get("sample_aspect_ratio")
    sar = sar.replace(":", "/") if sar not in EMPTY | {"0:1"} else "1/1"
    color = [item for key, value in media.colors.items() for item in (COLORS[key], value)]
    frame_tags = ["range=limited"] if media.colors.get("color_range") == "tv" else []
    frame_tags += [
        f"{COLORS[key][1:]}={value}"
        for key, value in media.colors.items()
        if key in {"color_space", "color_transfer", "color_primaries"}
    ]
    filters = f"setsar={sar}:max=65535"
    if frame_tags:
        filters += ",setparams=" + ":".join(frame_tags)
    vui = ["-bsf:v", "h264_metadata=video_full_range_flag=0"] if "color_range" in media.colors else []
    return [
        *raw_args(output_size(media.size, scale), media.fps),
        "-vf",
        filters,
        "-fps_mode",
        "passthrough",
        *encoding.ffmpeg_args(media.fps),
        *color,
        *vui,
        "-video_track_timescale",
        options["track_timescale"],
    ]


def encoder_pipe(
    path: Path,
    media: Media,
    scale: int,
    encoding: Encoding,
    count: int,
    *,
    cfg: config.AppConfig | None = None,
    on_progress: Callable[[int, str], None] | None = None,
):
    progress_args = ["-progress", "pipe:1", "-stats_period", "0.5"] if on_progress is not None else []
    progress_cb = (encoding.codec, count, on_progress) if on_progress is not None else None
    return media_pipe(
        [
            *ffmpeg_base(cfg),
            *progress_args,
            *encoder_arguments(media, scale, encoding),
            path,
        ],
        write=True,
        progress_cb=progress_cb,
    )


def fmp4_encoder_args(
    media: Media,
    scale: int,
    encoding: Encoding,
    *,
    cfg: config.AppConfig | None = None,
    progress_path: Path | None = None,
) -> list[str]:
    """构建第二阶段闭 GOP + fMP4 分片编码器的 FFmpeg 参数（输出至 pipe:1）。"""
    progress_args = (
        ["-stats_period", "0.5", "-progress", str(progress_path)] if progress_path is not None else []
    )
    return list(
        map(
            str,
            [
                *ffmpeg_base(cfg),
                "-filter_threads",
                "1",
                *progress_args,
                *encoder_arguments(media, scale, encoding),
                "-use_editlist",
                "0",
                "-movflags",
                "+empty_moov+default_base_moof+frag_keyframe+skip_trailer",
                "-f",
                "mp4",
                "pipe:1",
            ],
        )
    )


def packets(path: Path, selector: str | None = None, *, first: bool = False, cfg: config.AppConfig | None = None):
    selection = [] if selector is None else ["-select_streams", selector]
    data = ["-show_data_hash", "sha256"]
    if first:
        data += ["-read_intervals", "%+#1", "-show_data"]
    return probe(path, *selection, *data, "-show_packets", cfg=cfg).get("packets", [])


def has_idr(path: Path, *, stream_index: int | None = None, cfg: config.AppConfig | None = None) -> bool:
    selector = str(stream_index) if stream_index is not None else "v:0"
    first = packets(path, selector, first=True, cfg=cfg)
    if not first or "K" not in first[0]["flags"]:
        return False
    data = bytes.fromhex(
        "".join(
            re.split(r"\s{2,}", line.split(": ", 1)[1])[0]
            for line in first[0]["data"].splitlines()
            if ": " in line
        )
    )
    offset = 0
    while offset + 4 < len(data):
        length = int.from_bytes(data[offset : offset + 4], "big")
        offset += 4
        if length == 0 or offset + length > len(data):
            return False
        if data[offset] & 31 == 5:
            return True
        offset += length
    return False


def validate_video(
    path: Path,
    media: Media,
    scale: int,
    count: int,
    *,
    segment: bool = False,
    cfg: config.AppConfig | None = None,
):
    with phase(f"视频完整解码与时间戳校验 {path.name}"):
        info = describe(path, cfg=cfg)
        stream = video_stream(info)
        if (stream["width"], stream["height"]) != output_size(media.size, scale):
            raise MediaError("成片尺寸与计划不符")
        if (stream["codec_name"], stream["pix_fmt"], stream["has_b_frames"]) != ("h264", "yuv420p", 0):
            raise MediaError("成片编解码参数与计划不符")
        if Fraction(stream["avg_frame_rate"]) != media.fps:
            raise MediaError(f"输出帧率变化：{stream['avg_frame_rate']}，预期 {media.fps}")
        if (stream.get("sample_aspect_ratio") or "1:1") != (media.stream.get("sample_aspect_ratio") or "1:1"):
            raise MediaError("成片 SAR 与源流不符")
        for key, value in media.colors.items():
            if stream.get(key) != value:
                raise MediaError(f"成片 {key}={stream.get(key)}，预期 {value}")
        scan = probe(
            path,
            "-select_streams",
            str(stream["index"]),
            "-show_frames",
            "-show_packets",
            "-show_data_hash",
            "sha256",
            "-show_entries",
            f"frame={FRAME_FIELDS}:packet=pts,dts,data_hash",
            cfg=cfg,
        )
        rows, video_packets = [], []
        for item in scan.get("packets_and_frames", []):
            if item["type"] == "frame":
                rows.append(item)
            elif item["type"] == "packet":
                video_packets.append(item)
        if len(rows) != count:
            raise MediaError(f"实际帧数 {len(rows)}，预期 {count}")
        timing(stream, rows, media.fps)
        if not segment:
            src_tick = Fraction(media.stream["time_base"])
            dst_tick = Fraction(stream["time_base"])
            tolerance = max(src_tick, dst_tick) / 2
            for index, (pts, row) in enumerate(zip(media.pts, rows, strict=True)):
                if abs(pts * src_tick - row["pts"] * dst_tick) > tolerance:
                    raise MediaError(f"输出帧 {index} 的 PTS 与源不符")
        if segment and (
            not stream.get("extradata_hash")
            or not has_idr(path, stream_index=int(stream["index"]), cfg=cfg)
            or len(info["streams"]) != 1
            or Fraction(stream["time_base"]) != Fraction(1, track_timescale(media.fps))
        ):
            raise MediaError("分段缺少起始 IDR，或流及时间基不兼容")
        if len(video_packets) != count or any(
            item.get("pts") != row["pts"] or item.get("dts") != row["pts"] or "data_hash" not in item
            for item, row in zip(video_packets, rows)
        ):
            raise MediaError("H.264 包顺序、PTS/DTS 或帧数不匹配")
        digest = hashlib.sha256()
        for item in video_packets:
            digest.update(bytes.fromhex(item["data_hash"].split(":")[1]))
        return info, {
            "actual_frames": len(rows),
            "stream": {key: stream.get(key) for key in (*SIGNATURE, "time_base", "avg_frame_rate")},
            "packet_sha256": digest.hexdigest(),
        }, video_packets


def _build_mux_args(
    source: Path,
    video_input: list,
    target: Path,
    media: Media,
    *,
    include_covers: bool = True,
    video_fps: Fraction | None = None,
    cfg: config.AppConfig | None = None,
) -> list[Any]:
    args: list[Any] = [*ffmpeg_base(cfg), "-y", "-copyts", *video_input, "-i", source, "-map", "0:v:0"]
    video = media.stream
    others = other_streams(media.info)
    covers = cover_streams(media.info) if include_covers else []
    mapped_sources = [*others, *covers]
    args += [arg for stream in mapped_sources for arg in ("-map", f"1:{stream['index']}")]
    args += ["-map_metadata", "1", "-map_chapters", "1", "-c", "copy", "-avoid_negative_ts", "disabled"]
    for index, stream in enumerate([video, *mapped_sources]):
        disp = dict(stream.get("disposition") or {})
        enabled_keys = [key for key, value in disp.items() if value]
        if _is_cover_video_stream(stream) and "attached_pic" not in enabled_keys and "timed_thumbnails" not in enabled_keys:
            enabled_keys.append("attached_pic")
        enabled = "+".join(enabled_keys)
        args += [f"-map_metadata:s:{index}", f"1:s:{stream['index']}", f"-disposition:{index}", enabled or "0"]
    if target.suffix.lower() in {".mp4", ".mov", ".m4v"}:
        fps_for_ts = video_fps if video_fps is not None else media.fps
        args += ["-video_track_timescale", track_timescale(fps_for_ts), "-use_editlist", "1"]
    return [*args, target]


def mux_video(
    source: Path,
    video_input: list,
    target: Path,
    media: Media,
    *,
    video_fps: Fraction | None = None,
    cfg: config.AppConfig | None = None,
) -> None:
    covers = cover_streams(media.info)
    args = _build_mux_args(
        source,
        video_input,
        target,
        media,
        include_covers=bool(covers),
        video_fps=video_fps,
        cfg=cfg,
    )
    with phase("最终媒体流封装"):
        try:
            command(args)
        except Exception as exc:
            if is_enospc(exc):
                safe_unlink(target)
                raise DiskSpaceError(
                    f"最终封装时磁盘空间不足：{target.parent}（{exc}）",
                    target_path=str(target.parent),
                    progress_saved=True,
                ) from exc
            if not covers:
                raise
            LOG.warning("封装保留内嵌封面流失败，自动降级为不含封面的无损封装（%s）：%s", target.name, exc)
            safe_unlink(target)
            fallback_args = _build_mux_args(
                source,
                video_input,
                target,
                media,
                include_covers=False,
                video_fps=video_fps,
                cfg=cfg,
            )
            try:
                command(fallback_args)
            except Exception as fb_exc:
                if is_enospc(fb_exc):
                    safe_unlink(target)
                    raise DiskSpaceError(
                        f"最终封装时磁盘空间不足：{target.parent}（{fb_exc}）",
                        target_path=str(target.parent),
                        progress_saved=True,
                    ) from fb_exc
                raise


def describe_for_mux(path: Path, *, cfg: config.AppConfig | None = None) -> Media:
    """读取原始输入文件元数据用于封装/校验（允许 VFR 主流，忽略封面流计数冲突）。"""
    info = describe(path, cfg=cfg)
    stream, covers = classify_video_streams(info)
    avg = _parse_positive_fraction(stream.get("avg_frame_rate")) or _parse_positive_fraction(
        stream.get("r_frame_rate")
    ) or Fraction(24, 1)
    return Media(
        stream=stream,
        info=info,
        fps=avg,
        frames=_estimate_frame_count(info, stream, avg),
        probed=False,
        stream_index=int(stream.get("index", 0)),
        cover_streams=tuple(covers),
    )


def other_streams(info: dict) -> list[dict]:
    return [stream for stream in info["streams"] if stream["codec_type"] != "video"]


def tags(stream: dict) -> dict:
    generated = {
        "encoder",
        "duration",
        "major_brand",
        "minor_version",
        "compatible_brands",
        "handler_name",
        "vendor_id",
    }
    return {
        key.lower(): value
        for key, value in stream.get("tags", {}).items()
        if key.lower() not in generated and (key.lower(), value) != ("language", "und")
    }


def verify_mux(
    source: Path,
    output: Path,
    media: Media,
    info: dict,
    *,
    cfg: config.AppConfig | None = None,
) -> None:
    def verify_tags(left, right, context):
        if any(tags(right).get(k) != v for k, v in tags(left).items()):
            raise MediaError(f"{context} 标签无法在目标容器保持")

    verify_tags(media.info["format"], info["format"], "容器")
    source_chapters = media.info.get("chapters", [])
    output_chapters = info.get("chapters", [])
    if len(source_chapters) != len(output_chapters):
        raise MediaError("章节数量变化")
    for left, right in zip(source_chapters, output_chapters, strict=True):
        lt, rt = Fraction(left["time_base"]), Fraction(right["time_base"])
        if any(abs(left[k] * lt - right[k] * rt) > rt / 2 for k in ("start", "end")):
            raise MediaError("章节时间戳变化")
        verify_tags(left, right, "章节")

    before, after = other_streams(media.info), other_streams(info)
    if len(before) != len(after):
        raise MediaError("音轨、字幕或附件数量发生变化")
    kinds = {stream["codec_type"] for stream in before}
    src_packets = [
        packet for kind in sorted(kinds & {"audio", "subtitle"}) for packet in packets(source, kind[0], cfg=cfg)
    ]
    dst_packets = [
        packet for kind in sorted(kinds & {"audio", "subtitle"}) for packet in packets(output, kind[0], cfg=cfg)
    ]
    iso_family = {".mp4", ".mov", ".m4v"}
    cross_family = (source.suffix.lower() in iso_family) != (output.suffix.lower() in iso_family)

    def _norm_disposition(disp: dict) -> dict:
        if not cross_family:
            return disp
        return {k: v for k, v in disp.items() if k != "default"}

    def _norm_side_data(items: list | None) -> list | None:
        if not cross_family or not items:
            return items
        filtered = [entry for entry in items if entry.get("side_data_type") != "Skip Samples"]
        return filtered or None

    for left, right in zip([media.stream, *before], [video_stream(info), *after], strict=True):
        if left["codec_type"] != right["codec_type"] or _norm_disposition(left["disposition"]) != _norm_disposition(right["disposition"]):
            raise MediaError(f"媒体流 {left['index']} 类型或 disposition 发生变化")
        verify_tags(left, right, f"媒体流 {left['index']}")
        if left["codec_type"] == "video":
            continue
        for key in ("codec_name", "extradata_hash", "channels", "sample_rate", "channel_layout"):
            if left.get(key) != right.get(key):
                raise MediaError(f"媒体流 {left['index']} 的 {key} 发生变化")
        if left["codec_type"] == "attachment":
            continue
        lt, rt = Fraction(left["time_base"]), Fraction(right["time_base"])
        src = [p for p in src_packets if p["stream_index"] == left["index"]]
        dst = [p for p in dst_packets if p["stream_index"] == right["index"]]
        if len(src) != len(dst):
            raise MediaError(f"媒体流 {left['index']} 的包数发生变化")
        coarse_tb = max(lt, rt)
        sample_rate = int(left.get("sample_rate") or 0)
        last_audio_tol = (
            max(coarse_tb, Fraction(1024, sample_rate))
            if (cross_family and left["codec_type"] == "audio" and sample_rate > 0)
            else coarse_tb
        )
        for idx, (a, b) in enumerate(zip(src, dst, strict=True)):
            if a.get("data_hash") != b.get("data_hash") or _norm_side_data(a.get("side_data_list")) != _norm_side_data(b.get("side_data_list")):
                raise MediaError(f"媒体流 {left['index']} 的包数据或延迟/修剪信息发生变化")
            is_last = idx == len(src) - 1
            for key in ("pts", "dts", "duration"):
                x, y = a.get(key), b.get(key)
                if not cross_family:
                    tolerance = rt / 2 if key != "duration" else rt
                elif key != "duration":
                    tolerance = coarse_tb / 2
                else:
                    tolerance = last_audio_tol if is_last else coarse_tb
                if (x is None) != (y is None) or (x is not None and abs(x * lt - y * rt) > tolerance):
                    raise MediaError(f"媒体流 {left['index']} 的 {key} 无法保持")
