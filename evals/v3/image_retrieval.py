"""Local visual retrieval on synthetic document screenshots and chart layouts."""

from __future__ import annotations

import json
from io import BytesIO
from random import Random

from wechat_agent.v3.media import image_index
from wechat_agent.v3.media import library as media


def fixture(kind, seed):
    from PIL import Image, ImageDraw

    rng = Random(seed)
    image = Image.new("RGB", (384, 512), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((22, 20, 140, 30), fill="#343f53")
    draw.line((22, 45, 360, 45), fill="#8b9bb3", width=2)
    if kind == "form":
        for y in (73, 205, 337):
            x = rng.choice([22, 88, 164])
            draw.rectangle((x, y, x + rng.randint(42, 150), y + 7), fill="#5279a6")
            start = 22 + rng.randrange(4) * 29
            for i in range(rng.randint(2, 6)):
                top = y + 22 + 16 * i
                draw.rectangle((start, top, rng.randint(start + 40, 357), top + 3), fill="#45576e")
    elif kind == "chart":
        for y in (90, 280):
            draw.line((26, y + 135, 353, y + 135), fill="#919dae", width=2)
            for x in range(36, 350, 32):
                height = rng.randint(8, 129)
                draw.rectangle(
                    (x, y + 135 - height, x + 18, y + 133), fill=rng.choice(["#afd3e5", "#bfdfd1", "#c6cee8"])
                )
    elif kind == "calendar":
        for x in range(22, 335, 48):
            for y in range(70, 376, 60):
                draw.rectangle((x, y, x + 42, y + 56), outline="#e0ebea")
                if rng.random() < 0.4:
                    draw.rounded_rectangle((x + 4, y + 18, x + 38, y + 36), radius=5, fill="#81c6a8")
                else:
                    draw.ellipse((x + 15, y + 5, x + 24, y + 14), fill="#ceddd9")
    elif kind == "chat":
        y = 68
        for i in range(8):
            w = rng.randrange(52, 244)
            x = rng.choice((14, 370 - w))
            draw.rounded_rectangle((x, y, x + w, y + 33), radius=9, fill="#e5ebeb" if x == 14 else "#ccf1a8")
            draw.rectangle((x + 8, y + 15, x + w - 9, y + 18), fill="#677068")
            y += rng.randint(42, 58)
    else:
        raise ValueError("unknown fixture")
    return image


def encode(image, mode):
    out = BytesIO()
    if mode == "original":
        image.save(out, "PNG")
    elif mode == "compressed":
        image.resize((222, 296)).save(out, "JPEG", quality=47)
    elif mode == "margin":
        from PIL import Image

        frame = Image.new("RGB", (396, 528), "white")
        frame.paste(image, (6, 8))
        frame.save(out, "JPEG", quality=65)
    else:
        raise ValueError("unknown mode")
    return out.getvalue()


def original(data):
    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        return image.convert("RGB").resize((8, 8)).tobytes()


def baseline(a, b):
    total = sum((u - v) ** 2 for u, v in zip(a, b, strict=True))
    return total if total <= 22**2 * 8 * 8 * 3 else None


def measure(kind, mode, feature, distance, *, size=24, absent=False):
    corpus = [fixture(kind, i) for i in range(size)]
    candidates = [feature(encode(img, "original")) for img in corpus]
    first = found = incorrect = 0
    queries = [fixture(kind, i + 200) for i in range(size)] if absent else corpus
    for i, img in enumerate(queries):
        query = feature(encode(img, mode))
        hits = sorted((d, j) for j, other in enumerate(candidates) if (d := distance(query, other)) is not None)
        if absent:
            incorrect += min(5, len(hits))
            continue
        first += int(bool(hits) and hits[0][1] == i)
        found += int(any(j == i for d, j in hits[:5]))
        incorrect += sum(j != i for d, j in hits[:5])
    return {"samples": size, "first": first, "found": found, "false_hits": incorrect}


def current(data):
    return media.inspect_bytes(data, vector=True)[1]


def main():
    for kind in ("form", "chart", "calendar", "chat"):
        for mode in ("compressed", "margin"):
            absent = mode == "compressed" and kind in ("calendar", "chat")
            print(
                json.dumps(
                    {
                        "kind": kind,
                        "variant": mode,
                        "absent": absent,
                        "before": measure(kind, mode, original, baseline, absent=absent),
                        "after": measure(kind, mode, current, image_index.distance, absent=absent),
                    }
                )
            )


if __name__ == "__main__":
    main()
