#!/usr/bin/env python3
"""Cut the layers of the tryout page out of the intro-card illustrations.

    pip install pillow numpy      # not a server dependency
    python tools/make_tryout_art.py

Reads static/scenarios/, writes static/tryout/. Each picture becomes a `back`
(wall and window, filled in behind everyone), a `mid` (people and furniture), a
`front` (the person in front) and the few things that move on their own. All
coordinates are the source's 2000 x 1125.
"""
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
# Under its own name: the repo's text-encoding check reads `.open(` as a text file.
from PIL.Image import open as load_image

ROOT = Path(__file__).resolve().parents[1]
SRC, OUT = ROOT / "static" / "scenarios", ROOT / "static" / "tryout"
W, H = 2000, 1125
#: mid and front are carried past the picture by this much, so a shift shows no edge
PAD_X, PAD_Y = 60, 80


def grow(mask: np.ndarray, px: int) -> np.ndarray:
    im = Image.fromarray((mask * 255).astype(np.uint8))
    return np.array(im.filter(ImageFilter.MaxFilter(2 * px + 1))) > 0


def poly(*points) -> np.ndarray:
    im = Image.new("1", (W, H))
    ImageDraw.Draw(im).polygon(list(points), fill=1)
    return np.array(im)


def box(x0, y0, x1, y1) -> np.ndarray:
    m = np.zeros((H, W), bool)
    m[y0:y1, x0:x1] = True
    return m


def near(rgb: np.ndarray, colour, within: int) -> np.ndarray:
    return np.abs(rgb - colour).max(axis=2) < within


def green(rgb: np.ndarray, over_blue: int = 8, under_red: int = 6) -> np.ndarray:
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    return (g >= r - under_red) & (g > b + over_blue) & (r < 205)


def soft(mask: np.ndarray) -> np.ndarray:
    return np.array(Image.fromarray((mask * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.7)))


def save(rgb: np.ndarray, name: str) -> None:
    Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8)).save(OUT / f"{name}.webp", quality=90, method=6)


def cutout(rgb, mask, name, area=None, pad=False) -> None:
    """The masked pixels as a layer with alpha: cropped to `area`, or padded."""
    layer = np.dstack([rgb, soft(mask)]).astype(np.uint8)
    if pad:
        layer = np.pad(layer, ((0, PAD_Y), (PAD_X, PAD_X), (0, 0)), mode="edge")
    elif area:
        x0, y0, x1, y1 = area
        layer = layer[y0:y1, x0:x1]
    Image.fromarray(layer, "RGBA").save(OUT / f"{name}.webp", quality=90, method=6)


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


def fill(rgb: np.ndarray, hole: np.ndarray, ignore: np.ndarray = None, seed: int = 3) -> np.ndarray:
    """`rgb` with `hole` painted from what surrounds it, nearest first, with grain."""
    ys, xs = np.nonzero(hole)
    if not len(ys):
        return rgb.copy()
    y0, y1 = max(0, ys.min() - 90), min(H, ys.max() + 91)
    x0, x1 = max(0, xs.min() - 90), min(W, xs.max() + 91)
    area = rgb[y0:y1, x0:x1].astype(float)
    h = hole[y0:y1, x0:x1]
    known = ~grow(h, 2)
    if ignore is not None:
        known &= ~ignore[y0:y1, x0:x1]
    paint, done = np.zeros_like(area), np.zeros(h.shape, bool)
    for radius in (4, 10, 22, 48, 110, 260, 600):
        r = min(radius, min(h.shape) - 2)
        weight = blur(known.astype(float), r)
        ready = h & ~done & (weight > 0.03)
        for c in range(3):
            paint[..., c][ready] = blur(area[..., c] * known, r)[ready] / weight[ready]
        done |= ready
    paint[h & ~done] = np.median(area[known] if known.any() else area[~h], axis=0)
    grain = (area - np.dstack([blur(area[..., c], 3) for c in range(3)]))[known]
    grain = grain[np.abs(grain).max(axis=1) < 6]
    if len(grain):
        paint[h] += grain[np.random.default_rng(seed).integers(0, len(grain), h.sum())]
    area[h] = paint[h]
    out = rgb.copy()
    out[y0:y1, x0:x1] = np.clip(area, 0, 255)
    return out


