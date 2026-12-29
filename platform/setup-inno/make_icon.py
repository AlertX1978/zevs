"""
Draws zevs.ico and wizard.png, the lightning bolt of platform/web/src/app/icon.svg, for the setup file. Needs
Pillow; run it only when the logo changes: python platform/setup-inno/make_icon.py
SPDX-License-Identifier: AGPL-3.0-only
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
# the shapes of icon.svg, on its 40 x 40 field
BOLT = [(23.5, 6), (10.5, 22.5), (18.5, 22.5), (15.5, 34), (29.5, 16.5), (21.5, 16.5)]
SHINE = [(22.4, 11.2), (16.2, 19.6), (20.4, 19.6)]


def draw(size: int) -> Image.Image:
    scale = size * 8 / 40  # drawn large and scaled down, for smooth edges
    picture = Image.new("RGBA", (size * 8, size * 8), (0, 0, 0, 0))
    pen = ImageDraw.Draw(picture)

    def at(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [(x * scale, y * scale) for x, y in points]

    box = [0.5 * scale, 0.5 * scale, 39.5 * scale, 39.5 * scale]
    pen.rounded_rectangle(
        box, radius=9 * scale, fill="#12161c", outline="#2e3743", width=int(scale)
    )
    pen.polygon(at(BOLT), fill="#f7a823")
    pen.line(at([*BOLT, BOLT[0]]), fill="#f7a823", width=int(1.2 * scale), joint="curve")
    pen.polygon(at(SHINE), fill="#ffc45c")
    return picture.resize((size, size), Image.Resampling.LANCZOS)


def draw_side(width: int = 404, height: int = 772) -> Image.Image:
    """The tall picture of the last wizard page (twice 202 x 386, the size at 100 %)."""
    picture = Image.new("RGB", (width * 4, height * 4), "#12161c")
    pen = ImageDraw.Draw(picture)
    scale = width * 4 * 0.028  # the bolt, 19 x 28 units, on about half of the width

    def at(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [(width * 2 + (x - 20) * scale, height * 2 + (y - 20) * scale) for x, y in points]

    pen.polygon(at(BOLT), fill="#f7a823")
    pen.line(at([*BOLT, *BOLT[:2]]), fill="#f7a823", width=int(1.2 * scale), joint="curve")
    pen.polygon(at(SHINE), fill="#ffc45c")
    return picture.resize((width, height), Image.Resampling.LANCZOS)


def main() -> None:
    draw_side().save(Path(__file__).with_name("wizard.png"), optimize=True)
    images = [draw(size) for size in SIZES]
    target = Path(__file__).with_name("zevs.ico")
    images[-1].save(target, sizes=[(s, s) for s in SIZES], append_images=images[:-1])


if __name__ == "__main__":
    main()
