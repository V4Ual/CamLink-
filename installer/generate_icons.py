"""Generates CamLink app icon assets (.png, .ico, and Android launcher mipmaps)."""

from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "assets"
RES_DIR = ROOT / "mobile-app" / "android" / "app" / "src" / "main" / "res"


def draw_camlink_mark(size: int = 1024, with_background: bool = True) -> Image.Image:
    """Draws the CamLink camera + live signal mark at high resolution."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    if with_background:
        pad = int(size * 0.04)
        radius = int(size * 0.22)
        d.rounded_rectangle(
            [pad, pad, size - pad, size - pad],
            radius=radius,
            fill=(15, 23, 42, 255),  # #0F172A
            outline=(56, 189, 248, 120),  # subtle #38BDF8 rim
            width=max(2, int(size * 0.015)),
        )

    cx, cy = size // 2, int(size * 0.52)

    # Outer camera body
    body_w = int(size * 0.58)
    body_h = int(size * 0.42)
    bx0 = cx - body_w // 2
    by0 = cy - body_h // 2
    bx1 = cx + body_w // 2
    by1 = cy + body_h // 2
    body_r = int(size * 0.09)

    d.rounded_rectangle(
        [bx0, by0, bx1, by1],
        radius=body_r,
        fill=(30, 41, 59, 255),  # #1E293B
        outline=(56, 189, 248, 255),  # #38BDF8
        width=max(3, int(size * 0.032)),
    )

    # Top camera viewfinder hump
    hump_w_top = int(size * 0.18)
    hump_w_bot = int(size * 0.28)
    hump_h = int(size * 0.07)
    d.polygon(
        [
            (cx - hump_w_bot // 2, by0 + int(size * 0.005)),
            (cx - hump_w_top // 2, by0 - hump_h),
            (cx + hump_w_top // 2, by0 - hump_h),
            (cx + hump_w_bot // 2, by0 + int(size * 0.005)),
        ],
        fill=(56, 189, 248, 255),
    )

    # Outer lens ring
    lens_r = int(size * 0.145)
    d.ellipse(
        [cx - lens_r, cy - lens_r, cx + lens_r, cy + lens_r],
        fill=(2, 6, 23, 255),
        outline=(56, 189, 248, 255),
        width=max(3, int(size * 0.028)),
    )

    # Inner glass ring
    inner_r = int(size * 0.082)
    d.ellipse(
        [cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r],
        fill=(14, 116, 144, 255),
        outline=(125, 211, 252, 220),
        width=max(2, int(size * 0.014)),
    )

    # Specular glint on lens
    glint_r = int(size * 0.026)
    gx = cx - int(size * 0.036)
    gy = cy - int(size * 0.036)
    d.ellipse(
        [gx - glint_r, gy - glint_r, gx + glint_r, gy + glint_r],
        fill=(224, 242, 254, 230),
    )

    # Live green status LED on top-right of camera body
    led_r = int(size * 0.026)
    lx = bx1 - int(size * 0.075)
    ly = by0 + int(size * 0.075)
    d.ellipse(
        [lx - led_r, ly - led_r, lx + led_r, ly + led_r],
        fill=(34, 197, 94, 255),  # #22C55E
    )

    # Wireless / audio signal arcs at top-right
    arc_cx = cx + int(size * 0.15)
    arc_cy = by0 - int(size * 0.04)
    for mult, col in (
        (0.11, (34, 197, 94, 255)),
        (0.18, (56, 189, 248, 230)),
    ):
        ar = int(size * mult)
        d.arc(
            [arc_cx - ar, arc_cy - ar, arc_cx + ar, arc_cy + ar],
            start=285,
            end=355,
            fill=col,
            width=max(2, int(size * 0.024)),
        )

    return img


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    master = draw_camlink_mark(1024, with_background=True)

    # 1. Master 512x512 PNG & multi-size Windows .ico
    png_512 = master.resize((512, 512), Image.Resampling.LANCZOS)
    png_512.save(ASSETS_DIR / "camlink_icon.png")

    ico_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    master.save(ASSETS_DIR / "camlink.ico", format="ICO", sizes=ico_sizes)

    # 2. Android legacy mipmap icons
    mipmap_sizes = {
        "mipmap-mdpi": 48,
        "mipmap-hdpi": 72,
        "mipmap-xhdpi": 96,
        "mipmap-xxhdpi": 144,
        "mipmap-xxxhdpi": 192,
    }
    for folder, px in mipmap_sizes.items():
        out_dir = RES_DIR / folder
        out_dir.mkdir(parents=True, exist_ok=True)
        master.resize((px, px), Image.Resampling.LANCZOS).save(out_dir / "ic_launcher.png")

    # 3. Android adaptive icon foreground (432x432 with safe-zone padding)
    fg_canvas = Image.new("RGBA", (432, 432), (0, 0, 0, 0))
    mark_only = draw_camlink_mark(1024, with_background=False).resize((290, 290), Image.Resampling.LANCZOS)
    offset = (432 - 290) // 2
    fg_canvas.paste(mark_only, (offset, offset), mark_only)

    drawable_dir = RES_DIR / "drawable"
    drawable_dir.mkdir(parents=True, exist_ok=True)
    fg_canvas.save(drawable_dir / "ic_launcher_foreground.png")

    anydpi_dir = RES_DIR / "mipmap-anydpi-v26"
    anydpi_dir.mkdir(parents=True, exist_ok=True)
    (anydpi_dir / "ic_launcher.xml").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
        '    <background android:drawable="@color/ic_launcher_background" />\n'
        '    <foreground android:drawable="@drawable/ic_launcher_foreground" />\n'
        '</adaptive-icon>\n',
        encoding="utf-8",
    )

    values_dir = RES_DIR / "values"
    values_dir.mkdir(parents=True, exist_ok=True)
    (values_dir / "colors.xml").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources>\n'
        '    <color name="ic_launcher_background">#0F172A</color>\n'
        '</resources>\n',
        encoding="utf-8",
    )

    print("Generated CamLink icon assets successfully.")


if __name__ == "__main__":
    main()
