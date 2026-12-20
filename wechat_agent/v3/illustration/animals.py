"""Hand-drawn shapes with independent silhouettes, expressions and foreground paws."""

from __future__ import annotations

from .paper import CREAM, INK, WHITE

FUR = {
    "cat": ("#FFBB64", "#E8803C", "#FFF1D3"),
    "fox": ("#F48044", "#BC442F", "#FFF0D2"),
    "rabbit": ("#FFFDF6", "#EDB9BB", "#FFF5ED"),
    "panda": ("#FFFDF6", "#494252", "#FFF5ED"),
    "dog": ("#DA9154", "#85523D", "#FFF5DF"),
    "bear": ("#B57D5A", "#724735", "#F7D8B0"),
}
PINK = "#F99B98"


def _ears(g, animal, x, y, side):
    fur, shade, _ = FUR[animal]
    if animal in ("cat", "fox"):
        height = 138 if animal == "cat" else 181
        start = y - height
        g.path(
            [
                (x - side * 66, y + 19),
                (x - side * 29, start + 48, x + side * 60, start),
                (x + side * 88, start - 13, x + side * 98, start + 24),
                (x + side * 127, y + 27, x + side * 89, y + 101),
            ],
            fur,
            INK,
            11,
        )
        g.path(
            [
                (x - side * 15, y + 30),
                (x + side * 9, start + 77, x + side * 57, start + 39),
                (x + side * 77, start + 26, x + side * 78, start + 53),
                (x + side * 91, y + 12, x + side * 63, y + 68),
            ],
            PINK,
            INK,
            6,
        )
        if animal == "fox":
            g.path(
                [
                    (x - side * 23, start + 60),
                    (x + side * 14, start + 26, x + side * 60, start),
                    (x + side * 88, start - 13, x + side * 98, start + 24),
                    (x + side * 106, start + 82),
                    (x + side * 65, start + 52, x - side * 23, start + 60),
                ],
                INK,
                None,
            )
    elif animal == "rabbit":
        g.path(
            [(x - side * 55, y + 38), (x - side * 95, 154, x + side * 104, 182, x + side * 61, y + 51)],
            fur,
            INK,
            10,
        )
        g.path(
            [(x - side * 22, y + 22), (x - side * 47, 238, x + side * 58, 241, x + side * 23, y + 35)],
            PINK,
            None,
        )
    elif animal == "dog":
        g.path(
            [
                (x - side * 50, y - 18),
                (x - side * 10, y - 89, x + side * 98, y - 73, x + side * 131, y - 3),
                (x + side * 180, y + 80, x + side * 134, y + 203, x + side * 80, y + 135),
            ],
            shade,
            INK,
            10,
        )
        g.path(
            [(x + side * 95, y - 12), (x + side * 123, y + 12, x + side * 115, y + 56)], None, "#B67954", 9
        )
    else:
        g.oval(x + side * 16, y - 5, 84, 85, shade if animal == "panda" else fur, INK, 10)
        g.oval(x + side * 16, y - 7, 46, 46, "#726273" if animal == "panda" else shade, None)


def _eye(g, x, y, pose, panda):
    dark = CREAM if panda else INK
    if pose == "sleeping":
        g.path([(x - 43, y - 3), (x - 22, y + 27, x + 23, y + 27, x + 43, y - 3)], None, dark, 13)
    elif pose in ("cheering", "smiling"):
        g.path([(x - 34, y + 10), (x - 24, y - 30, x + 24, y - 30, x + 34, y + 10)], None, dark, 13)
    elif pose == "concentrating":
        g.oval(x, y + 8, 18, 28, dark, None)
        g.path(
            [(x - 34, y - 31), (x, y - 28, x + 31, y - 16)]
            if x < 540
            else [(x - 34, y - 16), (x, y - 28, x + 31, y - 31)],
            None,
            dark,
            10,
        )
    else:
        g.oval(x, y, 37, 44, WHITE, INK, 7)
        g.oval(x, y + 3, 20, 28, INK, None)
        g.oval(x - 6, y - 7, 7, 10, WHITE, None)
        if pose == "teary":
            g.path(
                [
                    (x - 12, y + 28),
                    (x - 8, y + 17, x + 15, y + 28),
                    (x + 21, y + 84),
                    (x - 8, y + 97, x - 16, y + 81),
                ],
                "#92DFF0",
                INK,
                5,
            )


