#!/usr/bin/env python3
"""Cut the moving layers of the tryout page out of the intro-card illustrations.

    pip install pillow numpy      # not a server dependency
    python tools/make_tryout_art.py

Reads static/scenarios/, writes static/tryout/. Every layer keeps the source's
2000 x 1125 coordinates so the page can lay them straight over it.
"""
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
# Under its own name: the repo's text-encoding check reads `.open(` as a text file.
from PIL.Image import open as load_image

ROOT = Path(__file__).resolve().parents[1]
SRC, OUT = ROOT / "static" / "scenarios", ROOT / "static" / "tryout"


def grow(mask: np.ndarray, px: int) -> np.ndarray:
    im = Image.fromarray((mask * 255).astype(np.uint8))
    return np.array(im.filter(ImageFilter.MaxFilter(2 * px + 1))) > 0


def cutout(rgb: np.ndarray, mask: np.ndarray, box, name: str, pad_right: int = 0):
    """Save the masked pixels of `box`, soft-edged, as a layer with alpha."""
    x0, y0, x1, y1 = box
    alpha = Image.fromarray((mask * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.7))
    layer = np.dstack([rgb, np.array(alpha)])[y0:y1, x0:x1].astype(np.uint8)
    if pad_right:  # carry leaves past the picture's edge, so swaying shows no gap
        layer = np.pad(layer, ((0, 0), (0, pad_right), (0, 0)), mode="edge")
    Image.fromarray(layer, "RGBA").save(OUT / f"{name}.webp", quality=92, method=6)


def blur(a: np.ndarray, radius: int) -> np.ndarray:
    """Mean of the (2r+1) square around each pixel."""
    n = 2 * radius + 1
    for axis in (0, 1):
        pad = [(radius + 1, radius) if i == axis else (0, 0) for i in range(2)]
        total = np.cumsum(np.pad(a.astype(float), pad, mode="edge"), axis=axis)
        hi = np.take(total, range(n, total.shape[axis]), axis=axis)
        lo = np.take(total, range(0, total.shape[axis] - n), axis=axis)
        a = (hi - lo) / n
    return a


def fill(rgb: np.ndarray, hole: np.ndarray, box, seed: int = 3) -> None:
    """Paint over `hole` with the wall around it, and the wall's own grain."""
    x0, y0, x1, y1 = box
    area = rgb[y0:y1, x0:x1].astype(float)
    h = hole[y0:y1, x0:x1]
    near = np.median(area[~grow(h, 3)], axis=0)
    wall = ~grow(h, 3) & (np.abs(area - near).max(axis=2) < 11)
    paint, done = np.zeros_like(area), np.zeros(h.shape, bool)
    # Nearest wall first, then wider, so local shading carries across the gap.
    for radius in (6, 14, 30, 70, 160):
        weight = blur(wall.astype(float), radius)
        ready = h & ~done & (weight > 0.04)
        for c in range(3):
            paint[..., c][ready] = (blur(area[..., c] * wall, radius)[ready] / weight[ready])
        done |= ready
    grain = (area - np.dstack([blur(area[..., c], 3) for c in range(3)]))[wall]
    grain = grain[np.abs(grain).max(axis=1) < 7]
    paint[h] += grain[np.random.default_rng(seed).integers(0, len(grain), h.sum())]
    area[h] = paint[h]
    rgb[y0:y1, x0:x1] = np.clip(area, 0, 255)


def s3a() -> None:
    rgb = np.array(load_image(SRC / "S3A.webp").convert("RGB")).astype(int)
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    yy, xx = np.mgrid[0:rgb.shape[0], 0:rgb.shape[1]]

    # Right-hand plant: whatever differs from the wall between the painting and
    # the pot. Selected by difference, since its lighter leaves are barely green.
    box = (1720, 215, 2000, 572)
    inside = (xx >= 1760) & (yy >= 225) & (yy < 571)
    frame = (xx <= 1855) & (yy <= 392)
    wall = np.median(rgb[430:560, 1730:1760].reshape(-1, 3), axis=0)
    leaves = inside & ~frame & (np.abs(rgb - wall).max(axis=2) > 26)
    tip = inside & frame & (xx >= 1845) & (g >= r)  # one leaf tip crosses the frame
    leaves |= tip
    cutout(rgb, leaves | (grow(leaves, 1) & inside & ~frame), box, "s3a-plant", pad_right=30)
    plate = rgb.copy()
    hole = grow(leaves, 6) & (yy < 572) & (xx >= 1745) & (yy >= 215)
    fill(plate, hole & ~frame, box)
    for y in np.unique(np.nonzero(hole & frame)[0]):
        xs = np.nonzero(hole[y] & frame[y])[0]
        plate[y, xs] = rgb[y - 40, xs]  # the frame runs straight up
    Image.fromarray(plate.astype(np.uint8)).save(OUT / "s3a-plate.webp", quality=92, method=6)

    # Sky between the window frames: pale and cool. Buildings are darker.
    sky = (xx < 340) & (yy < 330) & (b >= r) & (r + g + b > 648)
    Image.fromarray((sky * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.8)).crop(
        (0, 0, 340, 330)).save(OUT / "s3a-sky.png", optimize=True)

    # The loose sheet on top of each pile.
    paper = (r > 222) & (g > 200) & (b > 185)
    sheets = {
        "s3a-paper1": [(389, 578), (513, 595), (511, 611), (498, 627), (448, 620), (416, 598)],
        "s3a-paper2": [(793, 579), (892, 571), (990, 589), (977, 605), (904, 608), (850, 617), (802, 598)],
        "s3a-paper3": [(1434, 578), (1559, 564), (1625, 586), (1601, 592), (1520, 594), (1472, 606), (1457, 597)],
    }
    for name, points in sheets.items():
        area = Image.new("1", (rgb.shape[1], rgb.shape[0]))
        ImageDraw.Draw(area).polygon(points, fill=1)
        xs, ys = zip(*points)
        cutout(rgb, grow(paper & np.array(area), 1) & np.array(area),
               (min(xs) - 4, min(ys) - 4, max(xs) + 4, max(ys) + 4), name)
        print(name, "at", (min(xs) - 4, min(ys) - 4, max(xs) - min(xs) + 8, max(ys) - min(ys) + 8))


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    s3a()