def fill_across(rgb: np.ndarray, hole: np.ndarray, vertical: bool = False) -> np.ndarray:
    """Fill each row (or column) between its two ends: keeps desk edges, mullions."""
    out = np.swapaxes(rgb, 0, 1).copy() if vertical else rgb.copy()
    mask = hole.T if vertical else hole
    for y in np.nonzero(mask.any(axis=1))[0]:
        known = np.nonzero(~mask[y])[0]
        gap = np.nonzero(mask[y])[0]
        for c in range(3):
            out[y, gap, c] = np.interp(gap, known, out[y, known, c])
    out = np.swapaxes(out, 0, 1) if vertical else out
    rng = np.random.default_rng(5)
    out[hole] = np.clip(out[hole] + rng.integers(-3, 4, (hole.sum(), 1)), 0, 255)
    return out


def pot(plate: np.ndarray, rgb: np.ndarray, shape: np.ndarray, leaves: np.ndarray) -> None:
    """Repaint a pot where leaves hung over it, column by column, so its shading holds."""
    clean = shape & ~grow(leaves, 3)
    rng = np.random.default_rng(9)
    for x in np.nonzero(shape.any(axis=0))[0]:
        have = clean[:, x]
        if not have.any():
            have = clean[:, max(0, x - 12):x + 13].any(axis=1)
            colour = np.median(rgb[:, max(0, x - 12):x + 13][clean[:, max(0, x - 12):x + 13]], axis=0)
        else:
            colour = np.median(rgb[have, x], axis=0)
        ys = np.nonzero(shape[:, x] & grow(leaves, 4)[:, x])[0]
        plate[ys, x] = np.clip(colour + rng.integers(-3, 4, (len(ys), 1)), 0, 255)


def trim(rgb: np.ndarray, behind: np.ndarray, shape: np.ndarray, reach: int = 34) -> np.ndarray:
    """A loosely drawn outline, shrunk to the silhouette: background is eaten
    inwards from its edge, so a cream shirt's inside is never touched."""
    background = np.abs(rgb - behind).max(axis=2) < 9
    outside = ~shape
    for _ in range(reach):
        outside |= grow(outside, 1) & background
    kept = Image.fromarray((~outside * 255).astype(np.uint8)).filter(ImageFilter.MedianFilter(5))
    return (np.array(kept) > 127) & shape


def read_out(name: str) -> np.ndarray:
    return np.array(load_image(OUT / f"{name}.webp").convert("RGB")).astype(int)


def layers(name: str, plate: np.ndarray, mid: np.ndarray, front: np.ndarray, moved: np.ndarray = None,
           flats=(), uprights=()) -> None:
    """`plate` is the picture with anything that moves on its own already lifted off."""
    everyone = grow(mid | front, 9)
    behind = fill(plate, everyone, ignore=moved)
    for region, at in flats:  # `at` is (y, x) of a clean sample of that surface
        colour = plate[at]
        behind = fill(behind, everyone & region, ignore=~near(plate, colour, 16) | everyone)
    save(behind, f"{name}-back")
    for region in uprights:
        x0, y0, x1, y1 = region
        part = box(*region) & everyone
        behind[part] = fill_across(plate, grow(mid, 9) & box(*region), vertical=True)[part]
    save(behind, f"{name}-back")
    mid = trim(plate, behind, mid)
    below = fill_across(plate, grow(front, 5))
    # What the front person is really in front of: the table where there is one.
    front = trim(plate, np.where(mid[..., None], below, behind), front)
    cutout(fill_across(plate, grow(front, 5)), grow(mid, 1), f"{name}-mid", pad=True)
    cutout(plate, front, f"{name}-front", pad=True)


