"""Exercise SQLite WAL with concurrent image work. Uses only an isolated synthetic database."""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from io import BytesIO
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.scheduling.calendar import stamp

from .replay import bind
from .scenarios import FRIDAY, MONTHLY

ROOM = Scope("test", "group", "synthetic")
ACTOR = "alice"


def _payload(index):
    from PIL import Image

    buf = BytesIO()
    with Image.new("RGB", (320, 240), (index % 256, index // 256, 77)) as im:
        im.save(buf, format="PNG")
    return buf.getvalue()


def _ack(app):
    delivery = app.delivery
    pkt = delivery.claim(ROOM, "simulator")
    if (
        pkt
        and delivery.begin(ROOM, "simulator", pkt.attempt)
        and delivery.receipt(ROOM, "simulator", pkt.attempt, "confirmed") == "confirmed"
    ):
        return pkt.text
    raise AssertionError("missing synthetic receipt")


def _prepare(app, model, now, runs):
    app.configure(ROOM, enabled=True)
    app.grant(ROOM, ACTOR, {"schedule.repeat", "history.read", "media.read"})
    app.set_media(ROOM, enabled=True)
    for i in range(runs*2+1):
        event = f"picture-{i}"
        data = _payload(i)
        app.receive(ROOM, Message(event, ACTOR, "[图片]", now-1000, kind="image"))
        ticket, = app.media.tickets(ROOM, event)
        app.media.upload(ROOM, ticket["ticket"], data, sha256(data).hexdigest())
    app.set_media(ROOM, enabled=True, indexing="all")
    app.receive(ROOM, Message("evidence", ACTOR, "决定周五提交", now-2000))
    bind(app, ROOM, ACTOR, "report", {"action": "report", "period": "today"})
    bind(
        app,
        ROOM,
        ACTOR,
        "schedule",
        {"action": "create", "trigger": {"kind": "monthly", "day": 4}, "text": "发月报"},
    )
    answers = iter([{"topics": [{"title": "周五提交", "body": "讨论了提交日期", "refs": [1]}], "quotes": []}])
    model.chat = lambda **opts: SimpleNamespace(content=json.dumps(next(answers), ensure_ascii=False))
    report = app.receive(ROOM, Message("report", ACTOR, "总结一下今天", now, addressed=True))
    app.work_one()
    _ack(app)
    app.receive(ROOM, Message("schedule", ACTOR, MONTHLY, now, addressed=True))
    app.work_one()
    _ack(app)
    if not app.report(ROOM, report) or len(app.jobs(ROOM, ACTOR)) != 1:
        raise AssertionError("could not create fixtures")
    return report


def _p95(samples):
    return round(sorted(samples)[ceil(0.95 * len(samples))-1]/1e6, 4)


def exercise(runs=60, *, concurrent):
    if not 1 <= runs <= 240:
        raise ValueError("runs must be in [1, 240]")
    model, now = SimpleNamespace(), [stamp(FRIDAY)]
    with TemporaryDirectory() as temp, closing(Application(
            Path(temp), provider=model, merge_ms=0, clock=lambda: now[0])) as app:
        report = _prepare(app, model, now[0], runs)
        baseline = app.report(ROOM, report)
        wal = Path(str(app.store.path)+"-wal")
        wait, latency, sizes = [], [], []
        original = app.store.write

        @contextmanager
        def measured(*, background=False):
            start = perf_counter_ns()
            with original(background=background) as txn:
                if not background:
                    wait.append(perf_counter_ns()-start)
                yield txn
            sizes.append(wal.stat().st_size)

        confirmed = reports = extra = busy = 0
        with patch.object(app.store, "write", measured), ThreadPoolExecutor(max_workers=1) as executor:
            for i in range(runs):
                now[0] = app.jobs(ROOM, ACTOR)[0].next_at
                index = executor.submit(app.media.reindex, ROOM, batch=2) if concurrent else None
                start = perf_counter_ns()
                message = Message(f"live-{i}", ACTOR, "更新核对", now[0])
                app.receive(ROOM, message)
                app.receive(ROOM, message)
                reports += app.report(ROOM, report) == baseline
                if app.register_due() != 1 or app.register_due():
                    raise AssertionError("duplicate or lost occurrence")
                confirmed += "发月报" in _ack(app)
                extra += app.delivery.claim(ROOM, "simulator") is not None
                latency.append(perf_counter_ns()-start)
                if index:
                    busy += index.result(timeout=10)["state"] == "busy"
        with app.store.read() as db:
            count = db.execute("SELECT COUNT(*) FROM events WHERE s=? AND key LIKE 'live-%'", (ROOM.key,)).fetchone()[0]
        during_load = app.media.status(ROOM)["indexed"]
        with patch("shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            paused = app.media.reindex(ROOM)["state"] == "low_space"
        while app.media.reindex(ROOM, batch=16)["state"] == "batch":
            pass
        return {
            "concurrent": concurrent,
            "events": count,
            "reports": reports,
            "confirmed": confirmed,
            "busy": busy,
            "extra_submissions": extra,
            "low_space": paused,
            "indexed_during_load": during_load,
            "indexed": app.media.status(ROOM)["indexed"],
            "foreground_p95_ms": _p95(latency),
            "write_wait_p95_ms": _p95(wait),
            "wal_peak_bytes": max(sizes),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=60)
    opts = parser.parse_args()
    print(json.dumps([exercise(opts.runs, concurrent=mode) for mode in (False, True)], indent=2))
