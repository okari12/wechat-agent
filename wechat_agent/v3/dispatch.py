"""Stage durations from persisted run events. Missing endpoints stay unreported."""

from contextvars import ContextVar

connection_wait = ContextVar("connection_wait", default=None)


def timings(events, *, committed, confirmed):
    result = {}
    waiting = ready = claimed = paused = queued = receipt = None
    starts = {}
    for event in events:
        stage, code, at = event["stage"], event["code"], event["at"]
        if stage == "dispatch" and code == "connection_wait":
            waiting = at
        elif stage == "dispatch" and code == "permitted" and waiting is not None:
            result["connection_wait"] = result.get("connection_wait", 0) + max(0, at - waiting)
            waiting = None
        elif stage == "dispatch" and code == "ready":
            ready = at
        elif stage == "run":
            if code == "claimed" and claimed is None:
                claimed = at
                if ready is not None:
                    result["queue"] = max(0, at - ready)
            elif code.startswith("waiting_"):
                paused = at
            elif code == "resumed" and paused is not None:
                result["suspended"] = result.get("suspended", 0) + max(0, at - paused)
                paused = None
            if committed and claimed is not None:
                result["claim_to_commit"] = max(0, at - claimed)
        elif code == "model_started":
            # Overlapping attempts in the same stage cannot be paired by timestamp.
            starts[stage] = None if stage in starts else at
        elif code.startswith("model_") and stage in starts:
            start = starts[stage]
            if start is not None:
                del starts[stage]
                result["model"] = result.get("model", 0) + max(0, at - start)
                if code in ("model_finished", "model_incomplete") and claimed is not None:
                    result.setdefault("claim_to_first_response", max(0, at - claimed))
        elif stage == "delivery":
            if code == "enqueued" and queued is None:
                queued = at
            elif code == "confirmed":
                receipt = at
    if confirmed and queued is not None and receipt is not None:
        result["delivery"] = max(0, receipt - queued)
    return result


def summarize(statuses):
    """Nearest-rank percentiles in milliseconds across authorized run statuses."""
    samples = {}
    for status in statuses:
        for stage, elapsed in status.get("timings_ms", {}).items():
            samples.setdefault(stage, []).append(elapsed)
    report = {}
    for stage, times in samples.items():
        times.sort()
        n = len(times)
        report[stage] = {
            "count": n,
            "p50": times[(n - 1) // 2],
            "p95": times[(95 * n - 1) // 100],
            "max": times[-1],
        }
    return report
