"""Generate TAP Fare web and Android icons from the supplied logo. Requires Pillow."""
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "branding" / "tapfare-logo-source.png"
STATIC = ROOT / "app" / "static"
RES = ROOT / "android" / "app" / "src" / "main" / "res"
RESAMPLE = Image.Resampling.LANCZOS

source = Image.open(SOURCE).convert("RGBA")
# The supplied image has a transparent margin around the green tile.
tile = source.crop((200, 200, 1848, 1848))
alpha = tile.getchannel("A").point(lambda value: 0 if value < 12 else value)
tile.putalpha(alpha)

STATIC.mkdir(parents=True, exist_ok=True)
for size in (192, 512):
    tile.resize((size, size), RESAMPLE).save(STATIC / f"icon-{size}.png")
tile.resize((256, 256), RESAMPLE).save(
    STATIC / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
)

# Isolate the light bus and contactless mark for adaptive and maskable icons.
mark_alpha = Image.new("L", tile.size)
mark_alpha.putdata([
    round(max(0, min(1, (red - 70) / 150)) * opacity)
    for red, green, blue, opacity in tile.getdata()
])
mark_alpha = mark_alpha.point(lambda value: 0 if value < 12 else value)
mark = Image.new("RGBA", tile.size, (245, 255, 249, 0))
mark.putalpha(mark_alpha)
mark = mark.crop(mark_alpha.getbbox())

def placed_mark(size: int, fraction: float) -> Image.Image:
    height = round(size * fraction)
    width = round(mark.width * height / mark.height)
    return mark.resize((width, height), RESAMPLE)

def center(canvas: Image.Image, artwork: Image.Image) -> None:
    canvas.alpha_composite(artwork, ((canvas.width - artwork.width) // 2, (canvas.height - artwork.height) // 2))

maskable = Image.new("RGBA", (512, 512))
top = source.getpixel((1024, 260))[:3]
bottom = source.getpixel((1024, 1780))[:3]
for y in range(512):
    blend = y / 511
    color = tuple(round(a * (1 - blend) + b * blend) for a, b in zip(top, bottom))
    maskable.paste((*color, 255), (0, y, 512, y + 1))
center(maskable, placed_mark(512, 0.70))
maskable.save(STATIC / "icon-maskable-512.png")

for density, size in {"mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}.items():
    directory = RES / f"mipmap-{density}"
    directory.mkdir(parents=True, exist_ok=True)
    maskable.resize((size, size), RESAMPLE).save(directory / "ic_launcher.png")

foreground = Image.new("RGBA", (432, 432))
center(foreground, placed_mark(432, 0.57))
directory = RES / "drawable-nodpi"
directory.mkdir(parents=True, exist_ok=True)
foreground.save(directory / "ic_launcher_foreground.png")
(RES / "values" / "icon_colors.xml").write_text(
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<resources><color name="tap_icon_background">#0BA67B</color></resources>\n',
    encoding="utf-8",
)
