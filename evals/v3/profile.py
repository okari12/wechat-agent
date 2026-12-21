"""Local V2/V3 report retrieval benchmark. Synthetic rows, warm reads, no network."""
from __future__ import annotations

import argparse
import json
import tracemalloc
from contextlib import closing
from datetime import timedelta
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from wechat_agent.storage.db import Database
from wechat_agent.storage.group_history import GroupHistory
from wechat_agent.v3.app import Application, Message
from wechat_agent.v3.context.history import selected, timeline
from wechat_agent.v3.reporting.reports import Evidence, select_index
from wechat_agent.v3.scheduling.calendar import stamp

from .replay import ACTOR, SCOPE, Script
from .scenarios import FRIDAY, MONDAY, history


def _measure(op, n, total_chars):
    initial = op()
    if initial.total != 4200 or initial.people != 12 or initial.characters != total_chars:
        raise AssertionError("benchmark inputs disagree")
    tracemalloc.start()
    try:
        op()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    durations = []
    for _ in range(n):
        start = perf_counter()
        op()
        durations.append((perf_counter() - start) * 1000)
    return {"median_ms": round(median(durations), 2), "p95_ms": round(sorted(durations)[ceil(0.95 * n) - 1], 2),
            "traced_python_peak_mib": round(peak / (1024 * 1024), 3)}


def profile(n=20):
    if not 3 <= n <= 200:
        raise ValueError("choose 3 to 200 runs")
    body = "甲乙丙丁" * 512
    chars = len(body) * 4200
    source = list(history(True))
    monday = MONDAY.timestamp()
    end = (MONDAY + timedelta(days=7)).timestamp()
    results = {"reads": n, "rows": 4200, "characters_per_row": len(body)}
    with TemporaryDirectory() as work:
        root = Path(work)
        with closing(Database(root / "control.db")) as db:
            with db.transaction() as conn:
                conn.executemany(
                    "INSERT INTO group_messages(scope_id,event_id,sender_id,sender_name,content,created_at)"
                    " VALUES('group:profile',?,?,?,?,?)",
                    ((key, actor, actor, body, at / 1000) for key, actor, _, at in source),
                )
            old = GroupHistory(db, "group:profile")
            with patch("time.time", return_value=end):
                results["v2_retrieval"] = _measure(lambda: old.report(monday), n, chars)
        model = Script()
        now = stamp(FRIDAY)
        with closing(Application(root, provider=model, merge_ms=0, clock=lambda: now)) as app:
            app.configure(SCOPE, enabled=True)
            app.grant(SCOPE, ACTOR, {"history.read"})
            app.backfill(SCOPE, (Message(key, actor, body, at) for key, actor, _, at in source))
            scope = SCOPE.key

            def read():
                with app.store.read() as db:
                    index = timeline(db, scope, int(monday * 1000), int(end * 1000), len(source))
                    return select_index(index, lambda ids: (Evidence(*row) for row in selected(db, scope, ids)))

            results["v3_retrieval"] = _measure(read, n, chars)
            model.responses.extend([{"action": "report", "period": "previous_week"}, {}])
            run = app.receive(SCOPE, Message("report", ACTOR, "总结上周", now, True))
            tracemalloc.start()
            try:
                if app.work_one() != run:
                    raise AssertionError("missing report")
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            if app.report(SCOPE, run)["characters"] != chars:
                raise AssertionError("incorrect totals")
            results["v3_text_turn_traced_python_peak_mib"] = round(peak / (1024 * 1024), 3)
    return results


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--runs", type=int, default=20)
    print(json.dumps(profile(args.parse_args().runs), indent=2))
