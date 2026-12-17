"""Draw ris_launcher.ico: the desktop icon of the "<RIS>（Mammo Soon）" private-JRE launcher.

Same family as mammo_soon.ico (rounded square, two white ellipses) but blue and labelled RIS,
so it is not mistaken for the Mammo Soon app itself. Run: python make_ris_launcher_icon.py
"""

from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "ris_launcher.ico")
TOP, BOTTOM = (14, 116, 196), (8, 70, 128)
SIZES = (16, 24, 32, 48, 64, 128, 256)
FONT = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "segoeuib.ttf")


def _font(px: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT, px)


def draw(size: int) -> Image.Image:
    s = 4  # supersample, then downscale for smooth edges
    n = size * s
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    grad = Image.new("RGBA", (n, n))
    gd = ImageDraw.Draw(grad)
    for y in range(n):
        t = y / max(1, n - 1)
        gd.line([(0, y), (n, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip(TOP, BOTTOM)) + (255,))
    mask = Image.new("L", (n, n), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, n - 1, n - 1], radius=round(n * 0.22), fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)
    white = (255, 255, 255, 255)

    if size <= 24:
        # Too small for the ellipses: a bold R reads best.
        f = _font(round(n * 0.78))
        box = d.textbbox((0, 0), "R", font=f)
        d.text(((n - (box[2] - box[0])) / 2 - box[0], (n - (box[3] - box[1])) / 2 - box[1]), "R", font=f, fill=white)
    else:
        # Two ellipses (Mammo Soon) above a bold RIS.
        w = max(2, round(n * 0.03))
        ew, eh, top = n * 0.24, n * 0.30, n * 0.11
        for cx in (n * 0.5 - ew * 0.44, n * 0.5 + ew * 0.44):
            d.ellipse([cx - ew / 2, top, cx + ew / 2, top + eh], outline=white, width=w)
        f = _font(round(n * 0.40))
        box = d.textbbox((0, 0), "RIS", font=f)
        tw, th = box[2] - box[0], box[3] - box[1]
        d.text(((n - tw) / 2 - box[0], n * 0.47 - box[1] + (n * 0.40 - th) / 2), "RIS", font=f, fill=white)
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    frames = [draw(sz) for sz in SIZES]
    frames[-1].save(OUT, format="ICO", sizes=[(sz, sz) for sz in SIZES], append_images=frames[:-1])
    print(OUT)


if __name__ == "__main__":
    main()
