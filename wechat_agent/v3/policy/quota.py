"""Per-scope ceilings. The application owns the hard ceiling and all budget reservations."""
from ..contracts import Rejected
from ..persistence.runtime import MODEL_LIMIT
from ..persistence.storage import policy
from ..scheduling.calendar import window
from .budget import COMPACT_TO, SOFT_TOKENS, TURN_TOKENS

MAX_FACTS = 16


def limits(db, s, budget):
    row = db.execute("SELECT personal_facts,shared_facts,max_calls,daily_calls,per_turn "
                     "FROM usage_policy WHERE s=?", (s,)).fetchone()
    if not row:
        return {"personal_facts": MAX_FACTS, "shared_facts": MAX_FACTS, "max_calls": MODEL_LIMIT,
                    "daily_calls": 0, "per_turn": budget.per_turn}
    return dict(row, per_turn=min(row["per_turn"], budget.per_turn))


def facts(db, s, shared):
    row = db.execute("SELECT personal_facts,shared_facts FROM usage_policy WHERE s=?", (s,)).fetchone()
    return row[int(shared)] if row else MAX_FACTS


def configure(db, s, budget, *, personal_facts, shared_facts, max_calls, daily_calls, per_turn):
    policy(db, s)
    fields = (personal_facts, shared_facts, max_calls, daily_calls, per_turn)
    if (any(type(n) is not int for n in fields) or not 0 <= personal_facts <= MAX_FACTS
            or not 0 <= shared_facts <= MAX_FACTS or not 1 <= max_calls <= MODEL_LIMIT
            or not 0 <= daily_calls <= 100_000 or not budget.reserve < per_turn <= budget.per_turn):
        raise Rejected("invalid_limits")
    db.execute("INSERT OR REPLACE INTO usage_policy VALUES(?,?,?,?,?,?)", (s, *fields))


def calls(db, s, now):
    day = window("today", now)[0]
    row = db.execute("SELECT calls FROM daily_usage WHERE s=? AND day=?", (s, day)).fetchone()
    return row[0] if row else 0


def for_run(db, s, budget, run):
    cfg = limits(db, s, budget)
    if run and run["job"]:
        row = db.execute("SELECT snapshot FROM job_authority WHERE s=? AND job=? AND owner=?",
                         (s, run["job"], run["actor"])).fetchone()
        if row:
            import json
            for name, old in json.loads(row[0])["limits"].items():
                if old and (not cfg[name] or old < cfg[name]):
                    cfg[name] = old
    return cfg


def remaining(db, s, now, budget, used, *, run=None):
    cfg = for_run(db, s, budget, run)
    left = cfg["max_calls"] - used
    if cfg["daily_calls"]:
        left = min(left, cfg["daily_calls"] - calls(db, s, now))
    if budget.rates.global_daily_calls:
        day = window("today", now)[0]
        total = db.execute("SELECT coalesce(sum(calls),0) FROM daily_usage WHERE day=?", (day,)).fetchone()[0]
        left = min(left, budget.rates.global_daily_calls - total)
    return left


def plan(db, run, now, budget, used):
    """Keep the last slice for selection and a reply. A soft close never fabricates a call."""
    left = remaining(db, run["s"], now, budget, used, run=run)
    if not used:
        return left, False
    spent = _reserved(db, run)
    remaining_tokens = for_run(db, run["s"], budget, run)["per_turn"] - spent
    soft = spent >= SOFT_TOKENS or remaining_tokens <= min(TURN_TOKENS - SOFT_TOKENS, budget.per_turn // 6)
    if remaining_tokens < min(spent / used, COMPACT_TO) + 2 * budget.reserve:
        left = min(left, 1)
    return left, soft


def _reserved(db, run):
    row = db.execute("SELECT reserved FROM run_budget WHERE s=? AND run=?", (run["s"], run["id"])).fetchone()
    return row[0] if row else 0


def headroom(db, run, budget):
    return for_run(db, run["s"], budget, run)["per_turn"] - _reserved(db, run)


def can_review(db, run, now, budget, *, select=False, visual=False, units=None):
    """Keep room for at least one minimal reply, plus explicit selection when required."""
    needed = 2 + int(select)
    if remaining(db, run["s"], now, budget, run["model_calls"], run=run) < needed:
        return False
    floor = budget.estimate("", '{"messages":[],"tools":[]}')
    if type(floor) is not int or floor <= 0:
        return False
    current = units if units is not None else floor + (4096 if visual else 0)
    minimum = current + (needed - 1) * floor + needed * budget.reserve
    return headroom(db, run, budget) >= minimum


def reserve(db, run, now, budget, units):
    s = run["s"]
    cfg = for_run(db, s, budget, run)
    if run["model_calls"] >= cfg["max_calls"]:
        raise Rejected("model_limit")
    reserve_call(db, s, now, cfg)
    budget.charge(db, s, run["id"], units, limit=cfg["per_turn"])


def reserve_call(db, s, now, cfg):
    if cfg["daily_calls"] and calls(db, s, now) >= cfg["daily_calls"]:
        raise Rejected("daily_limit")
    day = window("today", now)[0]
    db.execute("INSERT INTO daily_usage VALUES(?,?,1) ON CONFLICT(s,day) DO UPDATE SET calls=calls+1", (s, day))
