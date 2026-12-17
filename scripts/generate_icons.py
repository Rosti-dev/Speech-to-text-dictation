from pathlib import Path
from PIL import Image, ImageDraw

SIZE = 64
MARGIN = 4

icons = {
    "icon_idle.png": (128, 128, 128, 255),
    "icon_listening.png": (0, 200, 0, 255),
    "icon_processing.png": (255, 165, 0, 255),
    "icon_error.png": (220, 40, 40, 255),
}

output_dir = Path(__file__).parent.parent / "assets"

for filename, color in icons.items():
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([MARGIN, MARGIN, SIZE - MARGIN - 1, SIZE - MARGIN - 1], fill=color)
    img.save(str(output_dir / filename))

print("All 4 tray icons generated successfully.")
