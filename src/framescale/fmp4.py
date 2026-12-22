"""纯本地单轨 fMP4 解析、校验与 DTS/sequence 重基工具（重构自 legacy_colab/fmp4.py）。"""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass

from framescale.common import MediaError


@dataclass(frozen=True)
class Box:
    kind: bytes
    start: int
    payload: int
    end: int


def boxes(data: bytes | bytearray | memoryview, start: int = 0, end: int | None = None):
    end = len(data) if end is None else end
    while start < end:
        if end - start < 8:
            raise MediaError("MP4 box 头被截断")
        length, kind = struct.unpack_from(">I4s", data, start)
        header = 8
        if length == 1 and end - start >= 16:
            length = struct.unpack_from(">Q", data, start + 8)[0]
            header = 16
        if length < header or start + length > end:
            raise MediaError(f"MP4 box 被截断：{kind!r}")
        yield Box(kind, start, start + header, start + length)
        start += length


def child(data: bytes | bytearray | memoryview, parent: Box | None, kind: bytes, skip: int = 0) -> Box:
    start, end = (0, len(data)) if parent is None else (parent.payload + skip, parent.end)
    matches = [box for box in boxes(data, start, end) if box.kind == kind]
    if len(matches) != 1:
        raise MediaError(f"预期存在唯一 MP4 {kind.decode('ascii', 'replace')} box")
    return matches[0]


def read_header(stream):
    header = stream.read(8)
    if not header:
        return None
    if len(header) != 8:
        raise MediaError("MP4 box 头被截断")
    size, kind = struct.unpack(">I4s", header)
    if size == 1:
        extra = stream.read(8)
        if len(extra) != 8:
            raise MediaError("MP4 扩展 box 头被截断")
        header += extra
        size = int.from_bytes(extra, "big")
    if size < len(header):
        raise MediaError(f"MP4 {kind!r} box 缺少显式长度")
    return kind, header, size


def read_box(stream, limit: int = 16 * 1024**2):
    box = read_header(stream)
    if box is None:
        return None
    kind, header, size = box
    if size > limit:
        raise MediaError(f"MP4 {kind!r} 元数据 box 过大")
    data = stream.read(size - len(header))
    if len(data) != size - len(header):
        raise MediaError(f"MP4 {kind!r} 负载被截断")
    return kind, header + data


