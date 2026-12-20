"""Foreground props and backdrops share one coordinate system with the characters."""

from __future__ import annotations

from math import cos, pi, sin

from .paper import CREAM, INK, WHITE


def backdrop(g, scene):
    p = g.p
    g.oval(540, 529, 330, 321, p.sky, None)
    for i in range(11):
        for j in range(16):
            x, y = 122 + j * 54 + (i % 2) * 27, 272 + i * 53
            if (x - 540) ** 2 + (y - 532) ** 2 > 342**2:
                g.oval(x, y, 3, 3, p.shadow, None)
    for i in range(9):
        t = (i * 0.106 - 0.42) * pi
        a, b = 323, 338 if i % 2 else 359
        g.line([(540 + cos(t) * a, 544 + sin(t) * a), (540 + cos(t) * b, 544 + sin(t) * b)], p.deep, 5)
        g.line([(540 - cos(t) * a, 544 + sin(t) * a), (540 - cos(t) * b, 544 + sin(t) * b)], p.deep, 5)
    if scene in ("cloud", "meadow"):
        g.oval(339, 357, 81, 81, p.light, CREAM, 9)
        for x, y in ((243, 461), (790, 398)):
            g.path(
                [
                    (x - 56, y + 20),
                    (x - 93, y + 13, x - 80, y - 24, x - 48, y - 19),
                    (x - 34, y - 80, x + 37, y - 73, x + 43, y - 23),
                    (x + 84, y - 44, x + 97, y + 26, x + 61, y + 20),
                ],
                CREAM,
                None,
            )
    else:
        for x, y in ((302, 348), (753, 337), (245, 604), (812, 573), (452, 275)):
            g.oval(x, y, 9, 9, p.light, None)
    g.oval(540, 819, 330, 31, p.shadow, None)
    if scene == "cardboard_box":
        g.path([(285, 667), (248, 528), (368, 539), (702, 528), (828, 499), (805, 686)], "#BD7542", INK, 9)
        g.path([(283, 670), (245, 551), (346, 601), (753, 602), (826, 524), (803, 694)], "#8E5134", INK, 8)
    if scene in ("laptop", "coffee"):
        for d in (-1, 1):
            x = 540 + d * 302
            for i in range(3):
                y = 638 - i * 45
                g.path(
                    [(x, y + 79), (x + 91 * d, y + 28, x + 110 * d, y - 21), (x + 20 * d, y - 6, x, y + 79)],
                    p.deep,
                    INK,
                    6,
                )
            g.line([(x, 702), (x, 568)], INK, 6)


def _parcel(g):
    g.path([(273, 637), (808, 637), (774, 812), (639, 847), (320, 814)], "#E8A465", INK, 10)
    g.path([(638, 648), (808, 637), (774, 812), (639, 847)], "#BC743F", INK, 8)
    g.path([(269, 639), (641, 659), (597, 754), (190, 715)], "#FFD092", INK, 10)
    g.path([(641, 659), (811, 636), (904, 695), (751, 749)], "#F8BC73", INK, 10)
    for k in (0, 1, 2):
        g.line([(800 + 13 * k, 666), (817 + 13 * k, 681)], "#BE6E3A", 5)
    g.path([(385, 755), (461, 765), (462, 824), (388, 819)], "#FFD89F", None)
    g.path(
        [(385, 755), (461, 765), (462, 792), (447, 786), (434, 794), (416, 781), (404, 786), (385, 779)],
        "#FFEBBC",
        None,
    )
    for x in (681, 715):
        g.line([(x, 796), (x + 2, 765)], INK, 7)
        g.path([(x - 11, 778), (x + 2, 761), (x + 14, 773)], None, INK, 6)
    g.line([(664, 808), (729, 797)], INK, 6)
    g.rect((520, 771, 609, 805), 8, CREAM, INK, 4)
    for x, w in ((533, 3), (541, 5), (550, 3), (557, 2), (563, 6), (575, 3), (584, 2), (594, 5)):
        g.line([(x, 780), (x, 795)], INK, w)


def _laptop(g):
    g.rect((214, 758, 866, 817), 26, "#E6AA77", INK, 9)
    g.path(
        [
            (355, 779),
            (331, 626),
            (328, 595, 358, 583, 393, 583),
            (688, 583),
            (744, 583, 759, 594, 753, 631),
            (724, 779),
        ],
        "#ACB7D2",
        INK,
        11,
    )
    g.line([(361, 617), (379, 746)], "#E2EFFB", 8)
    g.rect((308, 760, 772, 796), 17, "#DFE2F0", INK, 8)
    g.heart(540, 676, 32, CREAM)


