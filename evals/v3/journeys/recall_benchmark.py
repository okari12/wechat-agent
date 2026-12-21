"""Offline M03 and two frozen colloquial sets through the native chat reader. All data is synthetic."""

from __future__ import annotations

import argparse
import json
from contextlib import closing
from hashlib import sha256
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from wechat_agent.v3.app import Application, Message
from wechat_agent.v3.context import scene
from wechat_agent.v3.recollection import indexing
from wechat_agent.v3.recollection.sources import Sources

from ..retrieval import ACTOR, LABELS, NOW, SCOPE, _case, seed_app

# Unrelated subjects, names not present and new topics with shared context.
NEGATIVE = (
    "群里的游艇生日会",
    "二手车竞拍",
    "托运宠物到日本",
    "南方暴雨预警",
    "人工智能训练课",
    "远程服务器迁移",
    "国际快递报关证明",
    "话剧演员招募",
    "羽毛球场地预订",
    "给长辈买寿险",
    "白板上的密码",
    "颐和园的船票",
    "比较两台游戏机",
    "下周新电影",
    "商务合作返佣",
    "城市博物馆导览费用",
    "座位抽签结果",
    "广播电台主持人",
    "秋季露天音乐节",
    "哪家医院有夜间急诊",
    "出国签证预约",
    "派对菜单",
    "冲锋衣的尺码",
    "睡眠监测结果",
)


_FROZEN = {
    "holdout": "f50a7039aed811020d2d2ab6af48d0890b302762d44b1b7e84e2f6892414a24d",
    "fresh": "7222eee1797a465a648e0f0283a88c9a37ead6a9f5d94b9afa325c10bb08c22a",
}


def _holdout(app, name):
    data = Path(__file__).with_name(f"recall_{name}.json").read_bytes().replace(b"\r\n", b"\n")
    if sha256(data).hexdigest() != _FROZEN[name]:
        raise ValueError("holdout_changed")
    sample = json.loads(data)
    pairs = sample["pairs"]
    messages = [text for text, _ in pairs] + sample["noise"]
    if name == "fresh":
        # Do not encode relevance via event order or message IDs.
        messages.sort(key=lambda message: sha256(message.encode()).digest())
    app.configure(SCOPE, enabled=True)
    app.grant(SCOPE, ACTOR, {"history.read"})
    app.backfill(
        SCOPE,
        (
            Message(f"h{i}", f"peer{i % 12}", text, NOW - 100_000 + i, author=f"同学{i % 12}")
            for i, text in enumerate(messages)
        ),
    )
    return [("paraphrase", term, text) for text, term in pairs] + [
        ("absent", term, None) for term in sample["absent"]
    ]


def _standard():
    for i, label in enumerate(LABELS):
        short, _, rephrase, _, outside, gone = _case(i, label)
        yield "literal", short[1], short[3]
        yield "paraphrase", rephrase[1], rephrase[3]
        yield "forbidden", outside[1], None
        yield "forbidden", gone[1], None
    for term in NEGATIVE:
        yield "absent", term, None


def measure(app, encoder, probes=None):
    cases = {}
    times = []
    run = {"s": SCOPE.key, "actor": ACTOR, "id": "benchmark", "revision": 1, "anchor": NOW}
    with app.store.read() as db:
        run["through_seq"] = db.execute("SELECT max(seq) FROM events").fetchone()[0]

    if probes is None:
        probes = _standard()
    for kind, term, expected in probes:
        start = perf_counter()
        with app.store.read() as db:
            reply = scene.recall(db, run, {"source": "chat", "query": term}, Sources(run, encoder))
        times.append((perf_counter() - start) * 1000)
        items = reply["items"]
        texts = [m["text"] for m in items]
        assert not any("撤回条目" in body or "外部范围" in body for body in texts)
        cases.setdefault(kind, []).append(
            {
                "term": term,
                "retrieved": len(items),
                "rank": texts.index(expected) + 1 if expected in texts else None,
                "semantic": sum(1 for x in items if x["relation"] == "semantic_lead"),
                "leads_only": bool(items) and not any(item["relation"] == "match" for item in items),
            }
        )

    return {
        "measures": {
            key: {
                "n": len(values),
                "found": sum(r["rank"] is not None for r in values),
                "first": sum(r["rank"] == 1 for r in values),
                "empty": sum(not r["retrieved"] for r in values),
                "offered_similarity": sum(bool(r["semantic"]) for r in values),
                "leads_only": sum(r["leads_only"] for r in values),
            }
            for key, values in cases.items()
        },
        "median_ms": round(median(times), 2),
        "p95_ms": round(sorted(times)[ceil(len(times) * 0.95) - 1], 2),
        "cases": cases,
    }


def evaluate(encoder=None, *, holdout=False, fresh=False):
    if holdout and fresh:
        raise ValueError("select_one_corpus")
    with (
        TemporaryDirectory() as tmp,
        closing(Application(Path(tmp), provider=object(), history_encoder=encoder, clock=lambda: NOW)) as app,
    ):
        if holdout or fresh:
            probes = _holdout(app, "fresh" if fresh else "holdout")
        else:
            seed_app(app)
            probes = None
        lexical = measure(app, None, probes)
        report = {"lexical": lexical}
        if encoder:
            start = perf_counter()
            app.set_history_index(SCOPE, mode="all")
            while indexing.advance(app.store, SCOPE.key, encoder) == "batch":
                pass
            index_seconds = round(perf_counter() - start, 3)
            with app.store.read() as db:
                cnt, size = db.execute(
                    "SELECT count(*),sum(length(vector)) FROM text_vectors WHERE s=?", (SCOPE.key,)
                ).fetchone()
                bytes_on_disk = (
                    db.execute(
                        "SELECT sum(pgsize) FROM dbstat WHERE name IN ('text_vectors','text_vector_scope')"
                    ).fetchone()[0]
                    if db.execute("SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB')").fetchone()[0]
                    else None
                )
            report["index"] = {
                "version": encoder.version,
                "seconds": index_seconds,
                "rows": cnt,
                "vector_bytes": size,
                "pages_bytes": bytes_on_disk,
            }
            if getattr(encoder, "reranker", None) is not None:
                report["index"]["reranker"] = encoder.reranker.version
            report["hybrid"] = measure(app, encoder, probes)
        return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--encoder", type=Path)
    parser.add_argument("--reranker", type=Path, help="Optional pinned local BGE pair scorer")
    parser.add_argument("--output", type=Path)
    corpus = parser.add_mutually_exclusive_group()
    corpus.add_argument("--holdout", action="store_true", help="Run the separate colloquial paraphrase set")
    corpus.add_argument("--fresh", action="store_true", help="New unseen topics with same-domain distractors")
    args = parser.parse_args()
    encoder = None
    if args.reranker and not args.encoder:
        parser.error("--reranker requires --encoder")
    if args.encoder:
        from wechat_agent.v3.recollection.encoder import LocalEncoder
        from wechat_agent.v3.recollection.reranker import LocalReranker

        encoder = LocalEncoder(args.encoder, reranker=LocalReranker(args.reranker) if args.reranker else None)
    report = evaluate(encoder, holdout=args.holdout, fresh=args.fresh)
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {name: {k: v for k, v in metrics.items() if k != "cases"} for name, metrics in report.items()},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