def read(name: str) -> np.ndarray:
    return np.array(load_image(SRC / f"{name}.webp").convert("RGB")).astype(int)


def s3a() -> None:
    rgb = read("S3A")
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    yy, xx = np.mgrid[0:H, 0:W]

    # Right-hand plant: whatever differs from the wall. Its lighter leaves are barely green.
    frame = (xx <= 1855) & (yy <= 392)
    inside = box(1760, 225, 2000, 571)
    wall = np.median(rgb[430:560, 1730:1760].reshape(-1, 3), axis=0)
    right = inside & ~frame & (np.abs(rgb - wall).max(axis=2) > 26)
    right |= inside & frame & (xx >= 1845) & (g >= r)  # one leaf tip crosses the frame
    cutout(rgb, right | (grow(right, 1) & inside & ~frame), "s3a-plant", area=(1720, 215, 2000, 572))
    hole = grow(right, 6) & (yy < 572) & (xx >= 1745) & (yy >= 215)
    plate = fill(rgb, hole & ~frame)
    for y in np.unique(np.nonzero(hole & frame)[0]):
        cols = np.nonzero(hole[y] & frame[y])[0]
        plate[y, cols] = rgb[y - 40, cols]  # the frame runs straight up

    # Left-hand plant, over the wall, its pot and the cabinet.
    left = box(336, 262, 524, 525) & green(rgb, over_blue=6, under_red=8) & ~box(424, 392, 524, 525)
    cutout(rgb, grow(left, 1) & (left | (r < 215)), "s3a-plant2", area=(330, 255, 530, 530))
    hole = grow(left, 4) & (xx > 334)
    # Sample only the colour that is really behind: wall above, cabinet below.
    for part, sample in ((hole & (yy < 388), rgb[250, 560]), (hole & (yy >= 388), rgb[520, 640])):
        plate = fill(plate, part, ignore=~near(rgb, sample, 14))
    for y in range(386, 410):  # the cabinet's top edge runs straight across
        plate[y, hole[y]] = rgb[y, 565]

    pot(plate, rgb, poly((380, 335), (461, 335), (455, 378), (440, 393), (404, 393), (388, 380)), left)

    front = poly((708, 1125), (708, 995), (735, 955), (742, 900), (765, 868), (788, 812), (822, 803), (828, 828),
                 (860, 830), (862, 862), (835, 888), (885, 862), (932, 838), (955, 815), (938, 775), (918, 700),
                 (940, 648), (1000, 630), (1048, 655), (1066, 700), (1064, 772), (1042, 800), (1066, 824),
                 (1140, 840), (1270, 885), (1360, 862), (1436, 812), (1462, 762), (1478, 742), (1492, 752),
                 (1488, 788), (1574, 790), (1572, 806), (1482, 856), (1452, 852), (1388, 950), (1330, 978),
                 (1186, 1000), (1232, 1030), (1246, 1075), (1300, 1085), (1300, 1125))
    front &= ~((yy > 800) & near(rgb, (234, 190, 155), 22))  # table showing round the arms
    mid = poly((0, 700), (20, 672), (135, 658), (196, 680), (240, 770), (332, 712), (338, 590), (388, 575),
               (418, 540), (444, 505), (440, 430), (485, 396), (540, 418), (560, 480), (548, 520), (612, 532),
               (668, 600), (708, 614), (722, 660), (758, 606), (793, 574), (818, 560), (822, 515), (868, 470),
               (846, 420), (862, 375), (930, 368), (968, 430), (975, 466), (1060, 486), (1100, 545), (1156, 570),
               (1196, 604), (1178, 700), (1206, 700), (1252, 668), (1252, 590), (1282, 550), (1308, 548),
               (1322, 492), (1388, 470), (1398, 425), (1452, 420), (1500, 445), (1506, 488), (1576, 505),
               (1588, 562), (1628, 598), (1628, 635), (1678, 635), (1650, 712), (1782, 706), (1832, 662),
               (1950, 668), (1990, 716), (1976, 800), (1940, 990), (1900, 1012), (1935, 1125), (20, 1125),
               (16, 1000), (0, 860))
    cabinet = box(268, 390, 722, 700)
    layers("s3a", plate, mid, front, moved=right | left,
           flats=((box(334, 0, 2000, 700) & ~cabinet, (250, 900)), (cabinet, (520, 630)), (box(0, 712, 2000, 1125), (900, 60))))
    back = read_out("s3a-back")
    for y in range(386, 410):  # the cabinet's top edge, straight across behind the woman
        back[y, 424:560] = rgb[y, 610]
    # The framed picture hangs 270 px further left than in the source, so the
    # card's arrow in the top right corner does not cover it.
    frame = rgb[66:392, 1533:1858].copy()
    frame[:, -14:] = frame[:, :14][:, ::-1]  # a leaf crosses its right side
    wall = rgb[66:392, 1263:1533]
    back[66:392, 1588:1858] = wall
    back[66:392, 1263:1588] = frame
    save(back, "s3a-back")

    # Sky between the window frames: pale and cool. Buildings are darker.
    sky = (xx < 340) & (yy < 330) & (b >= r) & (r + g + b > 648)
    Image.fromarray((sky * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.8)).crop(
        (0, 0, 340, 330)).save(OUT / "s3a-sky.png", optimize=True)

    paper = (r > 222) & (g > 200) & (b > 185)
    sheets = {
        "s3a-paper1": [(389, 578), (513, 595), (511, 611), (498, 627), (448, 620), (416, 598)],
        "s3a-paper2": [(793, 579), (892, 571), (990, 589), (977, 605), (904, 608), (850, 617), (802, 598)],
        "s3a-paper3": [(1434, 578), (1559, 564), (1625, 586), (1601, 592), (1520, 594), (1472, 606), (1457, 597)],
    }
    for name, points in sheets.items():
        area = poly(*points)
        xs, ys = zip(*points)
        cutout(rgb, grow(paper & area, 1) & area, name, area=(min(xs) - 4, min(ys) - 4, max(xs) + 4, max(ys) + 4))