def _coffee(g):
    g.rect((209, 739, 870, 810), 34, "#F5BA87", INK, 9)
    g.oval(540, 765, 170, 31, CREAM, INK, 7)
    g.oval(665, 686, 65, 50, CREAM, INK, 9)
    g.oval(668, 684, 38, 23, g.p.sky, INK, 6)
    g.path([(420, 634), (416, 779, 536, 771), (662, 781, 658, 634)], CREAM, INK, 10)
    g.oval(539, 640, 119, 29, "#945B40", INK, 10)
    g.oval(538, 641, 91, 14, "#BA8059", None)
    g.heart(543, 712, 27)
    for i in range(2):
        x = 694 + i * 40
        g.path([(x, 593), (x + 30, 556, x - 19, 555, x + 7, 526)], None, CREAM, 11)


def _quilt(g):
    g.path(
        [
            (228, 782),
            (246, 716, 331, 666, 447, 681),
            (774, 624, 867, 755, 854, 799),
            (790, 857, 290, 854, 228, 782),
        ],
        g.p.accent,
        INK,
        10,
    )
    g.path(
        [
            (230, 737),
            (305, 627, 775, 629, 849, 747),
            (884, 787, 818, 800, 795, 769),
            (659, 699, 403, 697, 287, 769),
            (258, 789, 206, 778, 230, 737),
        ],
        CREAM,
        INK,
        10,
    )
    for i in range(5):
        g.star(375 + i * 80, 790 + 8 * (i % 2), 14)


def _cloud(g):
    g.path(
        [
            (219, 788),
            (150, 751, 226, 664, 300, 691),
            (315, 617, 401, 631, 427, 684),
            (476, 612, 595, 641, 635, 684),
            (700, 621, 780, 635, 785, 691),
            (888, 667, 908, 788, 824, 808),
            (772, 844, 690, 837, 670, 803),
            (617, 866, 492, 856, 455, 823),
            (407, 865, 300, 841, 297, 803),
            (261, 827, 222, 804, 219, 788),
        ],
        CREAM,
        INK,
        9,
    )
    g.path([(696, 761), (716, 743, 735, 756, 741, 769), (758, 752, 794, 756, 796, 778)], None, "#EFCB95", 9)


def _meadow(g):
    g.path([(202, 731), (308, 641, 724, 635, 879, 735), (844, 851, 272, 880, 202, 731)], "#7CCA94", INK, 9)
    for i, x in enumerate((291, 414, 554, 668, 791)):
        y = 764 - 32 * (i % 2)
        for u in range(5):
            angle = 2 * pi * u / 5
            g.oval(x + 17 * cos(angle), y + 17 * sin(angle), 14, 14, CREAM, INK, 3)
        g.oval(x, y, 12, 12, g.p.light, INK, 4)


def foreground(g, scene):
    {
        "cardboard_box": _parcel,
        "laptop": _laptop,
        "coffee": _coffee,
        "quilt": _quilt,
        "cloud": _cloud,
        "meadow": _meadow,
    }[scene](g)


def ornament(g, motif, pose):
    if pose == "sleeping":
        for x, y, r in ((778, 396, 15), (832, 338, 20), (892, 269, 24)):
            g.line([(x - r, y - r), (x + r, y - r), (x - r, y + r), (x + r, y + r)], CREAM, 16)
            g.line([(x - r, y - r), (x + r, y - r), (x - r, y + r), (x + r, y + r)], INK, 8)
    if motif == "loading":
        g.rect((149, 347, 361, 431), 26, CREAM, INK, 9)
        for i in range(5):
            g.rect((172 + 35 * i, 370, 198 + 35 * i, 408), 6, "#ED7551" if i < 3 else "#F6E1C4", INK, 4)
        g.path([(280, 429), (311, 454), (316, 429)], CREAM, INK, 7)
        g.line([(280, 424), (317, 424)], CREAM, 8)
    if motif == "sparkles":
        for x, y, r in ((241, 333, 22), (163, 493, 32), (891, 594, 22), (370, 259, 18)):
            g.star(x, y, r)
    elif motif == "hearts":
        for x, y, r in ((221, 354, 52), (324, 260, 33), (897, 526, 49)):
            g.heart(x, y, r)
    elif motif == "notes":
        for x, y in ((210, 316), (876, 461)):
            g.oval(x, y + 60, 23, 17, INK, None)
            g.path([(x + 18, y + 55), (x + 18, y - 22), (x + 62, y - 34)], None, INK, 11)
    elif motif == "rain":
        for x in range(185, 966, 78):
            if 285 < x < 800:
                continue
            for y in (310, 447, 557):
                g.line([(x, y), (x - 17, y + 42)], "#5883AF", 7)
    if motif != "none":
        g.star(195, 555, 18, WHITE)
        g.star(854, 598, 15, WHITE)
