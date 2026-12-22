/*
 * Pure C99 native accelerator for adaptive fixed-point YUV grid + Y linear
 * spatial moment frame feature extraction and local block/moment diff.
 *
 * Zero external runtime dependencies; runtime AVX2 dispatch with SSE2/scalar
 * fallback. Exports a stable C ABI (version 2) consumed via ctypes.
 */

#include <stdint.h>
#include <stddef.h>
#include <math.h>
#include <stdlib.h>

#if defined(_WIN32) || defined(__CYGWIN__)
#  define REUSE_EXPORT __declspec(dllexport)
#else
#  define REUSE_EXPORT __attribute__((visibility("default")))
#endif

#if defined(__x86_64__) || defined(_M_X64) || defined(__i386__) || defined(_M_IX86)
#  define REUSE_X86 1
#  include <immintrin.h>
#  if defined(_MSC_VER)
#    include <intrin.h>
#  endif
#else
#  define REUSE_X86 0
#endif

static int g_has_avx2_cached = -1;

static int detect_avx2(void) {
#if !REUSE_X86
    return 0;
#elif defined(_MSC_VER)
    int info[4] = {0, 0, 0, 0};
    __cpuid(info, 0);
    if (info[0] < 7) return 0;
    __cpuidex(info, 1, 0);
    if ((info[2] & (1 << 27)) == 0 || (info[2] & (1 << 28)) == 0) return 0;
    unsigned __int64 xcr0 = _xgetbv(0);
    if ((xcr0 & 0x6) != 0x6) return 0;
    __cpuidex(info, 7, 0);
    return (info[1] & (1 << 5)) != 0 ? 1 : 0;
#elif defined(__GNUC__) || defined(__clang__)
    __builtin_cpu_init();
    return __builtin_cpu_supports("avx2") ? 1 : 0;
#else
    return 0;
#endif
}

REUSE_EXPORT int reuse_accel_abi_version(void) {
    return 2;
}

REUSE_EXPORT int reuse_accel_has_avx2(void) {
    if (g_has_avx2_cached < 0) {
        g_has_avx2_cached = detect_avx2();
    }
    return g_has_avx2_cached;
}

static inline uint16_t round_pos_q64(int64_t sum_i, int64_t area) {
    double val = ((double)sum_i * 64.0) / (double)area;
    return (uint16_t)floor(val + 0.5);
}

static inline int16_t round_signed_q64(int64_t sum_w, int64_t denom) {
    double val = ((double)sum_w * 64.0) / (double)denom;
    if (val >= 0.0) {
        return (int16_t)floor(val + 0.5);
    }
    return (int16_t)(-floor(-val + 0.5));
}

