"""
Build a polished multi-resolution application icon for SpeechRecognitionSystem.

Design direction: "editorial glassmorphic" -- a deep navy rounded-square tile
with a luminous white microphone capsule and teal sound-wave arcs.

The output is a Windows .ico containing 7 standard sizes (16, 24, 32, 48, 64,
128, 256 px) as 32-bit PNG entries, single image per size, no animation.

Run from the project root with the project's venv:
    venv\\Scripts\\\\python.exe scripts\\build_srs_icon.py
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

# ---------------------------------------------------------------------------
# Layout constants (all in master 512x512 coordinates).
# ---------------------------------------------------------------------------
SIZE = 512
CORNER_RADIUS = 112  # ~22% of tile -- modern app-icon corner radius (iOS / Win11)

# Background gradient stops (vertical, top -> bottom).
BG_TOP = (28, 38, 78)        # #1C264E  -- cool deep navy
BG_BOTTOM = (8, 12, 26)      # #080C1A  -- near-black with blue undertone

# Subtle inner highlight on the top edge (the "rim light" of glass tiles).
RIM_HIGHLIGHT = (94, 234, 212)  # #5EEAD4  -- teal accent

# Microphone capsule.
CAP_X0, CAP_Y0 = 188, 138
CAP_X1, CAP_Y1 = 324, 348
CAP_RADIUS = 68  # full pill rounding
CAP_FILL_TOP = (250, 252, 255)     # #FAFCFF
CAP_FILL_BOTTOM = (200, 212, 232)  # #C8D4E8  (subtle vertical gradient)
CAP_SHADOW = (170, 184, 206)       # underside shadow line

# Microphone stand.
STEM_TOP_Y = 360
STEM_BOTTOM_Y = 412
STEM_WIDTH = 12
BASE_WIDTH = 96
BASE_HEIGHT = 14
STEM_COLOR = (220, 228, 244)  # #DCE4F4

# Sound-wave arcs to the right of the mic capsule.
WAVE_INNER_R = 96
WAVE_OUTER_R = 138
WAVE_COLOR = (94, 234, 212)  # teal
WAVE_INNER_WIDTH = 16
WAVE_OUTER_WIDTH = 14

# Status LED dot at the very top of the mic capsule.
LED_COLOR = (94, 234, 212)  # teal

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "assets"
ICO_PATH = OUTPUT_DIR / "srs.ico"
MASTER_PNG_PATH = OUTPUT_DIR / "srs_icon_master.png"
SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]


# ---------------------------------------------------------------------------
# Drawing helpers.
# ---------------------------------------------------------------------------
def linear_gradient(width: int, height: int, top: tuple[int, int, int],
                    bottom: tuple[int, int, int]) -> np.ndarray:
    """Return an H x W x 3 uint8 array with a vertical color gradient."""
    t = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    top_arr = np.array(top, dtype=np.float32)
    bot_arr = np.array(bottom, dtype=np.float32)
    grad = top_arr + (bot_arr - top_arr) * t  # H x 3
    grad = np.broadcast_to(grad[:, None, :], (height, width, 3)).copy()
    return np.clip(grad, 0, 255).astype(np.uint8)


def rounded_mask(size: int, radius: int) -> Image.Image:
    """Return an L-mode image filled where a rounded square of the given radius is opaque."""
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1),
                                            radius=radius, fill=255)
    return mask


def build_master() -> Image.Image:
    """Compose the full 512x512 RGBA master artwork."""
    # --- Background tile -----------------------------------------------------
    bg_rgb = linear_gradient(SIZE, SIZE, BG_TOP, BG_BOTTOM)
    bg = Image.fromarray(bg_rgb).convert("RGBA")
    mask = rounded_mask(SIZE, CORNER_RADIUS)
    canvas = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    canvas.paste(bg, (0, 0), mask)

    # --- Top rim light: a soft teal highlight hugging the upper inner edge.
    # Drawn as a thick soft-edged line near the top, then masked by the tile.
    rim = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    rim_draw = ImageDraw.Draw(rim)
    rim_draw.line(
        [(CORNER_RADIUS * 0.55, 6), (SIZE - CORNER_RADIUS * 0.55, 6)],
        fill=RIM_HIGHLIGHT + (200,),
        width=4,
    )
    rim = rim.filter(ImageFilter.GaussianBlur(radius=14))
    canvas.alpha_composite(rim)

    # --- Microphone capsule body with vertical gradient ----------------------
    cap_w = CAP_X1 - CAP_X0
    cap_h = CAP_Y1 - CAP_Y0
    cap_rgb = linear_gradient(cap_w, cap_h, CAP_FILL_TOP, CAP_FILL_BOTTOM)
    cap = Image.fromarray(cap_rgb).convert("RGBA")
    cap_mask = Image.new("L", (cap_w, cap_h), 0)
    ImageDraw.Draw(cap_mask).rounded_rectangle(
        (0, 0, cap_w - 1, cap_h - 1),
        radius=CAP_RADIUS, fill=255,
    )
    canvas.paste(cap, (CAP_X0, CAP_Y0), cap_mask)

    # --- Subtle bottom shadow inside the capsule (rounded rect outline).
    shadow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow)
    shadow_draw.rounded_rectangle(
        (CAP_X0, CAP_Y0, CAP_X1 - 1, CAP_Y1 - 1),
        radius=CAP_RADIUS, outline=CAP_SHADOW + (110,), width=3,
    )
    canvas.alpha_composite(shadow)

    # --- Grille lines (horizontal slits on the capsule) -----------------------
    grille = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    grille_draw = ImageDraw.Draw(grille)
    grille_x0 = CAP_X0 + 28
    grille_x1 = CAP_X1 - 28
    for cy in (CAP_Y0 + 70, CAP_Y0 + 108, CAP_Y0 + 146):
        grille_draw.rounded_rectangle(
            (grille_x0, cy, grille_x1 - 1, cy + 6),
            radius=3, fill=(150, 165, 188, 130),
        )
    canvas.alpha_composite(grille)

    # --- Top highlight stripe on the capsule (the "glass" sheen) -------------
    sheen = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    sheen_draw = ImageDraw.Draw(sheen)
    sheen_draw.rounded_rectangle(
        (CAP_X0 + 12, CAP_Y0 + 10, CAP_X1 - 12 - 1, CAP_Y0 + 38),
        radius=14, fill=(255, 255, 255, 175),
    )
    sheen = sheen.filter(ImageFilter.GaussianBlur(radius=4))
    canvas.alpha_composite(sheen)

    # --- Microphone stem -----------------------------------------------------
    stem = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    stem_draw = ImageDraw.Draw(stem)
    stem_x_center = (CAP_X0 + CAP_X1) // 2
    stem_draw.rounded_rectangle(
        (stem_x_center - STEM_WIDTH // 2, STEM_TOP_Y,
         stem_x_center + STEM_WIDTH // 2 - 1, STEM_BOTTOM_Y),
        radius=STEM_WIDTH // 2, fill=STEM_COLOR,
    )
    canvas.alpha_composite(stem)

    # --- Microphone base -----------------------------------------------------
    base = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    base_draw = ImageDraw.Draw(base)
    base_draw.rounded_rectangle(
        (stem_x_center - BASE_WIDTH // 2, STEM_BOTTOM_Y - 2,
         stem_x_center + BASE_WIDTH // 2 - 1, STEM_BOTTOM_Y + BASE_HEIGHT - 3),
        radius=BASE_HEIGHT // 2, fill=STEM_COLOR,
    )
    canvas.alpha_composite(base)

    # --- Sound-wave arcs (right side of the mic) -----------------------------
    # Two concentric partial arcs opening to the right, thick strokes so they
    # survive downscaling.  Drawn on a separate layer and then blurred very
    # slightly to soften the inner edge.
    waves = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    waves_draw = ImageDraw.Draw(waves)
    wave_cx, wave_cy = CAP_X1 - 6, (CAP_Y0 + CAP_Y1) // 2
    for r, w, alpha in (
        (WAVE_INNER_R, WAVE_INNER_WIDTH, 235),
        (WAVE_OUTER_R, WAVE_OUTER_WIDTH, 165),
    ):
        # Arc spanning roughly -55deg to +55deg, opening to the right.
        bbox = (wave_cx - r, wave_cy - r, wave_cx + r, wave_cy + r)
        waves_draw.arc(bbox, start=-55, end=55,
                       fill=WAVE_COLOR + (alpha,), width=w)
    waves = waves.filter(ImageFilter.GaussianBlur(radius=0.6))
    canvas.alpha_composite(waves)

    # --- Status LED at the very top of the capsule ---------------------------
    led = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    led_draw = ImageDraw.Draw(led)
    led_cx, led_cy = (CAP_X0 + CAP_X1) // 2, CAP_Y0 + 18
    led_r = 6
    led_draw.ellipse(
        (led_cx - led_r, led_cy - led_r, led_cx + led_r, led_cy + led_r),
        fill=LED_COLOR + (255,),
    )
    led = led.filter(ImageFilter.GaussianBlur(radius=0.8))
    canvas.alpha_composite(led)

    return canvas


# ---------------------------------------------------------------------------
# ICO assembly.
# ---------------------------------------------------------------------------
def render_size(master: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Downscale the master to the requested size with LANCZOS resampling."""
    return master.resize(size, resample=Image.Resampling.LANCZOS)


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    master = build_master()

    # Persist a 512x512 master PNG for future regeneration / previewing.
    master.save(MASTER_PNG_PATH, format="PNG", optimize=True)
    print(f"[build_srs_icon] wrote master PNG -> {MASTER_PNG_PATH}")

    # Build the .ico with all 7 required sizes.  Pillow's ICO writer
    # downsamples the source image to every size listed in `sizes=`, so
    # passing the 512x512 master directly yields all 7 PNG-encoded entries
    # in a single .ico file.
    master.save(ICO_PATH, format="ICO", sizes=SIZES)
    print(f"[build_srs_icon] wrote ICO -> {ICO_PATH} "
          f"({ICO_PATH.stat().st_size} bytes, {len(SIZES)} sizes)")


if __name__ == "__main__":
    main()
