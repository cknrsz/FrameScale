"""自适应定点 YUV 网格 + Y 块内一阶线性空间矩帧判重模块。

仅保留两套策略：
1. reuse（默认，算法版本 block-moment-min-v2）：
   - 自适应 Y/U/V 网格（短边上限 36、长边上限 96，Y 单格 >= 8 px，U/V 单格 >= 4 px）；
   - 定点 ×64 存储 Y/U/V 网格均值（uint16）及 Y 块内一阶线性空间矩 M_x/M_y（int16）；
   - 仅保留局部块+一阶空间矩指标 block_mae（彻底移除代表帧与全局 MAE）；
   - 宽松度 S ∈ [0, 100]（默认 S = 30）与上下帧系数 k ∈ [0.10, 1.00]（默认 k = 0.50）：
     * 主阈值 T = S * 0.03（S=0 → 0.0，S=30 → 0.9，S=100 → 3.0）
     * 缓动阈值 k * T（默认 S=30, k=0.5 → 0.45）
     * 差异分数 score = block_mae / 0.03（最小 0，上不封顶）
   - 逐帧判定（总帧数 N）：
     * 第 0 帧恒为超分（infer）；
     * 对于 1 <= i < N - 1：prev = vs_prev[i], next = vs_prev[i + 1]，
       满足 prev >= T 或 min(prev, next) >= k * T 即判为超分，否则复用；
     * 末帧 i = N - 1 改按缓动阈值判断 prev >= k * T；
     * 当 S == 0 时，仅字节完全一致的帧判为复用，其余均为超分。
2. off（算法版本 no-reuse-v1）：关闭复用，全帧执行超分。

向后兼容：遇到旧配置/队列/请求中的 "dual_rep" 或 "adjacent" 自动映射为 "reuse"。
优先加载原生 C99 共享库（reuse_accel.dll / libreuse_accel.so，ABI v2，运行时 AVX2 分发），
并保留逐位一致的纯 NumPy 安全回退实现。
"""
from __future__ import annotations

import ctypes
import functools
import hashlib
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from framescale.common import CancelledError

ALGORITHM_VERSIONS = {
    "off": "no-reuse-v1",
    "reuse": "block-moment-min-v2",
}

LEGACY_STRATEGY_MAP = {
    "dual_rep": "reuse",
    "adjacent": "reuse",
}

FEATURE_SCALE_Q = 64
MOMENT_LAMBDA = 2.0

SCORE_TO_BLOCK_MAE = 0.03
DEFAULT_STRICTNESS = 30
MIN_SLOW_THRESHOLD_RATIO = 0.1
MAX_SLOW_THRESHOLD_RATIO = 1.0
DEFAULT_SLOW_THRESHOLD_RATIO = 0.5
SLOW_THRESHOLD_RATIO = DEFAULT_SLOW_THRESHOLD_RATIO


def validate_slow_ratio(slow_ratio: float) -> float:
    """校验上下帧缓动系数 k ∈ [0.1, 1.0] 并返回规范化浮点数。"""
    if isinstance(slow_ratio, bool) or not isinstance(slow_ratio, (int, float)):
        raise ValueError(f"slow_ratio 必须为 {MIN_SLOW_THRESHOLD_RATIO}..{MAX_SLOW_THRESHOLD_RATIO} 的数值，收到：{slow_ratio!r}")
    val = float(slow_ratio)
    if not math.isfinite(val) or not (MIN_SLOW_THRESHOLD_RATIO <= val <= MAX_SLOW_THRESHOLD_RATIO):
        raise ValueError(f"slow_ratio 必须为 {MIN_SLOW_THRESHOLD_RATIO}..{MAX_SLOW_THRESHOLD_RATIO} 的数值，收到：{slow_ratio!r}")
    return round(val, 6)

_EXPECTED_NATIVE_ABI = 2