REUSE_EXPORT void reuse_extract_features_yuv420p(
    const uint8_t* frame,
    int w,
    int h,
    int gw,
    int gh,
    int cgw,
    int cgh,
    const int32_t* y_x0,
    const int32_t* y_x1,
    const int32_t* y_y0,
    const int32_t* y_y1,
    const int32_t* uv_x0,
    const int32_t* uv_x1,
    const int32_t* uv_y0,
    const int32_t* uv_y1,
    uint16_t* out_my,
    uint16_t* out_mu,
    uint16_t* out_mv,
    int16_t* out_mx,
    int16_t* out_my_mom
) {
    const uint8_t* y_ptr = frame;
    const int cw = (w + 1) / 2;
    const int ch = (h + 1) / 2;
    const size_t y_bytes = (size_t)w * (size_t)h;
    const size_t uv_bytes = (size_t)cw * (size_t)ch;
    const uint8_t* u_ptr = frame + y_bytes;
    const uint8_t* v_ptr = u_ptr + uv_bytes;

    /* Y plane: mean + linear X/Y spatial moments (Q=64) */
    for (int r = 0; r < gh; ++r) {
        const int y0 = y_y0[r];
        const int y1 = y_y1[r];
        const int bh = y1 - y0;
        const int row_base = r * gw;

        for (int c = 0; c < gw; ++c) {
            const int x0 = y_x0[c];
            const int x1 = y_x1[c];
            const int bw = x1 - x0;
            const int64_t area = (int64_t)bw * (int64_t)bh;

            int64_t sum_i = 0;
            int64_t sum_wx = 0;
            int64_t sum_wy = 0;

            const int bw_m1 = bw - 1;
            const int bh_m1 = bh - 1;

            for (int ly = 0; ly < bh; ++ly) {
                const uint8_t* line = y_ptr + (size_t)(y0 + ly) * (size_t)w + (size_t)x0;
                int64_t row_sum = 0;
                int64_t row_wx = 0;
                if (bw > 1) {
                    int wx = -bw_m1;
                    for (int lx = 0; lx < bw; ++lx) {
                        const int64_t p = (int64_t)line[lx];
                        row_sum += p;
                        row_wx += (int64_t)wx * p;
                        wx += 2;
                    }
                } else {
                    row_sum = (int64_t)line[0];
                }
                sum_i += row_sum;
                sum_wx += row_wx;
                if (bh > 1) {
                    sum_wy += (int64_t)(2 * ly - bh_m1) * row_sum;
                }
            }

            const int idx = row_base + c;
            out_my[idx] = round_pos_q64(sum_i, area);
            if (bw > 1) {
                out_mx[idx] = round_signed_q64(sum_wx, area * (int64_t)bw_m1);
            } else {
                out_mx[idx] = 0;
            }
            if (bh > 1) {
                out_my_mom[idx] = round_signed_q64(sum_wy, area * (int64_t)bh_m1);
            } else {
                out_my_mom[idx] = 0;
            }
        }
    }

    /* U and V planes: mean only (Q=64) */
    for (int r = 0; r < cgh; ++r) {
        const int y0 = uv_y0[r];
        const int y1 = uv_y1[r];
        const int bh = y1 - y0;
        const int row_base = r * cgw;

        for (int c = 0; c < cgw; ++c) {
            const int x0 = uv_x0[c];
            const int x1 = uv_x1[c];
            const int bw = x1 - x0;
            const int64_t area = (int64_t)bw * (int64_t)bh;

            int64_t sum_u = 0;
            int64_t sum_v = 0;

            for (int ly = 0; ly < bh; ++ly) {
                const size_t off = (size_t)(y0 + ly) * (size_t)cw + (size_t)x0;
                const uint8_t* lu = u_ptr + off;
                const uint8_t* lv = v_ptr + off;
                for (int lx = 0; lx < bw; ++lx) {
                    sum_u += (int64_t)lu[lx];
                    sum_v += (int64_t)lv[lx];
                }
            }

            const int idx = row_base + c;
            out_mu[idx] = round_pos_q64(sum_u, area);
            out_mv[idx] = round_pos_q64(sum_v, area);
        }
    }
}

/* ---- Scalar / SSE2 kernels ---- */

static int32_t diff_max_u16_scalar(const uint16_t* a, const uint16_t* b, int n) {
    int32_t mx = 0;
    for (int i = 0; i < n; ++i) {
        int32_t d = (int32_t)a[i] - (int32_t)b[i];
        if (d < 0) d = -d;
        if (d > mx) mx = d;
    }
    return mx;
}

static int32_t diff_max_i16_scalar(const int16_t* a, const int16_t* b, int n) {
    int32_t mx = 0;
    for (int i = 0; i < n; ++i) {
        int32_t d = (int32_t)a[i] - (int32_t)b[i];
        if (d < 0) d = -d;
        if (d > mx) mx = d;
    }
    return mx;
}

/* ---- AVX2 kernels (GCC/Clang runtime target dispatch) ---- */

#if REUSE_X86 && (defined(__GNUC__) || defined(__clang__))

__attribute__((target("avx2")))
static int32_t hmax_epu16_avx2(__m256i v) {
    __m128i lo = _mm256_castsi256_si128(v);
    __m128i hi = _mm256_extracti128_si256(v, 1);
    __m128i m = _mm_max_epu16(lo, hi);
    m = _mm_max_epu16(m, _mm_srli_si128(m, 8));
    m = _mm_max_epu16(m, _mm_srli_si128(m, 4));
    m = _mm_max_epu16(m, _mm_srli_si128(m, 2));
    return (int32_t)(uint16_t)_mm_extract_epi16(m, 0);
}

