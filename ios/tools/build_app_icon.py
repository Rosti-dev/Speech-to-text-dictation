#!/usr/bin/env python3
"""Build the opaque full-bleed 1024x1024 iOS app icon for VoxNote.

Renders the same artwork as scripts/build_srs_icon.py (deep navy tile,
luminous white microphone capsule, teal sound-wave arcs) directly at
1024x1024 on an opaque RGB background with no transparent rounded corners,
as required by the iOS asset catalog.

Run from the repository root with a Python that has Pillow installed:
    venv\\Scripts\\python.exe ios\\tools\\build_app_icon.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ICON_SIZE = 1024
BASE_SIZE = 512
SCALE = ICON_SIZE / BASE_SIZE

# Layout constants mirrored from scripts/build_srs_icon.py (512 coordinates).
BG_TOP = (28, 38, 78)            # #1C264E
BG_BOTTOM = (8, 12, 26)          # #080C1A
RIM_HIGHLIGHT = (94, 234, 212)   # #5EEAD4
CORNER_RADIUS = 112              # only used for the rim-light span

CAP_X0, CAP_Y0 = 188, 138
CAP_X1, CAP_Y1 = 324, 348
CAP_RADIUS = 68
CAP_FILL_TOP = (250, 252, 255)
CAP_FILL_BOTTOM = (200, 212, 232)
CAP_SHADOW = (170, 184, 206)

STEM_TOP_Y = 360
STEM_BOTTOM_Y = 412
STEM_WIDTH = 12
BASE_WIDTH = 96
BASE_HEIGHT = 14
STEM_COLOR = (220, 228, 244)

WAVE_INNER_R = 96
WAVE_OUTER_R = 138
WAVE_COLOR = (94, 234, 212)
WAVE_INNER_WIDTH = 16
WAVE_OUTER_WIDTH = 14

LED_COLOR = (94, 234, 212)

OUTPUT_PATH = (
    Path(__file__).resolve().parent.parent
    / "VoxNote"
    / "Resources"
    / "Assets.xcassets"
    / "AppIcon.appiconset"
    / "AppIcon-1024.png"
)


def s(value: float) -> int:
    """Scale a 512-space coordinate or length to the 1024 icon."""
    return int(round(value * SCALE))


def linear_gradient(width: int, height: int, top: tuple[int, int, int],
                    bottom: tuple[int, int, int]) -> Image.Image:
    """Return an RGB vertical gradient image (top -> bottom)."""
    grad = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(grad)
    for y in range(height):
        t = y / max(1, height - 1)
        color = tuple(
            int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)
        )
        draw.line([(0, y), (width - 1, y)], fill=color)
    return grad


def build_icon(size: int = ICON_SIZE) -> Image.Image:
    """Compose the full-bleed opaque app icon artwork."""
    if size != ICON_SIZE:
        raise ValueError("build_icon only supports the 1024x1024 icon")
    canvas = linear_gradient(size, size, BG_TOP, BG_BOTTOM).convert("RGBA")

    # --- Top rim light (soft teal highlight near the top edge) --------------
    rim = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rim_draw = ImageDraw.Draw(rim)
    rim_draw.line(
        [
            (s(CORNER_RADIUS * 0.55), s(6)),
            (size - s(CORNER_RADIUS * 0.55) - 1, s(6)),
        ],
        fill=RIM_HIGHLIGHT + (200,),
        width=s(4),
    )
    rim = rim.filter(ImageFilter.GaussianBlur(radius=14 * SCALE))
    canvas.alpha_composite(rim)

    # --- Microphone capsule body with vertical gradient ---------------------
    cap_x0, cap_y0 = s(CAP_X0), s(CAP_Y0)
    cap_w = s(CAP_X1 - CAP_X0)
    cap_h = s(CAP_Y1 - CAP_Y0)
    cap_radius = s(CAP_RADIUS)
    cap_rgb = linear_gradient(cap_w, cap_h, CAP_FILL_TOP, CAP_FILL_BOTTOM)
    cap = cap_rgb.convert("RGBA")
    cap_mask = Image.new("L", (cap_w, cap_h), 0)
    ImageDraw.Draw(cap_mask).rounded_rectangle(
        (0, 0, cap_w - 1, cap_h - 1), radius=cap_radius, fill=255
    )
    canvas.paste(cap, (cap_x0, cap_y0), cap_mask)

    # --- Subtle bottom shadow inside the capsule ----------------------------
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (cap_x0, cap_y0, cap_x0 + cap_w - 1, cap_y0 + cap_h - 1),
        radius=cap_radius,
        outline=CAP_SHADOW + (110,),
        width=s(3),
    )
    canvas.alpha_composite(shadow)

    # --- Grille lines (horizontal slits on the capsule) ---------------------
    grille = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    grille_draw = ImageDraw.Draw(grille)
    gx0 = s(CAP_X0 + 28)
    gx1 = s(CAP_X1 - 28) - 1
    for offset in (70, 108, 146):
        cy = s(CAP_Y0 + offset)
        grille_draw.rounded_rectangle(
            (gx0, cy, gx1, cy + s(6)),
            radius=s(3),
            fill=(150, 165, 188, 130),
        )
    canvas.alpha_composite(grille)

    # --- Top highlight stripe on the capsule ("glass" sheen) ---------------
    sheen = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    sheen_draw = ImageDraw.Draw(sheen)
    sheen_x0 = s(CAP_X0 + 12)
    sheen_y0 = s(CAP_Y0 + 10)
    sheen_w = s((CAP_X1 - 12) - (CAP_X0 + 12))
    sheen_h = s((CAP_Y0 + 38) - (CAP_Y0 + 10))
    sheen_draw.rounded_rectangle(
        (sheen_x0, sheen_y0, sheen_x0 + sheen_w - 1, sheen_y0 + sheen_h),
        radius=s(14),
        fill=(255, 255, 255, 175),
    )
    sheen = sheen.filter(ImageFilter.GaussianBlur(radius=4 * SCALE))
    canvas.alpha_composite(sheen)

    # --- Microphone stem ----------------------------------------------------
    stem = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    stem_draw = ImageDraw.Draw(stem)
    stem_cx = s((CAP_X0 + CAP_X1) // 2)
    stem_half_w = s(STEM_WIDTH) // 2
    stem_y0 = s(STEM_TOP_Y)
    stem_y1 = s(STEM_BOTTOM_Y)
    stem_draw.rounded_rectangle(
        (stem_cx - stem_half_w, stem_y0, stem_cx + stem_half_w - 1, stem_y1),
        radius=stem_half_w,
        fill=STEM_COLOR,
    )
    canvas.alpha_composite(stem)

    # --- Microphone base ----------------------------------------------------
    base = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    base_draw = ImageDraw.Draw(base)
    base_half_w = s(BASE_WIDTH) // 2
    base_y0 = s(STEM_BOTTOM_Y - 2)
    base_y1 = base_y0 + s(BASE_HEIGHT) - 1
    base_draw.rounded_rectangle(
        (stem_cx - base_half_w, base_y0, stem_cx + base_half_w - 1, base_y1),
        radius=s(BASE_HEIGHT // 2),
        fill=STEM_COLOR,
    )
    canvas.alpha_composite(base)

    # --- Sound-wave arcs (right side of the mic) ----------------------------
    waves = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    waves_draw = ImageDraw.Draw(waves)
    wave_cx, wave_cy = s(CAP_X1 - 6), s((CAP_Y0 + CAP_Y1) // 2)
    for radius, width, alpha in (
        (WAVE_INNER_R, WAVE_INNER_WIDTH, 235),
        (WAVE_OUTER_R, WAVE_OUTER_WIDTH, 165),
    ):
        r = s(radius)
        bbox = (wave_cx - r, wave_cy - r, wave_cx + r, wave_cy + r)
        waves_draw.arc(
            bbox, start=-55, end=55, fill=WAVE_COLOR + (alpha,), width=s(width)
        )
    waves = waves.filter(ImageFilter.GaussianBlur(radius=0.6 * SCALE))
    canvas.alpha_composite(waves)

    # --- Status LED at the top of the capsule -------------------------------
    led = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    led_draw = ImageDraw.Draw(led)
    led_cx, led_cy = s((CAP_X0 + CAP_X1) // 2), s(CAP_Y0 + 18)
    led_r = s(6)
    led_draw.ellipse(
        (led_cx - led_r, led_cy - led_r, led_cx + led_r, led_cy + led_r),
        fill=LED_COLOR + (255,),
    )
    led = led.filter(ImageFilter.GaussianBlur(radius=0.8 * SCALE))
    canvas.alpha_composite(led)

    # Opaque RGB (no alpha channel), full-bleed background.
    return canvas.convert("RGB")


def main() -> None:
    icon = build_icon(ICON_SIZE)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    icon.save(OUTPUT_PATH, format="PNG", optimize=True)
    print(
        f"[build_app_icon] wrote {OUTPUT_PATH} "
        f"({icon.size[0]}x{icon.size[1]}, mode={icon.mode}, "
        f"{OUTPUT_PATH.stat().st_size} bytes)"
    )


if __name__ == "__main__":
    main()
