"""Fixed-response comparison. A local confirmation is a simulated device acknowledgement."""

from collections import Counter
from math import ceil

KINDS = ("chat", "tools", "links", "media", "reports")
FLOOR = 20
BASELINE = "c0af6fbbda97e69e9f4835826cc7d8dafd27b6c1"
FIXTURE = "fixed-turns-2"


def percentile(values):
    ordered = sorted(values)
    if len(ordered) >= FLOOR:
        return round(ordered[ceil(len(ordered) * 0.95) - 1], 4)
    return None


def summarize(rows):
    total = len(rows)
    confirmed = [r for r in rows if r["confirmed"]]
    count = len(confirmed)

    def per(name):
        return round(sum(item[name] for item in rows) / count, 2) if count >= FLOOR else None

    return {
        "count": total,
        "confirmed": count,
        "passed": sum(item["ok"] for item in rows),
        "failures": dict(Counter(item["failure"] for item in rows if not item["ok"])),
        "rate": round(count / total, 4) if total >= FLOOR else None,
        "p95_ms": percentile(r["ms"] for r in confirmed),
        "begin_p95_ms": percentile(r["begin_ms"] for r in rows),
        "inputs_per_confirmation": per("inputs"),
        "outputs_per_confirmation": per("outputs"),
        "calls": sum(item["calls"] for item in rows),
        "images": sum(item["images"] for item in rows),
        "failed_cases": [item["case_id"] for item in rows if not item["ok"]],
    }


def compare(baseline, candidate):
    ids = {r["case_id"] for r in baseline}
    if not ids or len(ids) != len(baseline) or len(ids) != len(candidate) or ids != {r["case_id"] for r in candidate}:
        raise ValueError("unpaired_cases")
    old, new = summarize(baseline), summarize(candidate)
    lost = {r["case_id"] for r in baseline if r["ok"]} - {r["case_id"] for r in candidate if r["ok"]}
    regressions = ["behavior"] if lost else []
    if new["confirmed"] < old["confirmed"]:
        regressions.append("delivery")
    for name in ("p95_ms", "inputs_per_confirmation", "outputs_per_confirmation", "begin_p95_ms", "calls"):
        if old[name] is not None and new[name] is not None and new[name] > old[name]:
            regressions.append(name)
    return {
        "baseline": old,
        "candidate": new,
        "regressions": regressions,
        "lost": sorted(lost),
        "insufficient": min(old["confirmed"], new["confirmed"]) < FLOOR,
    }
