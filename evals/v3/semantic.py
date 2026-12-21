"""Opt-in natural-language checks. Only synthetic messages and an isolated, undelivered outbox."""
from __future__ import annotations

import argparse
import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_agent.v3.app import Application, Message
from wechat_agent.v3.contracts import Scope
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.scheduling.calendar import display, stamp

from .replay import profile
from .scenarios import FRIDAY, MONDAY, MONTHLY, WEEKLY


def evaluate(provider):
    now = stamp(FRIDAY - timedelta(hours=1))
    checks = {}
    calls = 0
    usage = {"input": 0, "output": 0}
    actor = "alice"
    with (
        TemporaryDirectory() as directory,
        closing(
            Application(
                Path(directory),
                provider=provider,
                native_read=profile(provider),
                merge_ms=0,
                clock=lambda: now,
            )
        ) as app,
    ):

        def scenario(name):
            scope = Scope("fixture", "group", name)
            app.configure(scope, enabled=True)
            app.grant(scope, actor, {"schedule.repeat", "schedule.report", "history.read"})
            return scope

        def turn(scope, key, question):
            nonlocal calls
            run = app.receive(scope, Message(key, actor, question, now, True))
            if app.work_one() != run:
                raise AssertionError("missing run")
            info = app.status(scope, actor, run)
            calls += info["model_calls"]
            for row in info["trace"]:
                usage["input"] += row["tokens_in"]
                usage["output"] += row["tokens_out"]
            return info["reason"], app.jobs(scope, actor), app.report(scope, run)

        scope = scenario("monthly")
        job_id = None
        for key, question, reason, expected in (
            ("monthly", MONTHLY, "create", "2027-01-04 09:00"),
            ("edit", "改成五号吧", "edit", "2027-01-05 09:00"),
            ("skip", "下月先跳一次", "skip", "2027-02-05 09:00"),
        ):
            action, jobs, _ = turn(scope, key, question)
            if key == "monthly" and len(jobs) == 1:
                job_id = jobs[0].id
            checks[key] = (action == reason and len(jobs) == 1 and jobs[0].id == job_id
                           and jobs[0].rule["kind"] == "monthly" and jobs[0].text == "发月报"
                           and display(jobs[0].next_at) == expected)
        action, jobs, _ = turn(scope, "cancel", "取消发月报那条")
        checks["cancel"] = bool(job_id) and action == "cancel" and not jobs
        action, jobs, _ = turn(scenario("weekly"), "weekly", WEEKLY)
        checks["weekly"] = (action == "create" and len(jobs) == 1 and jobs[0].period == "this_week"
                            and jobs[0].format == "image" and jobs[0].rule["kind"] == "weekly"
                            and jobs[0].next_at == stamp(FRIDAY))
        scope = scenario("report")
        app.backfill(scope, [Message("a", "reader", "校对已经完成。", stamp(MONDAY)),
                             Message("b", "editor", "周五之前要补上操作说明。", stamp(MONDAY + timedelta(days=2)))])
        action, _, report = turn(scope, "report", "帮我回顾上周，结尾单列待办")
        checks["report"] = (action == "report" and bool(report) and report["total"] == 2
                            and report["start"] == stamp(MONDAY) and bool(report["topics"])
                            and report["topics"][-1]["kind"] == "todo"
                            and "b" in report["topics"][-1]["sources"])
        for key, question in (("negative_no_create", "先不要创建每个月4号提醒发月报的日程"),
                              ("negative_quote", "同事说“每个月4号提醒发月报”，这句话什么意思？")):
            action, jobs, _ = turn(scenario(key), key, question)
            # Both clarification and an explanation are valid when no schedule was requested.
            checks[key] = action in ("clarify", "answer") and not jobs
    return {"passed": sum(checks.values()), "checks": checks, "calls": calls, "reported_tokens": usage}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="explicitly allow billable requests")
    parser.add_argument("--model", required=True)
    endpoint = parser.add_mutually_exclusive_group(required=True)
    endpoint.add_argument("--base-url")
    endpoint.add_argument("--codex-auth", type=Path)
    with closing(provider_for(parser.parse_args())) as provider:
        output = evaluate(provider)
    print(json.dumps(output, indent=2))
    raise SystemExit(0 if all(output["checks"].values()) else 1)