__attribute__((target("avx2")))
static int32_t diff_max_u16_avx2(const uint16_t* a, const uint16_t* b, int n) {
    /*
     * m_Y/m_U/m_V are bounded in [0, 16320], so (va - vb) fits strictly in
     * signed int16 [-16320, 16320] and abs(va - vb) in [0, 16320].
     */
    __m256i vmax = _mm256_setzero_si256();
    int i = 0;
    const int limit = n & ~15;
    for (; i < limit; i += 16) {
        __m256i va = _mm256_loadu_si256((const __m256i*)(a + i));
        __m256i vb = _mm256_loadu_si256((const __m256i*)(b + i));
        __m256i vd = _mm256_abs_epi16(_mm256_sub_epi16(va, vb));
        vmax = _mm256_max_epu16(vmax, vd);
    }

    int32_t mx = hmax_epu16_avx2(vmax);
    for (; i < n; ++i) {
        int32_t d = (int32_t)a[i] - (int32_t)b[i];
        if (d < 0) d = -d;
        if (d > mx) mx = d;
    }
    return mx;
}

__attribute__((target("avx2")))
static int32_t diff_max_i16_avx2(const int16_t* a, const int16_t* b, int n) {
    /*
     * Physical moment values are in [-16320, 16320], so |a - b| <= 32640.
     * max(a, b) - min(a, b) on signed int16 gives exact unsigned diff in epu16.
     */
    __m256i vmax = _mm256_setzero_si256();
    int i = 0;
    const int limit = n & ~15;
    for (; i < limit; i += 16) {
        __m256i va = _mm256_loadu_si256((const __m256i*)(a + i));
        __m256i vb = _mm256_loadu_si256((const __m256i*)(b + i));
        __m256i hi = _mm256_max_epi16(va, vb);
        __m256i lo = _mm256_min_epi16(va, vb);
        __m256i vd = _mm256_sub_epi16(hi, lo);
        vmax = _mm256_max_epu16(vmax, vd);
    }

    int32_t mx = hmax_epu16_avx2(vmax);
    for (; i < n; ++i) {
        int32_t d = (int32_t)a[i] - (int32_t)b[i];
        if (d < 0) d = -d;
        if (d > mx) mx = d;
    }
    return mx;
}

#endif /* REUSE_X86 && (__GNUC__ || __clang__) */

REUSE_EXPORT double reuse_pair_block_mae(
    const uint16_t* my_a,
    const uint16_t* mu_a,
    const uint16_t* mv_a,
    const int16_t* mx_a,
    const int16_t* mym_a,
    const uint16_t* my_b,
    const uint16_t* mu_b,
    const uint16_t* mv_b,
    const int16_t* mx_b,
    const int16_t* mym_b,
    int n_y,
    int n_uv
) {
    const int use_avx2 = reuse_accel_has_avx2();
    int32_t max_y = 0, max_u = 0, max_v = 0;
    int32_t max_mx = 0, max_my = 0;

#if REUSE_X86 && (defined(__GNUC__) || defined(__clang__))
    if (use_avx2) {
        max_y = diff_max_u16_avx2(my_a, my_b, n_y);
        max_u = diff_max_u16_avx2(mu_a, mu_b, n_uv);
        max_v = diff_max_u16_avx2(mv_a, mv_b, n_uv);
        max_mx = diff_max_i16_avx2(mx_a, mx_b, n_y);
        max_my = diff_max_i16_avx2(mym_a, mym_b, n_y);
    } else
#else
    (void)use_avx2;
#endif
    {
        max_y = diff_max_u16_scalar(my_a, my_b, n_y);
        max_u = diff_max_u16_scalar(mu_a, mu_b, n_uv);
        max_v = diff_max_u16_scalar(mv_a, mv_b, n_uv);
        max_mx = diff_max_i16_scalar(mx_a, mx_b, n_y);
        max_my = diff_max_i16_scalar(mym_a, mym_b, n_y);
    }

    int32_t raw_b = max_y;
    if (max_u > raw_b) raw_b = max_u;
    if (max_v > raw_b) raw_b = max_v;

    int32_t mom_b = max_mx > max_my ? max_mx : max_my;
    int32_t eff_b = raw_b > (2 * mom_b) ? raw_b : (2 * mom_b);
    return (double)eff_b / 64.0;
}