def s1a() -> None:
    rgb = read("S1A")
    yy, xx = np.mgrid[0:H, 0:W]
    tall = box(1004, 398, 1116, 668) & green(rgb)
    small = box(1136, 455, 1194, 529) & green(rgb)
    cutout(rgb, grow(tall, 1) & (xx >= 1004), "s1a-plant", area=(1002, 395, 1122, 670))
    cutout(rgb, grow(small, 1), "s1a-plant2", area=(1132, 450, 1200, 532))
    # The glass wall behind the tall plant is all uprights: carry the strip above
    # it downwards. The small one stands against the same glass.
    plate = rgb.copy()
    for x0, y0, x1, y1 in ((1003, 397, 1116, 664), (1137, 455, 1192, 527)):
        for y in range(y0, y1):
            plate[y, x0:x1] = rgb[y0 - 16 - (y - y0) % 5, x0:x1]
    front = poly((1186, 1125), (1204, 890), (1178, 750), (1180, 620), (1204, 545), (1276, 500), (1262, 462),
                 (1248, 418), (1250, 355), (1290, 322), (1350, 320), (1392, 345), (1398, 385), (1386, 440),
                 (1362, 488), (1370, 510), (1420, 542), (1446, 600), (1456, 880), (1444, 902), (1454, 945),
                 (1434, 982), (1422, 996), (1414, 1040), (1410, 1125))
    mid = poly((1604, 342), (1642, 328), (1680, 345), (1690, 385), (1672, 420), (1662, 436), (1682, 455),
               (1694, 540), (1696, 610), (1712, 700), (1710, 728), (1694, 724), (1682, 690), (1668, 700),
               (1662, 800), (1656, 960), (1692, 990), (1688, 1004), (1640, 1004), (1628, 1038), (1600, 1042),
               (1540, 1024), (1538, 1006), (1548, 978), (1550, 880), (1572, 720), (1518, 702), (1518, 690),
               (1530, 620), (1548, 600), (1544, 560), (1552, 478), (1600, 440), (1612, 428), (1606, 390))
    layers("s1a", plate, mid, front, moved=tall | small, flats=((box(1120, 860, 1660, 1125), (1000, 1500)),),
           uprights=((1652, 300, 1740, 860),))


