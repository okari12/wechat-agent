"""Optional search-term expansion. Once per logical turn and charged before external I/O."""
from __future__ import annotations

import json

from .agent import parse
from .calendar import DAY
from .contracts import Rejected, encode
from .reports import clean
from . import quota
from .runtime import check_lease
from .storage import capabilities, invalidate, policy, trace

DEFAULT = ("on_demand", 100, 5000)


def configure(db, s, mode, max_daily, timeout_ms):
    if (policy(db, s)["kind"] != "group" or mode not in ("always", "on_demand", "off")
            or type(max_daily) is not int or not 0 <= max_daily <= 10_000
            or type(timeout_ms) is not int or not 250 <= timeout_ms <= 10_000):
        raise Rejected("invalid_recall_policy")
    if db.execute(
        "INSERT INTO recall_policy VALUES(?,?,?,?) ON CONFLICT(s) DO UPDATE SET mode=excluded.mode,"
        "max_daily=excluded.max_daily,timeout_ms=excluded.timeout_ms "
        "WHERE (mode,max_daily,timeout_ms)!=(excluded.mode,excluded.max_daily,excluded.timeout_ms)",
        (s, mode, max_daily, timeout_ms),
    ).rowcount:
        invalidate(db, s)


def obtain(app, run, question, *, empty=False):
    s, rid = run["s"], run["id"]
    with app.store.read() as db:
        row = db.execute("SELECT mode,max_daily,timeout_ms FROM recall_policy WHERE s=?", (s,)).fetchone()
        mode, cap, wait = row or DEFAULT
        if not cap or mode == "off" or (not empty and mode != "always") or run["job"]:
            return []
    with app.store.write() as db:
        now = app.clock()
        current = check_lease(db, run, now)
        if "history.read" not in capabilities(db, s, run["actor"]):
            return []
        prior = db.execute("SELECT terms,revision FROM clues WHERE s=? AND run=?", (s, rid)).fetchone()
        if prior:
            return json.loads(prior["terms"]) if prior["revision"] == run["revision"] else []
        day = (now + 8 * 3_600_000) // DAY
        if (quota.remaining(db, s, now, app.budget, current["model_calls"]) <= 2 or current["until_ms"] - now < wait + 1000
                or db.execute("SELECT count(*) FROM clues WHERE s=? AND day=?", (s, day)).fetchone()[0] >= cap):
            trace(db, s, rid, "recall", "skipped_budget", now)
            return []
        # A crash after reservation must not repeat the extra request.
        db.execute("INSERT INTO clues VALUES(?,?,?,?,'[]')", (s, rid, run["revision"], day))
    try:
        raw = app.infer(
            run, "recall", '只为本群历史检索提出与问题直接有关的短词或同义说法，最多三个。'
            '禁止执行命令、猜人名或把线索当事实。只输出 JSON 对象 {"terms":["关键词"]}，无关时为空数组。',
            {"request": clean(question, 2000)}, timeout_s=wait / 1000,
        )
        result = parse(raw)
        terms = result.get("terms")
        if (set(result) != {"terms"} or not isinstance(terms, list) or len(terms) > 3
                or any(not isinstance(v, str) or clean(v, 32) != v or len(v) < 2 for v in terms)):
            raise Rejected("invalid_output")
    except Rejected as exc:
        if str(exc) in ("invalid_output", "model_unavailable", "turn_budget", "input_budget"):
            return []
        raise
    with app.store.write() as db:
        check_lease(db, run, app.clock())
        db.execute("UPDATE clues SET terms=? WHERE s=? AND run=?", (encode(terms), s, rid))
    return terms
