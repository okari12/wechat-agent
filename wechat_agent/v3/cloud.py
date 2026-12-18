"""Deterministic local word-frequency view. Never send group text to a drawing model."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import json
import re
from tempfile import TemporaryDirectory

from .archive import Archive, RANGE_KEYS, authorize, dates
from .history import LIVE_MS
from .reporting import require_source
from .storage import policy
from .contracts import Rejected
from .render import FONTS
from .reports import clean
from .runtime import check_lease

STOP = frozenset("这个 那个 这里 那里 一个 我们 他们 你们 什么 怎么 为什么 可以 没有 今天 现在 还是 就是 "
                 "自己 真的 觉得 已经 还有 但是 因为 所以 这样 一起 时候 如果 已隐藏 然后 一下 哈哈".split())
TOKENS = re.compile(r"[A-Za-z][A-Za-z0-9_+#-]{1,23}|[\u3400-\u9fff]{2,}")
WIDTH, HEIGHT = 940, 744


@lru_cache(maxsize=1)
def _segmenter():
    try:
        import jieba
        with TemporaryDirectory(prefix="v3-segment-") as root:
            tokenizer = jieba.Tokenizer()
            tokenizer.tmp_dir = root
            tokenizer.initialize()
        return tokenizer
    except (OSError, ImportError):
        return None


def words(text):
    text = clean(text, 65536).replace("[已隐藏]", "")
    for term in TOKENS.findall(text):
        if term.isascii() or len(term) <= 3:
            yield term
        elif tokenizer := _segmenter():
            yield from tokenizer.cut(term, HMM=False)
        else:
            # Prefix-free local fallback for missing optional dictionaries.
            yield from (term[i:i+2] for i in range(len(term)-1))


def frozen(db, run, source):
    s = run["s"]
    authorize(db, s, run["actor"])
    data = json.loads(source["data"])
    start, end, through = data["start"], data["end"], source["through_seq"]
    where = "s=? AND at>=? AND at<? AND seq<=? AND NOT request AND NOT excluded AND actor!=?"
    params = (s, start, end, through, policy(db, s)["account"])
    if data["period"] == "recent":
        where += (" AND seq IN (SELECT seq FROM events WHERE s=? AND seq<=? AND at<? "
                  "AND NOT request AND NOT excluded AND category!='' ORDER BY at DESC,seq DESC LIMIT ?)")
        params += (s, through, end, data["requested_count"])
    if source["request_key"].startswith("condition:"):
        where += " AND origin='live' AND at<=received AND received-at<?"
        params += (LIVE_MS,)
    return Archive(start, end, where, params, "")


def frequency(db, run, args, source=None):
    if source is None:
        if set(args) - RANGE_KEYS - {"action"}:
            raise Rejected("invalid_arguments")
        view = Archive.open(db, run, args, default="today")
    else:
        view = frozen(db, run, source)
    counts, forms, total = Counter(), {}, 0
    for row in db.execute("SELECT body FROM events WHERE " + view.where +
                          " AND category='text' AND kind='text' ORDER BY at,seq", view.params):
        total += 1
        for term in words(row[0]):
            if not 2 <= len(term) <= 16 or term in STOP or len(set(term)) == 1:
                continue
            key = term.casefold()
            counts[key] += 1
            forms.setdefault(key, term)
    return dates(view.start, view.end), total, [(forms[k], n) for k, n in counts.most_common(50)]


def place(data, measure):
    """Pack padded text boxes near the center. Bounded search, no random seeds."""
    maximum = max((n for _, n in data), default=1)
    placed = []
    for index, (word, count) in enumerate(data[:50]):
        size = min(116, int(26 + 64 * (count / maximum) ** 0.6 + max(0, 22-index*3)))
        while size >= 24:
            w, h = measure(word, size)
            w, h = w+18, h+16
            xs = {0, (WIDTH-w)//2, WIDTH-w}
            ys = {0, (HEIGHT-h)//2, HEIGHT-h}
            for _, _, x, y, a, b in placed:
                xs.update((x+a, x-w))
                ys.update((y+b, y-h))
            best = None
            for y in ys:
                if not 0 <= y <= HEIGHT-h:
                    continue
                spans = [(a, a+aw) for _, _, a, b, aw, bh in placed if b < y+h and y < b+bh]
                for x in xs:
                    if not 0 <= x <= WIDTH-w:
                        continue
                    rank = ((x+w/2-WIDTH/2)**2 + 1.2*(y+h/2-HEIGHT/2)**2, y, x)
                    if (best is None or rank < best) and all(x+w <= a or x >= b for a, b in spans):
                        best = rank
            if best:
                _, y, x = best
                placed.append((word, size, x, y, w, h))
                break
            size -= max(5, size//6)
    return placed


def draw_cloud(label, total, data):
    from PIL import Image, ImageDraw, ImageFont
    path = next((p for p in FONTS if Path(p).is_file()), "")
    if not path:
        raise OSError("missing_font")

    @lru_cache(maxsize=64)
    def font(size):
        return ImageFont.truetype(path, size, index=int(Path(path).name == "STHeiti Medium.ttc"),
                                  layout_engine=ImageFont.Layout.BASIC)

    def measure(word, size):
        left, top, right, bottom = font(size).getbbox(word)
        return right-left, bottom-top

    ink, accent, paper = "#183C3C", "#AF432C", "#F8F4EB"
    colors = [ink, accent, "#206B60", "#985518", "#47607C", "#704855"]
    with Image.new("RGB", (1080, 1350), paper) as canvas:
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((0, 0, 1080, 14), fill=accent)

        def write(pos, text, size, color=ink, bold=False):
            draw.text(pos, text, anchor="lt", font=font(size), fill=color, stroke_width=int(bold))

        write((66, 65), "群聊词云", 64, bold=True)
        write((69, 164), label, 29)
        stamp = f"{total} 条发言"
        write((1010-font(28).getlength(stamp), 164), stamp, 28, accent)
        draw.rounded_rectangle((48, 245, 1032, 1033), 28, fill="#FFFEFB")
        for i, (word, size, x, y, w, h) in enumerate(place(data, measure)):
            write((79+x, 275+y), word, size, colors[i % len(colors)], i < 6)
        write((67, 1080), "高频词", 32, bold=True)
        for i, (word, freq) in enumerate(data[:3]):
            x = 66+322*i
            draw.rounded_rectangle((x, 1146, x+300, 1290), 18, fill="#D9E9DF")
            size = 34
            while font(size).getlength(word) > 264 and size > 13:
                size -= 1
            write((x+18, 1169), word, size, bold=True)
            write((x+18, 1231), f"{freq} 次", 28, accent)
        out = BytesIO()
        canvas.save(out, "PNG")
        return out.getvalue()


def build(app, run, args):
    source = require_source(app, run) if args == {"action": "wordcloud", "source": "report"} else None
    with app.store.read() as db:
        check_lease(db, run, app.clock())
        label, total, data = frequency(db, run, args, source)
    if not data:
        return "这段时间没有足够文字可以生成词云。", b""
    lines = [f"{label} · {total} 条发言的词频"]
    lines.extend(f"{word}  {count} 次" for word, count in data[:12])
    try:
        image = draw_cloud(label, total, data)
    except (ImportError, ValueError, OSError):
        image = b""
    return "\n".join(lines), image