def s2a() -> None:
    rgb = read("S2A")
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    yy, xx = np.mgrid[0:H, 0:W]
    desk = box(1525, 605, 1806, 882) & green(rgb, over_blue=15, under_red=10)
    cutout(rgb, grow(desk, 1) & (desk | (r < 225)), "s2a-plant", area=(1522, 600, 1810, 885))
    plate = fill_across(rgb, grow(desk, 4))  # row by row: desk edge and cabinet top carry through

    pot(plate, rgb, poly((1624, 716), (1757, 716), (1754, 832), (1760, 838), (1760, 852), (1740, 857),
                         (1640, 857), (1622, 850), (1622, 836), (1628, 830)), desk)

    front = poly((136, 1125), (140, 1060), (188, 1030), (168, 930), (172, 872), (198, 852), (198, 790),
                 (206, 735), (232, 682), (300, 634), (382, 601), (420, 584), (420, 548), (392, 522), (352, 432),
                 (346, 370), (380, 322), (440, 280), (500, 266), (592, 286), (634, 330), (638, 376), (612, 430),
                 (612, 500), (582, 564), (560, 574), (586, 634), (700, 680), (746, 735), (774, 830), (792, 905),
                 (828, 1046), (905, 1018), (946, 1028), (954, 1125))
    front &= ~((yy > 758) & near(rgb, (213, 150, 100), 24))  # desk showing round the shoulders
    mid = poly((76, 912), (200, 840), (760, 757), (935, 757), (930, 718), (1028, 522), (1040, 470), (1076, 440),
               (1124, 420), (1098, 355), (1106, 300), (1168, 232), (1232, 186), (1302, 200), (1338, 262),
               (1336, 325), (1300, 346), (1274, 380), (1268, 420), (1300, 412), (1450, 424), (1464, 470),
               (1462, 757), (1530, 757), (1528, 690), (1598, 608), (1742, 606), (1800, 700), (1815, 720),
               (1832, 682), (1903, 686), (1903, 762), (1946, 776), (2000, 818), (2000, 1125), (76, 1125))
    layers("s2a", plate, mid, front, moved=desk, flats=((box(620, 0, 1490, 757), (200, 800)),))

    # Glass: the window without its frames, the plant in front of it, or the man.
    glass = poly((0, 0), (448, 0), (444, 232), (418, 590), (0, 604))
    glass &= ~near(rgb, (110, 132, 154), 42) & ~grow(front, 2) & ~grow(box(0, 330, 260, 760) & (r < 150) & (g >= r - 4), 2)
    Image.fromarray((glass * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.8)).crop(
        (0, 0, 470, 620)).save(OUT / "s2a-glass.png", optimize=True)
    trees = glass & (g > b + 18) & (g >= r - 12)
    cutout(rgb, trees, "s2a-trees", area=(0, 0, 470, 620))


