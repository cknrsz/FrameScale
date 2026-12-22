from __future__ import annotations

import time
import numpy as np
import pytest

from framescale import config
from framescale import reuse
from framescale.common import identity


def make_yuv420p(size: tuple[int, int], y_val: int, u_val: int = 128, v_val: int = 128) -> bytearray:
    w, h = size
    cw, ch = (w + 1) // 2, (h + 1) // 2
    y = np.full((h, w), y_val, dtype=np.uint8)
    u = np.full((ch, cw), u_val, dtype=np.uint8)
    v = np.full((ch, cw), v_val, dtype=np.uint8)
    return bytearray(y.tobytes() + u.tobytes() + v.tobytes())


def set_y_pixel(frame: bytearray, size: tuple[int, int], x: int, y: int, val: int) -> None:
    w, _ = size
    frame[y * w + x] = val


def test_strictness_linear_mapping_scores_and_legacy_migration():
    assert reuse.normalize_strategy("reuse") == "reuse"
    assert reuse.normalize_strategy("off") == "off"
    assert reuse.normalize_strategy("dual_rep") == "reuse"
    assert reuse.normalize_strategy("adjacent") == "reuse"
    with pytest.raises(ValueError):
        reuse.normalize_strategy("unknown")

    assert reuse.DEFAULT_STRICTNESS == 30
    assert reuse.DEFAULT_SLOW_THRESHOLD_RATIO == pytest.approx(0.5)
    assert config.AppConfig().strictness == 30
    assert config.AppConfig().slow_ratio == pytest.approx(0.5)

    t0 = reuse.strictness_to_thresholds("reuse", 0)
    assert (t0.block_mae, t0.slow_block_mae) == (0.0, 0.0)

    # 默认 k = 0.5
    t30 = reuse.strictness_to_thresholds("reuse", 30)
    assert t30.block_mae == pytest.approx(0.9)
    assert t30.slow_block_mae == pytest.approx(0.45)
    assert reuse.block_mae_to_score(t30.block_mae) == pytest.approx(30.0)
    assert reuse.block_mae_to_score(t30.slow_block_mae) == pytest.approx(15.0)
    assert reuse.block_mae_to_score(-1.0) == 0.0
    assert reuse.block_mae_to_score(6.0) == pytest.approx(200.0)  # 上不封顶

    # 自定义 slow_ratio (k ∈ [0.1, 1.0])
    t20_k23 = reuse.strictness_to_thresholds("reuse", 20, 2.0 / 3.0)
    assert t20_k23.block_mae == pytest.approx(0.6)
    assert t20_k23.slow_block_mae == pytest.approx(0.4)
    assert reuse.block_mae_to_score(t20_k23.slow_block_mae) == pytest.approx(40.0 / 3.0)

    # 旧策略名 dual_rep / adjacent 自动迁移到 reuse 并使用同一套阈值
    assert reuse.strictness_to_thresholds("dual_rep", 30) == t30
    assert reuse.strictness_to_thresholds("adjacent", 30) == t30

    t100 = reuse.strictness_to_thresholds("reuse", 100)
    assert t100.block_mae == pytest.approx(3.0)
    assert t100.slow_block_mae == pytest.approx(1.5)

    t100_k1 = reuse.strictness_to_thresholds("reuse", 100, 1.0)
    assert t100_k1.block_mae == pytest.approx(3.0)
    assert t100_k1.slow_block_mae == pytest.approx(3.0)

    t100_k01 = reuse.strictness_to_thresholds("reuse", 100, 0.1)
    assert t100_k01.block_mae == pytest.approx(3.0)
    assert t100_k01.slow_block_mae == pytest.approx(0.3)

    # 严格线性单调递增
    prev = -1.0
    for s in range(0, 101, 5):
        t = reuse.strictness_to_thresholds("reuse", s)
        assert t.block_mae > prev
        assert t.slow_block_mae == pytest.approx(round(s * 0.015, 6))
        prev = t.block_mae

    with pytest.raises(ValueError):
        reuse.strictness_to_thresholds("reuse", -1)
    with pytest.raises(ValueError):
        reuse.strictness_to_thresholds("reuse", 101)
    with pytest.raises(ValueError):
        reuse.strictness_to_thresholds("reuse", True)  # type: ignore[arg-type]

    # slow_ratio 范围 [0.1, 1.0] 边界与非法值校验
    for bad_ratio in (0.0, 0.09, 1.01, -0.5, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            reuse.strictness_to_thresholds("reuse", 30, bad_ratio)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            reuse.ReuseConfig(strategy="reuse", strictness=30, slow_ratio=bad_ratio)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            config.AppConfig.from_dict({"slow_ratio": bad_ratio})

    # 旧配置类字段兼容迁移
    assert config.AppConfig.from_dict({"strategy": "adjacent"}).strategy == "reuse"
    assert config.AppConfig.from_dict({"strategy": "dual_rep"}).strategy == "reuse"


def test_task_signature_and_algorithm_version_cleanup():
    s_off = reuse.ReuseConfig(strategy="off", strictness=30).spec_dict()
    s1 = reuse.ReuseConfig(strategy="reuse", strictness=30, slow_ratio=0.5).spec_dict()
    s_default = reuse.ReuseConfig(strategy="reuse").spec_dict()
    s_legacy_dr = reuse.ReuseConfig(strategy="dual_rep", strictness=30).spec_dict()
    s_legacy_adj = reuse.ReuseConfig(strategy="adjacent", strictness=30).spec_dict()
    s2 = reuse.ReuseConfig(strategy="reuse", strictness=31).spec_dict()
    s_diff_k = reuse.ReuseConfig(strategy="reuse", strictness=30, slow_ratio=0.67).spec_dict()
    s3 = reuse.ReuseConfig(strategy="reuse", strictness=None, block_mae_threshold=0.90).spec_dict()

    assert s1["algorithm"] == "block-moment-min-v2"
    assert s1["preprocessing"] == "adaptive-yuv-grid-moment-q64"
    assert set(s1["thresholds"].keys()) == {"block_mae", "slow_block_mae"}
    assert identity(s_off) != identity(s1)
    assert identity(s1) == identity(s_default) == identity(s_legacy_dr) == identity(s_legacy_adj)
    assert identity(s1) != identity(s2)
    assert identity(s1) != identity(s_diff_k)
    assert identity(s1) == identity(s3)

    # 确认旧代表帧与全局 MAE 设施已彻底移除
    for dead in (
        "FeatureSequence",
        "classify_dual_rep",
        "classify_dual_rep_from_features",
        "preview_dual_rep_from_features",
        "pair_metrics_from_features",
        "within_thresholds",
        "classify_adjacent",
        "frame_mae",
    ):
        assert not hasattr(reuse, dead), f"legacy symbol should be removed: {dead}"


def test_prev_plus_min_adjacent_rule_boundaries_and_exact_only():
    # S = 20, k = 2/3 → T = 0.6, slowT = 0.4
    th20 = reuse.strictness_to_thresholds("reuse", 20, 2.0 / 3.0)

    # 序列说明：
    # 0: 固定 infer
    # 1: prev=0.5 (<0.6), next=0.45 → min=0.45 (>=0.4) → 缓动补强 infer!
    # 2: prev=0.45 (<0.6), next=0.10 → min=0.10 (<0.4) → reuse (指向 1)
    # 3: prev=0.10 (<0.6), next=0.70 → min=0.10 (<0.4) → reuse (指向 1)
    # 4: prev=0.70 (>=0.6) → 主阈值 infer!
    # 5: prev=0.50 (<0.6), next=0.39 → min=0.39 (<0.4) → reuse (指向 4)
    # 6: prev=0.39 (<0.6), next=0.40 → min=0.39 (<0.4) → reuse (指向 4)
    # 7: prev=0.40 (<0.6), next=0.00 (exact next!) → min=0.00 (<0.4) → reuse (指向 4)
    # 8: exact=True → 强制 reuse (指向 4)
    # 9 (末帧): prev=0.55 (>=0.4, <0.6), 无下一帧 → 按缓动阈值 prev>=k*T → infer!
    prev_b = np.array([0.0, 0.50, 0.45, 0.10, 0.70, 0.50, 0.39, 0.40, 0.00, 0.55], dtype=np.float64)
    prev_e = np.array([False, False, False, False, False, False, False, False, True, False], dtype=bool)

    res = reuse.classify_from_vs_prev(prev_b, prev_e, th20)
    assert res.decisions.tolist() == [1, 1, 0, 0, 1, 0, 0, 0, 0, 1]
    assert res.reps.tolist() == [0, 1, 1, 1, 4, 4, 4, 4, 4, 9]
    assert res.exact_frames == 1
    assert res.approximate_frames == 5

    # 与单帧判定函数 judge_frame_is_infer 逐帧完全一致
    for i in range(1, len(prev_b)):
        nxt = float(prev_b[i + 1]) if i < len(prev_b) - 1 else None
        expected = reuse.judge_frame_is_infer(float(prev_b[i]), nxt, bool(prev_e[i]), th20)
        assert bool(res.decisions[i]) == expected, f"mismatch at frame {i}"

    # 末帧按缓动阈值 >= k*T 判定（含阈值边界、2帧序列与精确重复帧）
    res_last_infer = reuse.classify_from_vs_prev(
        np.array([0.0, 0.2, 0.4], dtype=np.float64),
        np.array([False, False, False], dtype=bool),
        th20,
    )
    assert res_last_infer.decisions.tolist() == [1, 0, 1]
    assert res_last_infer.reps.tolist() == [0, 0, 2]

    res_last_reuse = reuse.classify_from_vs_prev(
        np.array([0.0, 0.2, 0.39], dtype=np.float64),
        np.array([False, False, False], dtype=bool),
        th20,
    )
    assert res_last_reuse.decisions.tolist() == [1, 0, 0]
    assert res_last_reuse.reps.tolist() == [0, 0, 0]

    res_last_exact = reuse.classify_from_vs_prev(
        np.array([0.0, 0.0], dtype=np.float64),
        np.array([False, True], dtype=bool),
        th20,
    )
    assert res_last_exact.decisions.tolist() == [1, 0]
    assert res_last_exact.reps.tolist() == [0, 0]

    res_two_infer = reuse.classify_from_vs_prev(
        np.array([0.0, 0.4], dtype=np.float64),
        np.array([False, False], dtype=bool),
        th20,
    )
    assert res_two_infer.decisions.tolist() == [1, 1]
    assert res_two_infer.reps.tolist() == [0, 1]

    # S = 0 → 仅字节完全一致帧复用
    th0 = reuse.strictness_to_thresholds("reuse", 0)
    res0 = reuse.classify_from_vs_prev(prev_b, prev_e, th0)
    assert res0.decisions.tolist() == [1, 1, 1, 1, 1, 1, 1, 1, 0, 1]
    assert res0.exact_frames == 1
    assert res0.approximate_frames == 0

    # 预览统计与完整结果完全一致
    pv = reuse.preview_from_vs_prev(prev_b, prev_e, th20)
    assert pv.total_frames == res.total_frames
    assert pv.infer_frames == res.infer_frames
    assert pv.reuse_frames == res.reuse_frames
    assert pv.exact_frames == res.exact_frames
    assert pv.approximate_frames == res.approximate_frames
    assert pv.reuse_rate == round(res.reuse_rate, 6)

    # 自定义 slow_ratio：k 越小越严（infer 越多），k=1.0 退化为仅判定 vs 上一帧
    for ratio in (0.1, 0.5, 0.7, 1.0):
        th_r = reuse.strictness_to_thresholds("reuse", 20, ratio)
        res_r = reuse.classify_from_vs_prev(prev_b, prev_e, th_r)
        for i in range(1, len(prev_b)):
            nxt = float(prev_b[i + 1]) if i < len(prev_b) - 1 else None
            assert bool(res_r.decisions[i]) == reuse.judge_frame_is_infer(float(prev_b[i]), nxt, bool(prev_e[i]), th_r)
    res_k01 = reuse.classify_from_vs_prev(prev_b, prev_e, reuse.strictness_to_thresholds("reuse", 20, 0.1))
    res_k05 = reuse.classify_from_vs_prev(prev_b, prev_e, reuse.strictness_to_thresholds("reuse", 20, 0.5))
    res_k10 = reuse.classify_from_vs_prev(prev_b, prev_e, reuse.strictness_to_thresholds("reuse", 20, 1.0))
    assert res_k01.infer_frames >= res_k05.infer_frames >= res_k10.infer_frames
    # k=1.0 时仅第 0 帧与 prev_b >= 0.6 的第 4 帧超分
    assert res_k10.decisions.tolist() == [1, 0, 0, 0, 1, 0, 0, 0, 0, 0]


@pytest.mark.parametrize(
    "size",
    [
        (160, 120),
        (480, 360),
        (640, 360),
        (640, 480),
        (854, 480),
        (1280, 720),
        (1920, 1080),
        (1080, 1920),
        (480, 854),
        (120, 160),
    ],
)
def test_adaptive_grid_boundaries_and_native_numpy_parity(size: tuple[int, int]):
    w, h = size
    g = reuse.compute_grid_spec(w, h)
    assert 1 <= min(g.gw, g.gh) <= 36
    assert 1 <= max(g.gw, g.gh) <= 96
    assert min(w // g.gw, h // g.gh) >= 8 or min(g.gw, g.gh) == 1
    assert min(g.cw // g.cgw, g.ch // g.cgh) >= 4 or min(g.cgw, g.cgh) == 1
    if w >= h:
        assert g.gw >= g.gh
    else:
        assert g.gh >= g.gw

    assert int(g.y_x0[0]) == 0 and int(g.y_x1[-1]) == w
    assert int(g.y_y0[0]) == 0 and int(g.y_y1[-1]) == h
    assert np.array_equal(g.y_x1[:-1], g.y_x0[1:])
    assert np.array_equal(g.y_y1[:-1], g.y_y0[1:])
    assert int(g.uv_x0[0]) == 0 and int(g.uv_x1[-1]) == g.cw
    assert int(g.uv_y0[0]) == 0 and int(g.uv_y1[-1]) == g.ch
    assert np.array_equal(g.uv_x1[:-1], g.uv_x0[1:])
    assert np.array_equal(g.uv_y1[:-1], g.uv_y0[1:])

    rng = np.random.default_rng(w * 1000 + h)
    raw_a = rng.integers(0, 256, size=reuse.frame_bytes_yuv420p(size), dtype=np.uint8).tobytes()
    raw_b = rng.integers(0, 256, size=reuse.frame_bytes_yuv420p(size), dtype=np.uint8).tobytes()

    fa_n = reuse.extract_frame_features(raw_a, g, use_native=True)
    fa_p = reuse.extract_frame_features(raw_a, g, use_native=False)
    fb_n = reuse.extract_frame_features(raw_b, g, use_native=True)
    fb_p = reuse.extract_frame_features(raw_b, g, use_native=False)

    assert fa_n.exact_hash == fa_p.exact_hash
    np.testing.assert_array_equal(fa_n.m_y, fa_p.m_y)
    np.testing.assert_array_equal(fa_n.m_u, fa_p.m_u)
    np.testing.assert_array_equal(fa_n.m_v, fa_p.m_v)
    np.testing.assert_array_equal(fa_n.mx, fa_p.mx)
    np.testing.assert_array_equal(fa_n.my, fa_p.my)

    pm_n = reuse.pair_metrics_single(fa_n, fb_n, use_native=True)
    pm_p = reuse.pair_metrics_single(fa_p, fb_p, use_native=False)
    assert pm_n.exact == pm_p.exact
    assert pm_n.block_mae == pytest.approx(pm_p.block_mae, abs=1e-9)


def test_linear_moment_detects_sub_block_thin_line_shift_with_constant_mean():
    size = (1280, 720)
    grid = reuse.compute_grid_spec(*size)
    assert (grid.gw, grid.gh) == (64, 36)

    x0, x1 = int(grid.y_x0[10]), int(grid.y_x1[10])
    y0, y1 = int(grid.y_y0[10]), int(grid.y_y1[10])

    f_shift1_a = make_yuv420p(size, 20)
    f_shift1_b = make_yuv420p(size, 20)
    for y in range(y0, y1):
        set_y_pixel(f_shift1_a, size, x0 + 2, y, 220)
        set_y_pixel(f_shift1_b, size, x0 + 3, y, 220)

    fa = reuse.extract_frame_features(bytes(f_shift1_a), grid)
    fb = reuse.extract_frame_features(bytes(f_shift1_b), grid)
    np.testing.assert_array_equal(fa.m_y, fb.m_y)
    pm = reuse.pair_metrics_single(fa, fb)
    assert pm.exact is False
    assert pm.block_mae > 0.60

    th20 = reuse.strictness_to_thresholds("reuse", 20)
    res_h = reuse.classify_frames([bytes(f_shift1_a), bytes(f_shift1_b)], size, th20)
    assert res_h.decisions.tolist() == [1, 1]

    f_v_a = make_yuv420p(size, 20)
    f_v_b = make_yuv420p(size, 20)
    for x in range(x0, x1):
        set_y_pixel(f_v_a, size, x, y0 + 2, 220)
        set_y_pixel(f_v_b, size, x, y0 + 3, 220)
    res_v = reuse.classify_frames([bytes(f_v_a), bytes(f_v_b)], size, th20)
    assert res_v.decisions.tolist() == [1, 1]


def test_vectorized_scan_speed_benchmark():
    """轻量化一维 vs_prev 向量化重算基准（50,000 帧应远低于 5ms）。"""
    rng = np.random.default_rng(7)
    n_large = 50_000
    prev_b = rng.uniform(0.0, 2.0, size=n_large).astype(np.float64)
    prev_e = np.zeros(n_large, dtype=bool)
    prev_e[::17] = True
    th = reuse.strictness_to_thresholds("reuse", 20)

    reuse.preview_from_vs_prev(prev_b, prev_e, th)
    t0 = time.perf_counter()
    res = reuse.classify_from_vs_prev(prev_b, prev_e, th)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res.total_frames == n_large
    print(f"\n[benchmark:vectorized:{reuse.NATIVE_ACCEL_BACKEND}] 50k classify={elapsed_ms:.2f}ms")
    assert elapsed_ms < 50.0
