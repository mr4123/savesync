"""SaveSync icon artwork, drawn with Pillow (no image files to ship).

A rounded tile in the status colour with a white "sync" glyph: two arrows
chasing each other around a circle.
"""
from __future__ import annotations

import math

from PIL import Image, ImageDraw

STATUS_COLORS = {
    "ok": (26, 127, 55),        # everything up to date
    "pending": (11, 98, 196),   # something to upload/download
    "busy": (11, 98, 196),
    "conflict": (214, 120, 0),  # needs a decision
    "error": (198, 40, 40),     # can't reach server, etc.
    "idle": (96, 100, 108),     # not configured / no games
}


def draw_icon(status: str = "ok", size: int = 64) -> Image.Image:
    scale = 4                                   # draw big, then downsample for smooth edges
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    color = STATUS_COLORS.get(status, STATUS_COLORS["idle"])
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=s // 5, fill=color + (255,))

    cx = cy = s / 2
    r = s * 0.27
    w = max(2, int(s * 0.085))
    white = (255, 255, 255, 255)
    # two arcs with a gap at the top-right and bottom-left
    d.arc((cx - r, cy - r, cx + r, cy + r), start=200, end=330, fill=white, width=w)
    d.arc((cx - r, cy - r, cx + r, cy + r), start=20, end=150, fill=white, width=w)

    def arrow_head(angle_deg: float, clockwise: bool = True) -> None:
        a = math.radians(angle_deg)
        tip = (cx + r * math.cos(a), cy + r * math.sin(a))
        # tangent direction of travel
        t = a + (math.pi / 2 if clockwise else -math.pi / 2)
        head = s * 0.13
        back = (tip[0] - head * math.cos(t), tip[1] - head * math.sin(t))
        nx, ny = -math.sin(t), math.cos(t)
        half = head * 0.75
        pts = [
            (tip[0] + head * 0.55 * math.cos(t), tip[1] + head * 0.55 * math.sin(t)),
            (back[0] + nx * half, back[1] + ny * half),
            (back[0] - nx * half, back[1] - ny * half),
        ]
        d.polygon(pts, fill=white)

    arrow_head(330)
    arrow_head(150)

    if status in ("conflict", "error"):
        # small white badge with "!" in the bottom-right corner
        br = s * 0.2
        bx, by = s - br * 1.05, s - br * 1.05
        d.ellipse((bx - br, by - br, bx + br, by + br), fill=white)
        d.rectangle((bx - s * 0.022, by - br * 0.6, bx + s * 0.022, by + br * 0.15), fill=color + (255,))
        d.ellipse((bx - s * 0.03, by + br * 0.3, bx + s * 0.03, by + br * 0.3 + s * 0.06), fill=color + (255,))

    return img.resize((size, size), Image.LANCZOS)


def write_ico(path: str) -> None:
    """Multi-resolution .ico for the .exe (used by build.bat)."""
    sizes = [16, 24, 32, 48, 64, 128, 256]
    base = draw_icon("ok", 256)
    base.save(path, format="ICO", sizes=[(n, n) for n in sizes])


if __name__ == "__main__":
    import sys
    write_ico(sys.argv[1] if len(sys.argv) > 1 else "savesync.ico")