def _load_native_accel() -> tuple[Any | None, bool, str]:
    lib_name = "reuse_accel.dll" if os.name == "nt" else "libreuse_accel.so"
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass).resolve() / lib_name)
        candidates.append(Path(sys.executable).resolve().parent / lib_name)
    candidates.append(Path(__file__).resolve().parents[2] / lib_name)
    candidates.append(Path(__file__).resolve().parent / lib_name)
    candidates.append(Path.cwd() / lib_name)

    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            lib = ctypes.CDLL(str(resolved))
            lib.reuse_accel_abi_version.restype = ctypes.c_int
            lib.reuse_accel_abi_version.argtypes = []
            if int(lib.reuse_accel_abi_version()) != _EXPECTED_NATIVE_ABI:
                continue
            lib.reuse_accel_has_avx2.restype = ctypes.c_int
            lib.reuse_accel_has_avx2.argtypes = []
            lib.reuse_extract_features_yuv420p.restype = None
            lib.reuse_extract_features_yuv420p.argtypes = [
                ctypes.c_void_p,  # frame
                ctypes.c_int,     # w
                ctypes.c_int,     # h
                ctypes.c_int,     # gw
                ctypes.c_int,     # gh
                ctypes.c_int,     # cgw
                ctypes.c_int,     # cgh
                ctypes.c_void_p,  # y_x0
                ctypes.c_void_p,  # y_x1
                ctypes.c_void_p,  # y_y0
                ctypes.c_void_p,  # y_y1
                ctypes.c_void_p,  # uv_x0
                ctypes.c_void_p,  # uv_x1
                ctypes.c_void_p,  # uv_y0
                ctypes.c_void_p,  # uv_y1
                ctypes.c_void_p,  # out_my
                ctypes.c_void_p,  # out_mu
                ctypes.c_void_p,  # out_mv
                ctypes.c_void_p,  # out_mx
                ctypes.c_void_p,  # out_my_mom
            ]
            lib.reuse_pair_block_mae.restype = ctypes.c_double
            lib.reuse_pair_block_mae.argtypes = [
                ctypes.c_void_p,  # my_a
                ctypes.c_void_p,  # mu_a
                ctypes.c_void_p,  # mv_a
                ctypes.c_void_p,  # mx_a
                ctypes.c_void_p,  # mym_a
                ctypes.c_void_p,  # my_b
                ctypes.c_void_p,  # mu_b
                ctypes.c_void_p,  # mv_b
                ctypes.c_void_p,  # mx_b
                ctypes.c_void_p,  # mym_b
                ctypes.c_int,     # n_y
                ctypes.c_int,     # n_uv
            ]
            has_avx2 = bool(lib.reuse_accel_has_avx2())
            backend_name = "native-c-avx2" if has_avx2 else "native-c-scalar"
            return lib, has_avx2, backend_name
        except OSError:
            continue
    return None, False, "numpy-fallback"


_NATIVE_LIB, NATIVE_ACCEL_AVX2, NATIVE_ACCEL_BACKEND = _load_native_accel()
NATIVE_ACCEL_AVAILABLE = _NATIVE_LIB is not None


def normalize_strategy(strategy: Any, *, allow_legacy: bool = True) -> str:
    """规范化判重策略名，默认将遗留 'dual_rep'/'adjacent' 兼容映射为 'reuse'。"""
    if not isinstance(strategy, str):
        raise ValueError(f"未知判重策略：{strategy!r}")
    key = strategy.strip()
    if allow_legacy and key in LEGACY_STRATEGY_MAP:
        return LEGACY_STRATEGY_MAP[key]
    if key in ALGORITHM_VERSIONS:
        return key
    raise ValueError(f"未知判重策略：{strategy!r}")


def block_mae_to_score(block_mae: float) -> float:
    """将 block_mae 换算为差异分数（最小为 0，上不封顶）。"""
    val = float(block_mae)
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    return val / SCORE_TO_BLOCK_MAE


@dataclass(frozen=True)
class PairMetrics:
    """相邻两帧之间的等效局部块指标（含一阶空间矩惩罚）。"""

    block_mae: float
    exact: bool = False


@dataclass(frozen=True)
class ReuseThresholds:
    """实际生效的单一主阈值 + 上下帧 min 缓动阈值。"""

    block_mae: float
    slow_block_mae: float

    def __post_init__(self) -> None:
        values = (self.block_mae, self.slow_block_mae)
        if any(not math.isfinite(v) or v < 0 for v in values):
            raise ValueError(f"判重阈值必须为非负有限数值：{values}")

    def to_dict(self, strategy: str) -> dict[str, float]:
        norm = normalize_strategy(strategy)
        if norm == "reuse":
            return {
                "block_mae": float(self.block_mae),
                "slow_block_mae": float(self.slow_block_mae),
            }
        return {}