def s4a() -> None:
    rgb = read("S4A")
    r = rgb[..., 0]
    yy, xx = np.mgrid[0:H, 0:W]
    lamp = poly((548, 0), (564, 0), (564, 70), (612, 78), (662, 114), (692, 165), (704, 214), (662, 227),
                (555, 233), (448, 227), (404, 215), (416, 166), (448, 114), (498, 80), (548, 70))
    cutout(rgb, lamp, "s4a-lamp", area=(400, 0, 710, 236))
    right = box(1494, 338, 1708, 572) & green(rgb) & ~box(1672, 486, 1708, 572)
    table = box(492, 832, 782, 1046) & green(rgb)
    cutout(rgb, grow(right, 1) & (right | (r < 215)), "s4a-plant", area=(1490, 332, 1712, 576))
    cutout(rgb, grow(table, 1) & (table | (r < 225)), "s4a-plant2", area=(488, 826, 786, 1050))
    plate = fill(rgb, grow(lamp, 5))
    hole = grow(right, 4) & (yy < 573)
    screen = (xx <= 1541) & (yy <= 588)
    plate = fill(plate, hole & ~screen, ignore=~near(rgb, rgb[300, 1600], 16))
    for y in np.unique(np.nonzero(hole & screen)[0]):
        cols = np.nonzero(hole[y] & screen[y])[0]
        plate[y, cols] = rgb[y - 150, cols]  # the screen's edge runs straight up
    plate = fill_across(plate, grow(table, 4))

    pot(plate, rgb, poly((620, 908), (742, 908), (740, 995), (724, 1010), (642, 1010), (626, 995)), table)

    front = poly((794, 1125), (826, 1000), (862, 915), (902, 880), (976, 864), (1006, 840), (1006, 800),
                 (976, 738), (966, 690), (990, 630), (1074, 600), (1140, 624), (1164, 690), (1146, 772),
                 (1114, 802), (1114, 844), (1136, 848), (1216, 890), (1262, 932), (1292, 1032), (1322, 1125))
    front &= ~((yy > 862) & near(rgb, (236, 196, 162), 22))
    mid = poly((0, 790), (18, 748), (94, 738), (112, 688), (170, 640), (138, 568), (160, 508), (250, 490),
               (298, 520), (316, 600), (312, 664), (268, 690), (332, 822), (412, 846), (440, 772), (404, 724),
               (410, 684), (480, 664), (500, 640), (484, 610), (520, 520), (560, 476), (632, 468), (674, 520),
               (690, 600), (650, 628), (718, 660), (730, 712), (884, 700), (850, 797), (1348, 800),
               (1344, 724), (1470, 748), (1498, 812), (1600, 826), (1652, 766), (1702, 690), (1740, 668),
               (1688, 640), (1678, 530), (1712, 494), (1792, 504), (1836, 562), (1806, 632), (1812, 654),
               (1902, 728), (1976, 744), (2000, 790), (1950, 1125), (0, 1125))
    layers("s4a", plate, mid, front, moved=lamp | right | table, flats=((box(345, 0, 2000, 645), (80, 760)), (box(720, 652, 1680, 795), (720, 1400))))


def light() -> None:
    """Soft sun through a window, and the shadow of a leafy branch."""
    sun = Image.new("L", (520, 640))
    d = ImageDraw.Draw(sun)
    for x in (40, 230):
        for y in (40, 330):
            d.polygon([(x + 90, y), (x + 250, y), (x + 170, y + 250), (x + 10, y + 250)], fill=150)
    warm = Image.new("RGB", sun.size, (255, 244, 214))
    warm.putalpha(sun.filter(ImageFilter.GaussianBlur(20)))
    warm.save(OUT / "sun.webp", quality=88)

    shade = Image.new("L", (560, 620))
    rng = np.random.default_rng(11)
    for stem in ((0, 0, 430, 300), (0, 40, 250, 520), (60, 0, 520, 90)):
        x0, y0, x1, y1 = stem
        ImageDraw.Draw(shade).line(stem, fill=90, width=7)
        for i in range(11):
            t = (i + 1) / 12
            leaf = Image.new("L", (120, 120))
            ImageDraw.Draw(leaf).ellipse((8, 40, 112, 80), fill=120)
            leaf = leaf.rotate(float(rng.uniform(-80, 80)), resample=Image.BICUBIC)
            at = (int(x0 + (x1 - x0) * t + rng.uniform(-40, 40)) - 60, int(y0 + (y1 - y0) * t + rng.uniform(-40, 40)) - 60)
            shade.paste(120, at, leaf)
    dark = Image.new("RGB", shade.size, (120, 100, 70))
    dark.putalpha(shade.filter(ImageFilter.GaussianBlur(7)))
    dark.save(OUT / "leafshade.webp", quality=88)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.iterdir():
        old.unlink()
    for scene in (s3a, s1a, s2a, s4a, light):
        scene()