def face(g, animal, pose):
    fur, shade, light = FUR[animal]
    y = 565 if pose == "sleeping" else 528
    # Keep the shoulders behind the chin and both front limbs.
    g.oval(540, 692, 161, 170, fur, INK, 10)
    g.oval(540, 717, 103, 109, light, None)
    for d in (-1, 1):
        _ears(g, animal, 540 + d * (92 if animal == "rabbit" else 129), y - 114, d)
    head = [
        (540, y - 177),
        (646, y - 179, 728, y - 121, 746, y - 29),
        (786, y + 72, 717, y + 149, 540, y + 146),
        (363, y + 149, 294, y + 72, 334, y - 29),
        (352, y - 121, 434, y - 179, 540, y - 177),
    ]
    g.path(head, fur, INK, 10)
    if animal in ("cat", "fox"):
        for d in (-1, 1):
            x = 540 + d * 129
            g.path([(x - d * 79, y - 155), (x + d * 51, y - 112), (x + d * 62, y - 60)], fur, None)
        if animal == "cat":
            for x, span, start in ((480, 48, y - 158), (540, 56, y - 171), (600, 48, y - 158)):
                g.path(
                    [
                        (x - span / 2, start + 8),
                        (x - 10, start - 3, x + 10, start - 3, x + span / 2, start + 8),
                        (x + 14, start + 76, x - 14, start + 76, x - span / 2, start + 8),
                    ],
                    shade,
                    None,
                )
        else:
            g.path(
                [
                    (338, y + 8),
                    (463, y - 17, 493, y + 46, 540, y + 72),
                    (587, y + 46, 617, y - 17, 742, y + 8),
                    (755, y + 90, 670, y + 142, 540, y + 140),
                    (410, y + 142, 325, y + 90, 338, y + 8),
                ],
                light,
                None,
            )
    elif animal == "dog":
        g.path(
            [
                (526, y - 167),
                (534, y - 169, 548, y - 169, 554, y - 167),
                (561, y - 89, 552, y - 35, 620, y + 36),
                (463, y + 36),
                (528, y - 35, 519, y - 89, 526, y - 167),
            ],
            light,
            None,
        )
    if animal == "cat":
        g.path(
            [
                (402, y + 83),
                (408, y + 18, 464, y + 4, 521, y + 30),
                (535, y + 38, 545, y + 38, 559, y + 30),
                (616, y + 4, 672, y + 18, 678, y + 83),
                (676, y + 146, 404, y + 146, 402, y + 83),
            ],
            light,
            None,
        )
    if animal in ("dog", "bear"):
        g.oval(540, y + 55, 99, 66, light, None)
    for d in (-1, 1):
        x = 540 + d * 104
        if animal == "panda":
            g.oval(x, y - 13, 63, 73, shade, None)
        if animal == "cat":
            for k in (-1, 0, 1):
                g.line([(540 + d * 185, y + 27 + k * 14), (540 + d * 251, y + 36 + k * 34)], INK, 6)
        g.oval(x + d * 31, y + 44, 30, 14, PINK, None)
        for k in (-1, 0, 1):
            g.line([(x + d * 31 + k * 12 + 3, y + 38), (x + d * 31 + k * 12 - 2, y + 49)], "#CC645B", 3)
        _eye(g, x, y - 18, pose, animal == "panda")
    if animal in ("cat", "rabbit"):
        g.path([(526, y + 8), (525, y - 1, 555, y - 1, 554, y + 8), (540, y + 22)], PINK, INK, 6)
    else:
        g.oval(540, y + 13, 23, 15, INK, None)
        g.oval(532, y + 9, 7, 3, CREAM, None)
    if pose in ("cheering", "surprised"):
        g.oval(540, y + 57, 23 if pose == "surprised" else 37, 31, INK, None)
        g.oval(540, y + 72, 14 if pose == "surprised" else 25, 11, PINK, None)
    elif pose == "teary":
        g.path([(518, y + 56), (540, y + 34, 562, y + 56)], None, INK, 8)
    else:
        g.line([(540, y + 21), (540, y + 43)], INK, 8)
        g.path(
            [(502, y + 42), (509, y + 62, 534, y + 58, 540, y + 39), (546, y + 58, 571, y + 62, 578, y + 42)],
            None,
            INK,
            8,
        )
    if pose == "sleeping":
        g.path(
            [(569, y + 56), (591, y + 46, 592, y + 88), (613, y + 115, 561, y + 121, 571, y + 92)],
            "#A5EDF4",
            INK,
            5,
        )
        g.oval(581, y + 88, 4, 8, WHITE, None)


def paws(g, animal, pose, *, desk=False):
    fur, shade, light = FUR[animal]
    for d in (-1, 1):
        x = 540 + d * (188 if desk else 137)
        y = 696 if desk else 686
        if pose == "cheering":
            x = 540 + d * 230
            g.path(
                [(x - 49, y + 18), (x - 75, y - 134, x + 68, y - 143, x + 48, y + 14)],
                shade if animal == "panda" else fur,
                INK,
                9,
            )
            g.oval(x, y - 41, 21, 15, PINK, None)
            for i in (-1, 0, 1):
                g.oval(x + i * 21, y - 67 + (abs(i) * 6), 8, 9, PINK, None)
        else:
            g.path(
                [
                    (x - 59, y + 8),
                    (x - 61, y - 55, x + 53, y - 58, x + 60, y + 2),
                    (x + 68, y + 65, x - 58, y + 68, x - 59, y + 8),
                ],
                shade if animal == "panda" else light,
                INK,
                9,
            )
            for k in (-1, 1):
                g.path(
                    [(x + k * 15, y + 39), (x + k * 19, y + 26, x + k * 13, y + 20)],
                    None,
                    INK if animal != "panda" else "#8E768E",
                    5,
                )