def u32(data: bytes | bytearray | memoryview, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


@dataclass(frozen=True)
class Init:
    track: int
    timescale: int
    sample_description: bytes
    extradata: bytes
    defaults: tuple[int, int, int, int]

    @property
    def extradata_hash(self) -> str:
        return hashlib.sha256(self.extradata).hexdigest()

    @classmethod
    def parse(cls, data: bytes) -> Init:
        child(data, None, b"ftyp")
        moov = child(data, None, b"moov")
        trak = child(data, moov, b"trak")
        if any(box.kind == b"edts" for box in boxes(data, trak.payload, trak.end)):
            raise MediaError("fMP4 初始化信息中存在非预期的 edit list")
        tkhd = child(data, trak, b"tkhd")
        track = u32(data, tkhd.payload + (20 if data[tkhd.payload] else 12))
        mdia = child(data, trak, b"mdia")
        mdhd = child(data, mdia, b"mdhd")
        timescale = u32(data, mdhd.payload + (20 if data[mdhd.payload] else 12))
        stbl = child(data, child(data, mdia, b"minf"), b"stbl")
        stsd = child(data, stbl, b"stsd")
        avc1 = child(data, stsd, b"avc1", 8)
        avcc = child(data, avc1, b"avcC", 78)
        trex = child(data, child(data, moov, b"mvex"), b"trex")
        default_track, *defaults = struct.unpack_from(">5I", data, trex.payload + 4)
        if default_track != track or defaults[0] != 1:
            raise MediaError("fMP4 默认采样描述不匹配")
        return cls(
            track,
            timescale,
            data[stsd.payload : stsd.end],
            data[avcc.payload : avcc.end],
            tuple(defaults),
        )

    def compatible(self, other: Init) -> None:
        for key in ("track", "timescale", "extradata", "sample_description", "defaults"):
            if getattr(self, key) != getattr(other, key):
                raise MediaError(f"无法续跑：fMP4 初始化参数 {key} 不兼容")


def has_idr(sample: bytes, width: int) -> bool:
    pos = 0
    while pos + width < len(sample):
        size = int.from_bytes(sample[pos : pos + width], "big")
        pos += width
        if not size or pos + size > len(sample):
            return False
        if sample[pos] & 31 == 5:
            return True
        pos += size
    return False


def rewrite(
    moof: bytes,
    mdat_header: bytes,
    mdat_size: int,
    read_sample,
    init: Init,
    sequence: int,
    offset: int,
    expected_dts: int,
    step: int,
) -> tuple[bytes, int]:
    """校验并重基单个完整 fMP4 fragment，返回重写后的 moof 字节与样本帧数。"""
    data = bytearray(moof)
    root = child(data, None, b"moof")
    mfhd = child(data, root, b"mfhd")
    traf = child(data, root, b"traf")
    tfhd = child(data, traf, b"tfhd")
    pos = tfhd.payload
    flags, track = struct.unpack_from(">2I", data, pos)
    if track != init.track or flags & ~0x02003A or not flags & 0x020000:
        raise MediaError("fMP4 track 或 fragment offset 标志异常")
    pos += 8
    desc, duration, size, sample_flags = init.defaults
    values = [desc, duration, size, sample_flags]
    for index, bit in enumerate((2, 8, 16, 32)):
        if flags & bit:
            values[index] = u32(data, pos)
            pos += 4
    desc, duration, size, sample_flags = values
    if desc != 1 or pos != tfhd.end:
        raise MediaError("fMP4 采样描述索引异常")
    tfdt = child(data, traf, b"tfdt")
    if data[tfdt.payload] != 1 or tfdt.end - tfdt.payload != 12:
        raise MediaError("编码器必须输出 64 位 tfdt")
    dts = struct.unpack_from(">Q", data, tfdt.payload + 4)[0] + offset
    if dts != expected_dts:
        raise MediaError(f"fMP4 DTS 不连续：{dts} != {expected_dts}")
    trun = child(data, traf, b"trun")
    flags, count, data_offset = struct.unpack_from(">IIi", data, trun.payload)
    payload = len(mdat_header)
    if (
        not count
        or not flags & 1
        or flags & ~0x01000F05
        or data_offset != len(moof) + payload
    ):
        raise MediaError("fMP4 sample run 布局异常")
    pos = trun.payload + 12
    first_flags = sample_flags
    if flags & 4:
        first_flags = u32(data, pos)
        pos += 4
    consumed = payload
    for index in range(count):
        fields = [duration, size, first_flags if index == 0 else sample_flags, 0]
        for field, bit in enumerate((0x100, 0x200, 0x400, 0x800)):
            if flags & bit:
                if pos + 4 > trun.end:
                    raise MediaError("fMP4 sample run 被截断")
                fields[field] = u32(data, pos)
                pos += 4
        sample_duration, sample_size, sync, composition = fields
        if sample_duration != step or composition or not 0 < sample_size <= mdat_size - consumed:
            raise MediaError("fMP4 帧时长、PTS/DTS（需无 B 帧）或负载大小异常")
        if index == 0:
            length_bytes = (init.extradata[4] & 3) + 1
            sample = read_sample(sample_size)
            if len(sample) != sample_size or sync & 0x10000 or not has_idr(sample, length_bytes):
                raise MediaError("fMP4 碎片起始帧不是 H.264 IDR")
        consumed += sample_size
    if consumed != mdat_size or pos != trun.end:
        raise MediaError("fMP4 样本总长度与 mdat 不匹配")
    struct.pack_into(">I", data, mfhd.payload + 4, sequence)
    struct.pack_into(">Q", data, tfdt.payload + 4, dts)
    return bytes(data), count


def verify_fragment(
    frag_bytes: bytes,
    init: Init,
    *,
    expected_seq: int,
    expected_dts: int,
    step: int,
) -> int:
    """校验磁盘上已落盘的单个 fMP4 碎片（moof+mdat），返回其包含的帧数。"""
    top = list(boxes(frag_bytes))
    if len(top) != 2 or (top[0].kind, top[1].kind) != (b"moof", b"mdat"):
        raise MediaError("fMP4 碎片结构无效：必须为成对的 moof + mdat")
    moof_box, mdat_box = top
    moof_bytes = frag_bytes[moof_box.start : moof_box.end]
    root = child(moof_bytes, None, b"moof")
    mfhd = child(moof_bytes, root, b"mfhd")
    actual_seq = u32(moof_bytes, mfhd.payload + 4)
    if actual_seq != expected_seq:
        raise MediaError(f"fMP4 碎片序号不连续：{actual_seq} != {expected_seq}")
    mdat_header = frag_bytes[mdat_box.start : mdat_box.payload]
    mdat_size = mdat_box.end - mdat_box.start
    _, count = rewrite(
        moof_bytes,
        mdat_header,
        mdat_size,
        lambda size: frag_bytes[mdat_box.payload : mdat_box.payload + size],
        init,
        expected_seq,
        offset=0,
        expected_dts=expected_dts,
        step=step,
    )
    return count
