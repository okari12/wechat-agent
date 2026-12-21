"""Natural language to verified plans and scoped notifications. All inputs are synthetic."""
from __future__ import annotations

import argparse
import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.scheduling.calendar import stamp

from .replay import profile
from .scenarios import FRIDAY


def evaluate(provider):
    now = stamp(FRIDAY - timedelta(hours=1))
    actor = "organizer"
    checks, outcomes, traces = {}, [], []
    grants = {"history.read", "schedule.repeat", "schedule.report", "schedule.watch", "schedule.agent"}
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
        def process(scope):
            rid = app.work_one()
            if not rid:
                return ""
            status = app.status(scope, actor, rid)
            traces.extend(status["trace"])
            outcomes.append(status["reason"])
            packet = app.delivery.claim(scope, "fixture")
            if not packet or not app.delivery.begin(scope, "fixture", packet.attempt):
                return ""
            app.delivery.receipt(scope, "fixture", packet.attempt, "confirmed")
            return packet.text

        def plan(name, prompt, valid, *, ordinary=False):
            scope = Scope("fixture", "group", name)
            app.configure(scope, enabled=True)
            if not ordinary:
                app.grant(scope, actor, grants)
            app.receive(scope, Message("q", actor, prompt, now, True))
            process(scope)
            jobs = app.jobs(scope, actor)
            checks[name] = bool(len(jobs) == 1 and valid(jobs[0])) if valid else not jobs
            return scope

        scope = plan("once", "半小时后提醒我交材料",
                     lambda j: j.rule["kind"] == "at" and j.next_at == now+1800_000 and j.text == "交材料",
                     ordinary=True)
        app.configure(scope, enabled=False)
        scope = plan("interval", "从现在开始，每两小时提醒我喝水",
                     lambda j: j.rule["kind"] == "every" and j.next_at == now+7200_000 and j.text == "喝水")
        app.configure(scope, enabled=False)
        scope = plan("month", "每个月4号早上九点，把上个月的本群消息做成月报长图发到群里",
                     lambda j: j.period == "previous_month" and j.format == "image" and j.rule.get("day") == 4)
        app.configure(scope, enabled=False)
        scope = plan("threshold", "每天当群里当天消息首次超过500条就自动生成当日文字群报",
                     lambda j: j.rule.get("messages_gt") == 500 and j.period == "today" and j.format == "text")
        app.configure(scope, enabled=False)
        scope = plan("event", "请持续留意群里的招聘信息，有新岗位发布就提醒我",
                     lambda j: j.rule["kind"] == "event" and j.rule.get("topic") in ("招聘信息", "新岗位"))
        for i, line in enumerate(("招聘信息好多，真让人眼花缭乱", "我们团队诚邀一名后端同学加入，欢迎投简历")):
            app.receive(scope, Message(f"m{i}", "guest", line, now))
        now += 3000
        text = process(scope)
        checks["event_notice"] = "欢迎投简历" in text and "眼花缭乱" not in text
        app.configure(scope, enabled=False)
        scope = plan("unresolved", "每周五晚上九点，只整理本周群里尚未解决的问题发到本群，没问题就别发",
                     lambda j: j.focus == "unresolved" and j.period == "this_week" and j.next_at == stamp(FRIDAY))
        for i, line in enumerate(("今晚月色真好", "活动海报无法导出，谁能帮我排查一下？")):
            app.receive(scope, Message(f"m{i}", "guest", line, now))
        now = stamp(FRIDAY)
        app.register_due()
        text = process(scope)
        checks["evidence"] = "海报" in text and "月色" not in text
        app.configure(scope, enabled=False)
        plan("quoted_no_write", "“每两小时提醒我喝水”这句话是什么意思？不用真的设置。", None)

    return {"checks": checks, "passed": sum(checks.values()), "actions": outcomes,
            "calls": sum(e["code"] == "model_started" for e in traces),
            "usage": {k: sum(e[k] for e in traces) for k in ("tokens_in", "tokens_out")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--model", required=True)
    endpoint = parser.add_mutually_exclusive_group(required=True)
    endpoint.add_argument("--base-url")
    endpoint.add_argument("--codex-auth", type=Path)
    with closing(provider_for(parser.parse_args())) as provider:
        result = evaluate(provider)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if all(result["checks"].values()) else 1)
