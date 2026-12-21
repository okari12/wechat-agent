"""T03 and T06 with a virtual calendar, labelled synthetic messages and local delivery."""

import argparse
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.scheduling.calendar import stamp

from .notices import POSITIVE, TOPIC, batches
from .scenarios import CN, FRIDAY

ROOM = Scope("fixture", "group", "studio")
ACTOR = "organizer"


def take(app, result="confirmed"):
    d = app.delivery
    packet = d.claim(ROOM, "local")
    if packet:
        if not d.begin(ROOM, "local", packet.attempt) or d.receipt(ROOM, "local", packet.attempt, result) != result:
            raise AssertionError("receipt_failed")
        return packet.text
    return None


class Reference:
    """Test the scorer and the real delivery pipeline independently of semantic quality."""

    def chat(self, *, messages, **kwargs):
        data = json.loads(messages[0]["content"])
        selected = [ref for ref, text in data["sources"] if text in POSITIVE]
        return SimpleNamespace(content=json.dumps({"matches": selected}))


def monthly():
    clock = stamp(FRIDAY)
    stats = {
        "planned": 120,
        "on_time": 0,
        "recovered": 0,
        "skipped": 0,
        "expired": 0,
        "uncertain": 0,
        "registered": 0,
        "attempts": 0,
        "confirmed": 0,
        "duplicates": 0,
        "missing": 0,
        "early": 0,
        "model_calls": 0,
    }
    with TemporaryDirectory() as folder:

        def open_service():
            return Application(Path(folder), provider=None, merge_ms=0, clock=lambda: clock)

        app = open_service()
        try:
            app.configure(ROOM, enabled=True)
            app.grant(ROOM, ACTOR, {"schedule.repeat"})
            app.manage(
                ROOM, ACTOR, "monthly", {"action": "create", "trigger": {"kind": "monthly", "day": 4}, "text": "发月报"}
            )
            for i in range(stats["planned"]):
                mode = ("on_time", "late", "skip", "expired", "unknown", "restart")[i % 6]
                due = stamp(datetime(2027 + i // 12, 1 + i % 12, 4, 9, tzinfo=CN))
                clock = due - 1
                [job] = app.jobs(ROOM, ACTOR)
                if job.next_at != due:
                    raise AssertionError(f"calendar_error:{i}")
                if mode == "skip":
                    app.manage(ROOM, ACTOR, f"skip-{i}", {"action": "skip", "ref": job.ref})
                stats["early"] += app.register_due()
                clock = due + {"late": 120_000, "expired": 901_000}.get(mode, 0)
                stats["registered"] += app.register_due()
                if mode == "restart":
                    app.close()
                    app = open_service()
                stats["duplicates"] += app.register_due()
                result = "uncertain" if mode == "unknown" else "confirmed"
                text = take(app, result)
                if mode in ("expired", "skip"):
                    if text:
                        stats["duplicates"] += 1
                    else:
                        stats["expired" if mode == "expired" else "skipped"] += 1
                elif not text or "发月报" not in text:
                    stats["missing"] += 1
                else:
                    stats["on_time" if clock == due else "recovered"] += 1
                    stats[result] += 1
                stats["duplicates"] += int(take(app) is not None)
            with app.store.read() as db:
                stats["attempts"] = db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
                stats["model_calls"] = db.execute("SELECT coalesce(sum(model_calls),0) FROM runs").fetchone()[0]
                if (
                    db.execute("SELECT COUNT(*) FROM runs WHERE reason='missed_window'").fetchone()[0]
                    != stats["expired"]
                ):
                    raise AssertionError("missing_expiry_evidence")
                if db.execute("SELECT COUNT(*) FROM exceptions").fetchone()[0] != stats["skipped"]:
                    raise AssertionError("missing_skip_evidence")
        finally:
            app.close()
    return stats


def evaluate(provider):
    clock = stamp(FRIDAY)
    stats = {
        "cases": 0,
        "expected": 0,
        "batches": 0,
        "calls": 0,
        "packets": 0,
        "correct_notices": 0,
        "misses": 0,
        "false_positives": 0,
        "failed_batches": 0,
        "silent_batches": 0,
        "duplicates": 0,
        "idle_calls": 0,
        "unexpected_packets": 0,
        "errors": [],
        "tokens_in": 0,
        "tokens_out": 0,
    }
    with (
        TemporaryDirectory() as folder,
        closing(Application(Path(folder), provider=provider, merge_ms=0, clock=lambda: clock)) as app,
    ):
        app.configure(ROOM, enabled=True)
        app.grant(ROOM, ACTOR, {"history.read", "schedule.watch"})
        app.set_watch_policy(ROOM, daily_checks=24, max_daily=20, cooldown_s=30)
        app.manage(ROOM, ACTOR, "watch", {"action": "create", "trigger": {"kind": "event", "topic": TOPIC}})
        app.backfill(ROOM, [Message("earlier", "bob", POSITIVE[0], clock)])
        for batch, items in enumerate(batches(), 1):
            stats["batches"] += 1
            stats["cases"] += len(items)
            for i, body in enumerate(items):
                event = Message(f"case-{batch}-{i}", "bob", body, clock)
                app.receive(ROOM, event)
                app.receive(ROOM, event)
            clock += 2500
            rid = app.work_one()
            selected = set()
            if rid:
                status = app.status(ROOM, ACTOR, rid)
                for item in status["trace"]:
                    stats["calls"] += item["code"] == "model_started"
                    for key in ("tokens_in", "tokens_out"):
                        stats[key] += item[key]
                if status["reason"] == "no_match" and status["state"] == "silent":
                    stats["silent_batches"] += 1
                elif status["reason"] != "watch" or status["state"] != "committed":
                    stats["failed_batches"] += 1
            else:
                stats["failed_batches"] += 1
            if notice := take(app):
                stats["packets"] += 1
                lines = notice.splitlines()[1:]
                selected = {i for i, text in enumerate(items) if any(line.endswith("  " + text) for line in lines)}
                if len(lines) != len(selected):
                    stats["unexpected_packets"] += 1
            for i, text in enumerate(items):
                stats["expected"] += text in POSITIVE
                if i in selected and text in POSITIVE:
                    stats["correct_notices"] += 1
                elif (i in selected) != (text in POSITIVE):
                    cause = "misses" if text in POSITIVE else "false_positives"
                    stats[cause] += 1
                    stats["errors"].append([batch, i + 1, cause])
            clock += 31_000
            for _ in range(3):
                app.register_due()
                extra = app.work_one()
                if extra:
                    stats["idle_calls"] += sum(
                        t["code"] == "model_started" for t in app.status(ROOM, ACTOR, extra)["trace"]
                    )
                stats["duplicates"] += int(take(app) is not None)
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--model")
    endpoint = parser.add_mutually_exclusive_group()
    endpoint.add_argument("--base-url")
    endpoint.add_argument("--codex-auth", type=Path)
    args = parser.parse_args()
    if args.live and not (args.model and (args.base_url or args.codex_auth)):
        parser.error("--live requires a model and an endpoint")
    if args.live:
        with closing(provider_for(args)) as model:
            measured = evaluate(model)
    else:
        measured = evaluate(Reference())
    print(
        json.dumps(
            {"monthly": monthly(), "watch": measured, "model": args.model if args.live else "reference"}, indent=2
        )
    )