def strictness_to_thresholds(
    strategy: str,
    strictness: int,
    slow_ratio: float = DEFAULT_SLOW_THRESHOLD_RATIO,
) -> ReuseThresholds:
    """将宽松度 S（0..100）与上下帧系数 k（0.1..1.0）映射为阈值。

    约定：
    - S = 0         → T = 0.0（仅字节完全一致帧复用）
    - S = 30, k=0.5 → T = 0.9，缓动阈值 = 0.45（默认推荐）
    - S = 100, k=1  → T = 3.0，缓动阈值 = 3.0
    """
    norm_strategy = normalize_strategy(strategy)
    if isinstance(strictness, bool) or not isinstance(strictness, int) or not 0 <= strictness <= 100:
        raise ValueError(f"strictness 必须为 0..100 的整数，收到：{strictness!r}")
    ratio = validate_slow_ratio(slow_ratio)
    if norm_strategy == "off":
        return ReuseThresholds(0.0, 0.0)

    t = round(strictness * SCORE_TO_BLOCK_MAE, 6)
    slow_t = round(t * ratio, 6)
    return ReuseThresholds(block_mae=t, slow_block_mae=slow_t)


@dataclass(frozen=True)
class ReuseConfig:
    """判重策略与参数配置。支持通过 strictness / slow_ratio 映射或显式 block_mae_threshold 覆盖。"""

    strategy: str = "reuse"
    strictness: int | None = DEFAULT_STRICTNESS
    slow_ratio: float = DEFAULT_SLOW_THRESHOLD_RATIO
    block_mae_threshold: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "strategy", normalize_strategy(self.strategy))
        if self.strictness is not None:
            if isinstance(self.strictness, bool) or not isinstance(self.strictness, int) or not 0 <= self.strictness <= 100:
                raise ValueError(f"strictness 必须为 0..100 的整数，收到：{self.strictness!r}")
        object.__setattr__(self, "slow_ratio", validate_slow_ratio(self.slow_ratio))
        self.effective_thresholds()

    @property
    def algorithm_version(self) -> str:
        return ALGORITHM_VERSIONS[self.strategy]

    def effective_thresholds(self) -> ReuseThresholds:
        base_strictness = DEFAULT_STRICTNESS if self.strictness is None else self.strictness
        base = strictness_to_thresholds(self.strategy, base_strictness, self.slow_ratio)
        if self.strategy == "off":
            return base
        if self.block_mae_threshold is not None:
            t = round(float(self.block_mae_threshold), 6)
            slow_t = round(t * self.slow_ratio, 6)
            return ReuseThresholds(block_mae=t, slow_block_mae=slow_t)
        return base

    def spec_dict(self) -> dict[str, Any]:
        """生成用于 task_id / analysis_id / run_key 签名的版本化判重配置字典。"""
        thresholds = self.effective_thresholds()
        return {
            "strategy": self.strategy,
            "algorithm": self.algorithm_version,
            "preprocessing": "adaptive-yuv-grid-moment-q64",
            "thresholds": thresholds.to_dict(self.strategy),
        }


def frame_bytes_yuv420p(size: tuple[int, int]) -> int:
    w, h = size
    return w * h + 2 * ((w + 1) // 2) * ((h + 1) // 2)


def hash_frame_bytes(frame_bytes: bytes | bytearray | memoryview) -> int:
    """计算原始帧字节的 64-bit blake2b 无符号摘要。"""
    digest = hashlib.blake2b(frame_bytes, digest_size=8).digest()
    return int.from_bytes(digest, "little", signed=False)


@dataclass(frozen=True)
class GridSpec:
    """自适应 Y/U/V 网格切分参数及预计算边界数组。"""

    width: int
    height: int
    cw: int
    ch: int
    gw: int
    gh: int
    cgw: int
    cgh: int
    y_x0: np.ndarray  # int32 [gw]
    y_x1: np.ndarray  # int32 [gw]
    y_y0: np.ndarray  # int32 [gh]
    y_y1: np.ndarray  # int32 [gh]
    uv_x0: np.ndarray  # int32 [cgw]
    uv_x1: np.ndarray  # int32 [cgw]
    uv_y0: np.ndarray  # int32 [cgh]
    uv_y1: np.ndarray  # int32 [cgh]
    wx_int: np.ndarray  # int64 [width]
    wy_int: np.ndarray  # int64 [height]
    y_area: np.ndarray  # float64 [gh, gw]
    uv_area: np.ndarray  # float64 [cgh, cgw]
    y_wx_denom: np.ndarray  # float64 [gh, gw]
    y_wy_denom: np.ndarray  # float64 [gh, gw]
    y_bw_gt1: np.ndarray  # bool [1, gw]
    y_bh_gt1: np.ndarray  # bool [gh, 1]

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)

    @property
    def n_y(self) -> int:
        return self.gw * self.gh

    @property
    def n_uv(self) -> int:
        return self.cgw * self.cgh

    def to_meta_dict(self) -> dict[str, int]:
        return {
            "width": self.width,
            "height": self.height,
            "gw": self.gw,
            "gh": self.gh,
            "cgw": self.cgw,
            "cgh": self.cgh,
        }


