"""生成 FrameScale 全套应用图标（ICO）与桌面端 PyInstaller 启动图（400×116 PNG）。

几何与配色严格对应 ``assets/icon.svg`` 的「层叠复用」矢量图标（viewBox 0 0 64 64），
确保主窗口顶栏、favicon、启动图与 Windows 桌面/任务栏图标视觉完全一致。
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "assets" / "splash.png"
DEFAULT_ICO_OUTPUT = REPO_ROOT / "assets" / "icon.ico"
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)

WIDTH = 400
HEIGHT = 116
SCALE = 4
ICON_VIEWBOX = 64.0
ICON_SUPERSAMPLE_PX = 1024  # 16× 超采样渲染矢量图标，避免圆角/半透明叠层锯齿

# 极简紧凑横条视觉规范（纯色哑光 + 1px 细边框，无装饰/水印/分隔线）
BG_COLOR = "#0d121a"
BORDER_COLOR = "#223044"

ICON_SIZE = 44
ICON_LEFT = 28
ICON_TOP = (HEIGHT - ICON_SIZE) // 2  # 36

# 「层叠复用」图标精确色板（与 assets/icon.svg 完全一致）
ICON_BG_COLOR = "#131b27"
ICON_BORDER_COLOR = "#243247"
ICON_REUSE_COLOR = (52, 211, 153, 255)   # #34d399
ICON_PRIMARY_COLOR = (56, 189, 248, 255) # #38bdf8

TITLE_TEXT = "FrameScale"
TITLE_LEFT = 88
TITLE_TOP = 38
TITLE_FONT_SIZE = 18
TITLE_COLOR = "#f1f5f9"


def _load_font(
    size: int,
    *,
    bold: bool = False,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates: list[tuple[Path, int]] = []
    if bold:
        candidates.extend([
            (Path(r"C:\Windows\Fonts\seguisb.ttf"), 0),
            (Path(r"C:\Windows\Fonts\segoeuib.ttf"), 0),
            (Path(r"C:\Windows\Fonts\msyhbd.ttc"), 1),
            (Path(r"C:\Windows\Fonts\msyhbd.ttc"), 0),
            (Path(r"C:\Windows\Fonts\arialbd.ttf"), 0),
        ])
    else:
        candidates.extend([
            (Path(r"C:\Windows\Fonts\segoeui.ttf"), 0),
            (Path(r"C:\Windows\Fonts\msyh.ttc"), 1),
            (Path(r"C:\Windows\Fonts\arial.ttf"), 0),
            (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), 0),
        ])
    candidates.extend([
        (Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"), 0),
        (Path("/System/Library/Fonts/Helvetica.ttc"), 0),
    ])
    for candidate, index in candidates:
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size=size, index=index)
            except OSError:
                continue
    return ImageFont.load_default()


def _draw_round_cap_polyline(
    draw: ImageDraw.ImageDraw,
    points: list[tuple[float, float]],
    color: tuple[int, int, int, int],
    width: float,
) -> None:
    """绘制带 round linecap 与 round linejoin 的折线（模拟 SVG stroke 行为）。"""
    w = max(1, round(width))
    r = width / 2.0
    for i in range(len(points) - 1):
        x0, y0 = points[i]
        x1, y1 = points[i + 1]
        draw.line([(x0, y0), (x1, y1)], fill=color, width=w)
    for x, y in points:
        draw.ellipse([x - r, y - r, x + r, y + r], fill=color)


def _draw_corner_frame_layer(
    size_px: int,
    *,
    x_start: float,
    y_bottom: float,
    y_top: float,
    x_end: float,
    radius: float,
    stroke_width: float,
    color: tuple[int, int, int, int],
    opacity: float,
) -> Image.Image:
    """绘制后方复用帧 L 型圆角折线层，并按 SVG opacity 做整层 alpha 衰减。"""
    s = size_px / ICON_VIEWBOX
    layer = Image.new("RGBA", (size_px, size_px), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    cx = x_start + radius
    cy = y_top + radius
    arc_steps = 24
    points: list[tuple[float, float]] = [(x_start * s, y_bottom * s), (x_start * s, cy * s)]
    for step in range(1, arc_steps):
        angle = math.pi + (math.pi / 2.0) * (step / arc_steps)
        px = cx + radius * math.cos(angle)
        py = cy + radius * math.sin(angle)
        points.append((px * s, py * s))
    points.extend([(cx * s, y_top * s), (x_end * s, y_top * s)])

    _draw_round_cap_polyline(draw, points, color, stroke_width * s)

    if opacity < 1.0:
        alpha = layer.getchannel("A").point(lambda a: round(a * opacity))
        layer.putalpha(alpha)
    return layer


def render_app_icon(target_px: int) -> Image.Image:
    """以 16× 超采样精确渲染「层叠复用」SVG 矢量图标为 RGBA 图像。"""
    render_px = max(ICON_SUPERSAMPLE_PX, target_px * 4)
    s = render_px / ICON_VIEWBOX
    canvas = Image.new("RGBA", (render_px, render_px), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # 1. 圆角底框：<rect x="2" y="2" width="60" height="60" rx="14" fill="#131b27" stroke="#243247" stroke-width="2"/>
    # SVG stroke 居中于路径 x=2..62, y=2..62，故外边界为 1..63，外圆角半径为 15。
    bg_stroke_w = 2.0 * s
    bg_half = bg_stroke_w / 2.0
    draw.rounded_rectangle(
        [2 * s - bg_half, 2 * s - bg_half, 62 * s + bg_half, 62 * s + bg_half],
        radius=14 * s + bg_half,
        fill=ICON_BG_COLOR,
        outline=ICON_BORDER_COLOR,
        width=max(1, round(bg_stroke_w)),
    )

    # 2. 后方复用帧层 2（opacity=0.45）：M13 35V18C13 15.24 15.24 13 18 13H35
    layer2 = _draw_corner_frame_layer(
        render_px,
        x_start=13.0,
        y_bottom=35.0,
        y_top=13.0,
        x_end=35.0,
        radius=5.0,
        stroke_width=3.4,
        color=ICON_REUSE_COLOR,
        opacity=0.45,
    )
    canvas = Image.alpha_composite(canvas, layer2)

    # 3. 后方复用帧层 1（opacity=0.88）：M19 42V24C19 21.24 21.24 19 24 19H42
    layer1 = _draw_corner_frame_layer(
        render_px,
        x_start=19.0,
        y_bottom=42.0,
        y_top=19.0,
        x_end=42.0,
        radius=5.0,
        stroke_width=3.6,
        color=ICON_REUSE_COLOR,
        opacity=0.88,
    )
    canvas = Image.alpha_composite(canvas, layer1)

    fg_draw = ImageDraw.Draw(canvas)

    # 4. 前景关键超分帧：<rect x="25" y="25" width="26" height="26" rx="5" stroke="#38bdf8" stroke-width="3.8"/>
    fg_sw = 3.8 * s
    fg_half = fg_sw / 2.0
    fg_draw.rounded_rectangle(
        [25 * s - fg_half, 25 * s - fg_half, 51 * s + fg_half, 51 * s + fg_half],
        radius=5 * s + fg_half,
        outline=ICON_PRIMARY_COLOR,
        width=max(1, round(fg_sw)),
    )

    # 5. 内部右上锐利缩放角标：<path d="M36 32H44V40" stroke="#34d399" stroke-width="3.4"/>
    _draw_round_cap_polyline(
        fg_draw,
        [(36 * s, 32 * s), (44 * s, 32 * s), (44 * s, 40 * s)],
        ICON_REUSE_COLOR,
        3.4 * s,
    )

    # 6. 左下亮点：<circle cx="33" cy="43" r="2.2" fill="#38bdf8"/>
    dot_r = 2.2 * s
    fg_draw.ellipse(
        [33 * s - dot_r, 43 * s - dot_r, 33 * s + dot_r, 43 * s + dot_r],
        fill=ICON_PRIMARY_COLOR,
    )

    if target_px != render_px:
        return canvas.resize((target_px, target_px), Image.Resampling.LANCZOS)
    return canvas


def generate_icon_ico(output_path: Path = DEFAULT_ICO_OUTPUT) -> Path:
    """生成包含多分辨率位图（16~256px）的 Windows ``icon.ico``。"""
    master = render_app_icon(256)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    master.save(
        output_path,
        format="ICO",
        sizes=[(sz, sz) for sz in ICO_SIZES],
    )
    return output_path


def generate_splash_image(output_path: Path = DEFAULT_OUTPUT) -> Path:
    """生成 400×116 RGB 无透明通道启动图；主标题下方留白作为 pyi_splash 动态文案槽位。"""
    canvas = Image.new("RGB", (WIDTH * SCALE, HEIGHT * SCALE), BG_COLOR)

    # 左侧图标（44×44，垂直居中于 x=28, y=36），与桌面/任务栏/顶栏图标完全一致
    icon = render_app_icon(ICON_SIZE * SCALE)
    canvas.paste(icon, (ICON_LEFT * SCALE, ICON_TOP * SCALE), icon)

    # 右侧第一行：静态主标题（第二行完全留白给 pyi_splash 动态绘制状态文案）
    draw = ImageDraw.Draw(canvas)
    title_font = _load_font(TITLE_FONT_SIZE * SCALE, bold=True)
    bbox = draw.textbbox((0, 0), TITLE_TEXT, font=title_font)
    draw.text(
        (TITLE_LEFT * SCALE - bbox[0], TITLE_TOP * SCALE - bbox[1]),
        TITLE_TEXT,
        font=title_font,
        fill=TITLE_COLOR,
    )

    image = canvas.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    final_draw = ImageDraw.Draw(image)
    # 缩放后再绘制 1px 直角外边框，确保四边锐利清晰
    final_draw.rectangle([0, 0, WIDTH - 1, HEIGHT - 1], outline=BORDER_COLOR, width=1)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(output_path, format="PNG", optimize=True)
    return output_path


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="生成 FrameScale 启动图 PNG 与 Windows ICO 图标")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="输出启动图 PNG 路径")
    parser.add_argument("--ico-output", type=Path, default=DEFAULT_ICO_OUTPUT, help="输出 Windows ICO 路径")
    parser.add_argument("--skip-ico", action="store_true", help="仅生成启动图 PNG，跳过 ICO")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    output = generate_splash_image(args.output)
    print(f"[generate_splash] 已生成启动图：{output}")
    if not args.skip_ico:
        ico_output = generate_icon_ico(args.ico_output)
        print(f"[generate_splash] 已生成图标：{ico_output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
