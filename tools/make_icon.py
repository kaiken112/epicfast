"""Generate the app icon (static/icon.png + epicfast.ico). Run once; the results are committed."""
import os

from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "epicfast", "gui", "static")
BG, FG, FG2 = (22, 28, 30, 255), (29, 232, 245, 255), (12, 227, 150, 255)


def draw(size: int) -> Image.Image:
    k = 8
    S = size * k
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.22), fill=BG)
    w = int(S * 0.085)

    def line(pts, col):
        d.line([(x * S, y * S) for x, y in pts], fill=col, width=w, joint="curve")
        for x, y in (pts[0], pts[-1]):
            r = w / 2
            d.ellipse([x * S - r, y * S - r, x * S + r, y * S + r], fill=col)

    line([(0.22, 0.70), (0.42, 0.46), (0.56, 0.60), (0.80, 0.28)], FG)      # the speed trace
    line([(0.22, 0.82), (0.50, 0.82)], FG2)                                  # baseline
    return im.resize((size, size), Image.LANCZOS)


os.makedirs(OUT, exist_ok=True)
draw(256).save(os.path.join(OUT, "icon.png"))
sizes = [16, 24, 32, 48, 64, 128, 256]
draw(256).save(os.path.join(OUT, "epicfast.ico"), sizes=[(s, s) for s in sizes])
print("wrote", OUT)