@functools.lru_cache(maxsize=64)
def compute_grid_spec(width: int, height: int) -> GridSpec:
    """根据 yuv420p 分辨率计算自适应网格切分（短边上限 36、长边上限 96）。"""
    w = int(width)
    h = int(height)
    if w <= 0 or h <= 0:
        raise ValueError(f"视频分辨率必须为正整数：({w}, {h})")
    cw = (w + 1) // 2
    ch = (h + 1) // 2

    short = min(w, h)
    long = max(w, h)
    g_short = min(36, max(1, short // 8))
    g_long = min(96, max(1, long // 8), max(1, round(g_short * long / short)))
    if w >= h:
        gw, gh = g_long, g_short
    else:
        gw, gh = g_short, g_long

    cgw = max(1, min(gw // 2, max(1, cw // 4)))
    cgh = max(1, min(gh // 2, max(1, ch // 4)))

    y_x0 = np.ascontiguousarray([(c * w) // gw for c in range(gw)], dtype=np.int32)
    y_x1 = np.ascontiguousarray([((c + 1) * w) // gw for c in range(gw)], dtype=np.int32)
    y_y0 = np.ascontiguousarray([(r * h) // gh for r in range(gh)], dtype=np.int32)
    y_y1 = np.ascontiguousarray([((r + 1) * h) // gh for r in range(gh)], dtype=np.int32)

    uv_x0 = np.ascontiguousarray([(c * cw) // cgw for c in range(cgw)], dtype=np.int32)
    uv_x1 = np.ascontiguousarray([((c + 1) * cw) // cgw for c in range(cgw)], dtype=np.int32)
    uv_y0 = np.ascontiguousarray([(r * ch) // cgh for r in range(cgh)], dtype=np.int32)
    uv_y1 = np.ascontiguousarray([((r + 1) * ch) // cgh for r in range(cgh)], dtype=np.int32)

    y_bw = (y_x1 - y_x0).astype(np.int64)
    y_bh = (y_y1 - y_y0).astype(np.int64)
    uv_bw = (uv_x1 - uv_x0).astype(np.int64)
    uv_bh = (uv_y1 - uv_y0).astype(np.int64)

    wx_int = np.zeros(w, dtype=np.int64)
    for c in range(gw):
        x0, x1 = int(y_x0[c]), int(y_x1[c])
        bw = x1 - x0
        if bw > 1:
            wx_int[x0:x1] = 2 * np.arange(bw, dtype=np.int64) - (bw - 1)

    wy_int = np.zeros(h, dtype=np.int64)
    for r in range(gh):
        y0, y1 = int(y_y0[r]), int(y_y1[r])
        bh = y1 - y0
        if bh > 1:
            wy_int[y0:y1] = 2 * np.arange(bh, dtype=np.int64) - (bh - 1)

    y_area = (y_bh[:, None] * y_bw[None, :]).astype(np.float64)
    uv_area = (uv_bh[:, None] * uv_bw[None, :]).astype(np.float64)
    y_bw_gt1 = (y_bw > 1)[None, :]
    y_bh_gt1 = (y_bh > 1)[:, None]
    y_wx_denom = np.where(y_bw_gt1, y_area * np.maximum(1, y_bw - 1)[None, :], 1.0)
    y_wy_denom = np.where(y_bh_gt1, y_area * np.maximum(1, y_bh - 1)[:, None], 1.0)

    return GridSpec(
        width=w,
        height=h,
        cw=cw,
        ch=ch,
        gw=gw,
        gh=gh,
        cgw=cgw,
        cgh=cgh,
        y_x0=y_x0,
        y_x1=y_x1,
        y_y0=y_y0,
        y_y1=y_y1,
        uv_x0=uv_x0,
        uv_x1=uv_x1,
        uv_y0=uv_y0,
        uv_y1=uv_y1,
        wx_int=wx_int,
        wy_int=wy_int,
        y_area=y_area,
        uv_area=uv_area,
        y_wx_denom=y_wx_denom,
        y_wy_denom=y_wy_denom,
        y_bw_gt1=y_bw_gt1,
        y_bh_gt1=y_bh_gt1,
    )


def _round_pos_q64_np(sum_i: np.ndarray, area: np.ndarray) -> np.ndarray:
    return np.floor((sum_i.astype(np.float64) * FEATURE_SCALE_Q) / area + 0.5).astype(np.uint16)


def _round_signed_q64_np(sum_w: np.ndarray, denom: np.ndarray) -> np.ndarray:
    val = (sum_w.astype(np.float64) * FEATURE_SCALE_Q) / denom
    rounded = np.where(val >= 0.0, np.floor(val + 0.5), -np.floor(-val + 0.5))
    return rounded.astype(np.int16)


@dataclass(frozen=True)
class FrameFeature:
    """单帧瞬时定点特征与 64-bit 精确字节摘要（仅用于相邻帧比对，不持久化全片特征）。"""

    exact_hash: int
    m_y: np.ndarray  # uint16 [n_y]
    m_u: np.ndarray  # uint16 [n_uv]
    m_v: np.ndarray  # uint16 [n_uv]
    mx: np.ndarray   # int16 [n_y]
    my: np.ndarray   # int16 [n_y]


def _extract_features_numpy(frame_bytes: bytes | bytearray | memoryview, grid: GridSpec) -> FrameFeature:
    w, h = grid.width, grid.height
    cw, ch = grid.cw, grid.ch
    y_end = w * h
    u_end = y_end + cw * ch

    buf = np.frombuffer(frame_bytes, dtype=np.uint8)
    y_plane = buf[:y_end].reshape(h, w).astype(np.int64)
    u_plane = buf[y_end:u_end].reshape(ch, cw).astype(np.int64)
    v_plane = buf[u_end:].reshape(ch, cw).astype(np.int64)

    row_sum_i = np.add.reduceat(y_plane, grid.y_x0, axis=1)
    sum_i = np.add.reduceat(row_sum_i, grid.y_y0, axis=0)

    row_sum_wx = np.add.reduceat(y_plane * grid.wx_int[None, :], grid.y_x0, axis=1)
    sum_wx = np.add.reduceat(row_sum_wx, grid.y_y0, axis=0)

    sum_wy = np.add.reduceat(row_sum_i * grid.wy_int[:, None], grid.y_y0, axis=0)

    m_y = _round_pos_q64_np(sum_i, grid.y_area).reshape(-1)
    mx = np.where(grid.y_bw_gt1, _round_signed_q64_np(sum_wx, grid.y_wx_denom), np.int16(0)).reshape(-1)
    my = np.where(grid.y_bh_gt1, _round_signed_q64_np(sum_wy, grid.y_wy_denom), np.int16(0)).reshape(-1)

    sum_u = np.add.reduceat(np.add.reduceat(u_plane, grid.uv_x0, axis=1), grid.uv_y0, axis=0)
    sum_v = np.add.reduceat(np.add.reduceat(v_plane, grid.uv_x0, axis=1), grid.uv_y0, axis=0)
    m_u = _round_pos_q64_np(sum_u, grid.uv_area).reshape(-1)
    m_v = _round_pos_q64_np(sum_v, grid.uv_area).reshape(-1)

    return FrameFeature(
        exact_hash=hash_frame_bytes(frame_bytes),
        m_y=np.ascontiguousarray(m_y, dtype=np.uint16),
        m_u=np.ascontiguousarray(m_u, dtype=np.uint16),
        m_v=np.ascontiguousarray(m_v, dtype=np.uint16),
        mx=np.ascontiguousarray(mx, dtype=np.int16),
        my=np.ascontiguousarray(my, dtype=np.int16),
    )


def extract_frame_features(
    frame_bytes: bytes | bytearray | memoryview,
    grid_or_size: GridSpec | tuple[int, int],
    *,
    use_native: bool = True,
) -> FrameFeature:
    """从单帧原始 yuv420p 字节提取定点 ×64 网格均值、Y 块内一阶线性矩及 64-bit 摘要。"""
    grid = grid_or_size if isinstance(grid_or_size, GridSpec) else compute_grid_spec(*grid_or_size)
    expected = frame_bytes_yuv420p(grid.size)
    if len(frame_bytes) != expected:
        raise ValueError(f"判重收到大小异常的原始帧：expected={expected}, got={len(frame_bytes)}")

    if use_native and _NATIVE_LIB is not None:
        buf = np.frombuffer(frame_bytes, dtype=np.uint8)
        n_y = grid.n_y
        n_uv = grid.n_uv
        m_y = np.empty(n_y, dtype=np.uint16)
        m_u = np.empty(n_uv, dtype=np.uint16)
        m_v = np.empty(n_uv, dtype=np.uint16)
        mx = np.empty(n_y, dtype=np.int16)
        my = np.empty(n_y, dtype=np.int16)
        _NATIVE_LIB.reuse_extract_features_yuv420p(
            buf.ctypes.data,
            grid.width,
            grid.height,
            grid.gw,
            grid.gh,
            grid.cgw,
            grid.cgh,
            grid.y_x0.ctypes.data,
            grid.y_x1.ctypes.data,
            grid.y_y0.ctypes.data,
            grid.y_y1.ctypes.data,
            grid.uv_x0.ctypes.data,
            grid.uv_x1.ctypes.data,
            grid.uv_y0.ctypes.data,
            grid.uv_y1.ctypes.data,
            m_y.ctypes.data,
            m_u.ctypes.data,
            m_v.ctypes.data,
            mx.ctypes.data,
            my.ctypes.data,
        )
        return FrameFeature(
            exact_hash=hash_frame_bytes(frame_bytes),
            m_y=m_y,
            m_u=m_u,
            m_v=m_v,
            mx=mx,
            my=my,
        )

    return _extract_features_numpy(frame_bytes, grid)


def _pair_block_mae_numpy(
    my_a: np.ndarray,
    mu_a: np.ndarray,
    mv_a: np.ndarray,
    mx_a: np.ndarray,
    mym_a: np.ndarray,
    my_b: np.ndarray,
    mu_b: np.ndarray,
    mv_b: np.ndarray,
    mx_b: np.ndarray,
    mym_b: np.ndarray,
) -> float:
    dy = np.abs(my_a.astype(np.int32) - my_b.astype(np.int32))
    du = np.abs(mu_a.astype(np.int32) - mu_b.astype(np.int32))
    dv = np.abs(mv_a.astype(np.int32) - mv_b.astype(np.int32))
    dmx = np.abs(mx_a.astype(np.int32) - mx_b.astype(np.int32))
    dmy = np.abs(mym_a.astype(np.int32) - mym_b.astype(np.int32))

    raw_block_mae = max(int(dy.max()), int(du.max()), int(dv.max())) / FEATURE_SCALE_Q
    moment_mae = max(int(dmx.max()), int(dmy.max())) / FEATURE_SCALE_Q
    return max(raw_block_mae, MOMENT_LAMBDA * moment_mae)


def pair_metrics_single(
    feat_a: FrameFeature,
    feat_b: FrameFeature,
    *,
    use_native: bool = True,
) -> PairMetrics:
    """基于两帧定点特征与 64-bit 摘要计算局部块+一阶空间矩指标 block_mae。"""
    if feat_a.exact_hash == feat_b.exact_hash:
        return PairMetrics(block_mae=0.0, exact=True)

    if use_native and _NATIVE_LIB is not None:
        val = float(
            _NATIVE_LIB.reuse_pair_block_mae(
                feat_a.m_y.ctypes.data,
                feat_a.m_u.ctypes.data,
                feat_a.m_v.ctypes.data,
                feat_a.mx.ctypes.data,
                feat_a.my.ctypes.data,
                feat_b.m_y.ctypes.data,
                feat_b.m_u.ctypes.data,
                feat_b.m_v.ctypes.data,
                feat_b.mx.ctypes.data,
                feat_b.my.ctypes.data,
                len(feat_a.m_y),
                len(feat_a.m_u),
            )
        )
        return PairMetrics(block_mae=val, exact=False)

    b = _pair_block_mae_numpy(
        feat_a.m_y,
        feat_a.m_u,
        feat_a.m_v,
        feat_a.mx,
        feat_a.my,
        feat_b.m_y,
        feat_b.m_u,
        feat_b.m_v,
        feat_b.mx,
        feat_b.my,
    )
    return PairMetrics(block_mae=b, exact=False)


def judge_frame_is_infer(
    prev_block: float,
    next_block: float | None,
    prev_exact: bool,
    thresholds: ReuseThresholds,
) -> bool:
    """单帧判定函数（供 direct_3stage 前瞻缓冲与单元测试复用，与向量化判重完全一致）。"""
    if prev_exact:
        return False
    t = float(thresholds.block_mae)
    if t <= 0.0:
        return True
    slow_t = float(thresholds.slow_block_mae)
    if next_block is None:
        return prev_block >= slow_t
    if prev_block >= t:
        return True
    if min(prev_block, next_block) >= slow_t:
        return True
    return False


@dataclass(frozen=True)
class PreviewResult:
    """轻量纯内存判重统计结果。"""

    strategy: str
    thresholds: ReuseThresholds
    total_frames: int
    infer_frames: int
    reuse_frames: int
    exact_frames: int
    approximate_frames: int
    reuse_rate: float


@dataclass(frozen=True)
class ClassificationResult:
    """单次全片判重结果（对调度与前端统一暴露两态 infer/reuse）。"""

    strategy: str
    algorithm: str
    thresholds: ReuseThresholds
    reps: np.ndarray       # int32 [N]
    decisions: np.ndarray  # uint8 [N] (1=infer, 0=reuse)
    exact_frames: int
    approximate_frames: int

    @property
    def total_frames(self) -> int:
        return int(len(self.decisions))

    @property
    def infer_frames(self) -> int:
        return int(self.decisions.sum())

    @property
    def reuse_frames(self) -> int:
        return self.total_frames - self.infer_frames

    @property
    def reuse_rate(self) -> float:
        return 0.0 if self.total_frames == 0 else self.reuse_frames / self.total_frames

    def mapping_pairs(self) -> list[list[Any]]:
        return [
            [int(rep), "infer" if int(dec) == 1 else "reuse"]
            for rep, dec in zip(self.reps.tolist(), self.decisions.tolist())
        ]

    def stats_dict(self) -> dict[str, Any]:
        return {
            "total_frames": self.total_frames,
            "infer_frames": self.infer_frames,
            "reuse_frames": self.reuse_frames,
            "exact_frames": self.exact_frames,
            "approximate_frames": self.approximate_frames,
            "reuse_rate": round(self.reuse_rate, 6),
        }


def classify_off(total_frames: int) -> ClassificationResult:
    reps = np.arange(total_frames, dtype=np.int32)
    decisions = np.ones(total_frames, dtype=np.uint8)
    return ClassificationResult(
        strategy="off",
        algorithm=ALGORITHM_VERSIONS["off"],
        thresholds=ReuseThresholds(0.0, 0.0),
        reps=reps,
        decisions=decisions,
        exact_frames=0,
        approximate_frames=0,
    )


def classify_from_vs_prev(
    prev_block: np.ndarray,
    prev_exact: np.ndarray,
    thresholds: ReuseThresholds,
    *,
    strategy: str = "reuse",
) -> ClassificationResult:
    """对一维 vs_prev block_mae 与 exact 数组直接执行向量化判重。"""
    norm_strategy = normalize_strategy(strategy)
    prev_b = np.asarray(prev_block, dtype=np.float64)
    prev_e = np.asarray(prev_exact, dtype=bool)
    n = int(len(prev_b))
    if len(prev_e) != n:
        raise ValueError(f"prev_block 与 prev_exact 长度不一致：{n} != {len(prev_e)}")
    if norm_strategy == "off":
        return classify_off(n)
    if n == 0:
        return ClassificationResult(
            strategy="reuse",
            algorithm=ALGORITHM_VERSIONS["reuse"],
            thresholds=thresholds,
            reps=np.empty(0, dtype=np.int32),
            decisions=np.empty(0, dtype=np.uint8),
            exact_frames=0,
            approximate_frames=0,
        )

    decisions = np.ones(n, dtype=np.uint8)
    if n > 1:
        t = float(thresholds.block_mae)
        slow_t = float(thresholds.slow_block_mae)
        exact_tail = prev_e[1:]
        if t <= 0.0:
            is_infer = ~exact_tail
        else:
            is_infer = prev_b[1:] >= t
            if n > 2:
                min_adj = np.minimum(prev_b[1:-1], prev_b[2:])
                is_infer[:-1] |= min_adj >= slow_t
            is_infer[-1] = prev_b[-1] >= slow_t
            is_infer &= ~exact_tail
        decisions[1:] = is_infer.astype(np.uint8)

    idx_arr = np.arange(n, dtype=np.int32)
    reps = np.maximum.accumulate(np.where(decisions == 1, idx_arr, 0)).astype(np.int32)

    reuse_mask = decisions == 0
    reuse_cnt = int(reuse_mask.sum())
    exact_cnt = int(np.sum(reuse_mask & prev_e))
    approx_cnt = reuse_cnt - exact_cnt

    return ClassificationResult(
        strategy="reuse",
        algorithm=ALGORITHM_VERSIONS["reuse"],
        thresholds=thresholds,
        reps=reps,
        decisions=decisions,
        exact_frames=exact_cnt,
        approximate_frames=approx_cnt,
    )


def preview_from_vs_prev(
    prev_block: np.ndarray,
    prev_exact: np.ndarray,
    thresholds: ReuseThresholds,
    *,
    strategy: str = "reuse",
) -> PreviewResult:
    """基于一维 vs_prev 数组返回轻量判重统计。"""
    res = classify_from_vs_prev(prev_block, prev_exact, thresholds, strategy=strategy)
    return PreviewResult(
        strategy=res.strategy,
        thresholds=res.thresholds,
        total_frames=res.total_frames,
        infer_frames=res.infer_frames,
        reuse_frames=res.reuse_frames,
        exact_frames=res.exact_frames,
        approximate_frames=res.approximate_frames,
        reuse_rate=round(res.reuse_rate, 6),
    )


def classify_frames(
    frames: Iterable[bytes],
    size: tuple[int, int],
    thresholds: ReuseThresholds,
    *,
    strategy: str = "reuse",
    cancel_check: Callable[[], bool] | None = None,
    use_native: bool = True,
) -> ClassificationResult:
    """从原始 yuv420p 帧流提取相邻帧 block_mae 并执行向量化判重。"""
    norm_strategy = normalize_strategy(strategy)
    grid = compute_grid_spec(*size)
    prev_raw: bytes | None = None
    prev_feat: FrameFeature | None = None
    prev_block_list: list[float] = []
    prev_exact_list: list[bool] = []

    for idx, frame in enumerate(frames):
        if cancel_check is not None and cancel_check():
            raise CancelledError("帧判重已取消")
        if norm_strategy == "off":
            prev_block_list.append(0.0)
            prev_exact_list.append(False)
            continue
        if prev_raw is not None and prev_feat is not None and frame == prev_raw:
            cur_feat = prev_feat
            pm = PairMetrics(block_mae=0.0, exact=True)
        else:
            cur_feat = extract_frame_features(frame, grid, use_native=use_native)
            if idx == 0 or prev_feat is None:
                pm = PairMetrics(block_mae=0.0, exact=False)
            else:
                pm = pair_metrics_single(prev_feat, cur_feat, use_native=use_native)
        prev_block_list.append(float(pm.block_mae) if idx > 0 else 0.0)
        prev_exact_list.append(bool(pm.exact) if idx > 0 else False)
        prev_raw = frame
        prev_feat = cur_feat

    return classify_from_vs_prev(
        np.asarray(prev_block_list, dtype=np.float64),
        np.asarray(prev_exact_list, dtype=bool),
        thresholds,
        strategy=norm_strategy,
    )


def validate_mapping(mapping: list[Any], count: int, strategy: str) -> bool:
    """校验确认后的逐帧映射 [[rep, 'infer'|'reuse'], ...] 拓扑合法性。"""
    try:
        norm_strategy = normalize_strategy(strategy)
    except ValueError:
        return False
    if not isinstance(mapping, list) or len(mapping) != count:
        return False
    current_rep: int | None = None
    for index, item in enumerate(mapping):
        if not isinstance(item, list) or len(item) != 2:
            return False
        rep, action = item
        if isinstance(rep, bool) or not isinstance(rep, int):
            return False
        if action == "infer":
            if rep != index:
                return False
            current_rep = index
        elif action == "reuse":
            if norm_strategy == "off" or current_rep is None or rep != current_rep:
                return False
        else:
            return False
    return True
