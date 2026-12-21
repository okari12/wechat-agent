"""Deterministic local rehearsal. No real model, adapter, account, bot or timers."""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.persistence.runtime import check_lease, inputs
from wechat_agent.v3.policy import egress
from wechat_agent.v3.reporting.reports import Evidence, clean, select
from wechat_agent.v3.runner import Runner
from wechat_agent.v3.scheduling import jobs, reminder_time
from wechat_agent.v3.scheduling.calendar import display, stamp

from .baseline import measure
from .scenarios import DATA, FRIDAY, MONDAY, MONTHLY, WEEKLY, history

SCOPE = Scope("demo", "group", "sample")
ACTOR = "alice"
TOPICS = [
    {"title": "带空格的路径能导出了", "body": "周二定位到问题出在目录名。周三更换输出目录后，中文文件名和带空格的路径都能正常导出，"
     "24 份文件的数量也对上了。", "refs": [1, 4, 6, 7, 8]},
    {"title": "同名文件检查通过", "body": "周四有人担心文件被直接覆盖。周五复测了重复文件、覆盖选项和原来出错的路径，"
     "确认可以关闭这个问题。", "refs": [9, 10, 12, 13, 14]},
    {"title": "周一核对使用说明", "body": "大家希望补上导出步骤和同名文件的处理方法。有人认领了文档，"
     "周一还会有人照着说明再试一次。", "refs": [15, 16, 17, 18]},
]


def profile(provider, *, images=False):
    """Synthetic evaluators exercise actual local function calls, never hosted services."""
    return NativeRead(
        getattr(provider, "protocol", "responses"),
        getattr(provider, "meter_model", "fixture"),
        image_in=images,
        actions=True,
        chat_continuation=getattr(provider, "chat_continuation", False),
    )


def _check_order(run, event, order):
    """Validate an offline service fixture against the same calendar and source spans."""
    body = event["body"]
    if not run["request_key"].startswith(("event:", "voice:")) or event.get("reply_to") or egress.indirect_order(body) or egress.unquoted(body) != body:
        raise Rejected("missing_authorization")
    rule = order.get("trigger", {})
    if rule.get("kind") == "event":
        topic = rule.get("topic")
        if not isinstance(topic, str) or topic not in body or "提醒" not in body:
            raise Rejected("invalid_topic")
    elif rule.get("kind") == "condition":
        if str(rule.get("messages_gt")) not in body or ("今天" in body) != bool(rule.get("today_only")):
            raise Rejected("missing_authorization")
    else:
        reminder_time.verify(body, rule, run["anchor"])


@dataclass(frozen=True)
class ServiceRunner(Runner):
    """Offline service fixtures only. No inference, model output or simulated tool choice."""

    orders: dict = field(default_factory=dict)

    def _command(self, turn, run):
        bound = super()._command(turn, run)
        if bound or run.get("read") or not run["request_key"].startswith(("event:", "voice:")):
            return bound
        with turn.store.read() as db:
            now = turn.clock()
            check_lease(db, run, now)
            events = inputs(db, run)
            args = self.orders.get((run["s"], run["actor"], events[-1]["key"]))
            if not args:
                return None
            if sum(len(e["body"]) for e in events) > 2000:
                raise Rejected("input_budget")
            action = args["action"]
            self.actions.require(db, run, action)
            if events[0].get("binding") and action != "inspect":
                raise Rejected("clarify")
            if action == "create":
                _check_order(run, events[-1], args)
                if "text" in args:
                    text = args["text"]
                    if not isinstance(text, str) or clean(text, 200) != text or not any(text in e["body"] for e in events):
                        raise Rejected("invalid_reminder")
            if action in jobs.JOB_ACTIONS and "ref" in args and not any(
                job.ref == args["ref"] for job in jobs.owned(db, run["s"], run["actor"])
            ):
                raise Rejected("stale_job")
            return dict(args)


def bind(app, scope, actor, event, args):
    """Pin the input to a single service, like a direct UI command. Never used in agent evaluation."""
    if not isinstance(app.runner, ServiceRunner):
        app.runner = ServiceRunner(**vars(app.runner))
    app.runner.orders[scope.key, actor, event] = args


class Script:
    def __init__(self):
        self.responses = []
        self.stages = []

    def chat(self, *, instructions, messages, tools, timeout_s):
        data = json.loads(messages[0]["content"])
        self.stages.append("analysis" if isinstance(data, list) else "intent")
        if not self.responses:
            raise AssertionError("unexpected model request")
        return SimpleNamespace(content=json.dumps(self.responses.pop(0), ensure_ascii=False))


def rehearsal(root, png=None):
    model = Script()
    now = [stamp(FRIDAY - timedelta(hours=1))]
    result = {}

    def create():
        return Application(root, provider=model, merge_ms=0, clock=lambda: now[0])

    def send():
        pkt = app.delivery.claim(SCOPE, "mock")
        if not pkt or not app.delivery.begin(SCOPE, "mock", pkt.attempt):
            raise AssertionError("missing packet or invalid submission")
        if app.delivery.receipt(SCOPE, "mock", pkt.attempt, "confirmed") != "confirmed":
            raise AssertionError("invalid receipt")
        return pkt

    def ask(key, body, service, *answers):
        bind(app, SCOPE, ACTOR, key, service)
        model.responses.extend(answers)
        run = app.receive(SCOPE, Message(key, ACTOR, body, now[0], addressed=True))
        if app.work_one() != run or model.responses:
            raise AssertionError("wrong model path")
        return run, send()

    app = create()
    try:
        app.configure(SCOPE, enabled=True)
        app.grant(SCOPE, ACTOR, {"schedule.repeat", "schedule.report", "history.read"})
        for i, (day, hour, author, text) in enumerate(DATA):
            at = MONDAY + timedelta(days=day, hours=hour, minutes=i + 1)
            app.receive(SCOPE, Message(f"message-{i}", author, text, stamp(at), author=author))
        for i, (kind, text) in enumerate([("image", "[图片]"), ("sticker", "[表情]"), ("sticker", "[表情]"),
                                           ("card", "导出步骤说明")]):
            at = MONDAY + timedelta(days=6, hours=19, minutes=i + 1)
            app.receive(SCOPE, Message(f"extra-{i}", "甲", text, stamp(at), author="甲", kind=kind))
        run, _ = ask("first", "把上周的讨论整理一下", {"action": "report", "period": "previous_week"},
                         {"topics": TOPICS, "quotes": [7, 17]})
        rendered, output = ask("second", "照着刚才的内容做成长图", {"action": "render", "theme": "paper"})
        report = app.report(SCOPE, run)
        if not report or app.report(SCOPE, rendered) != report or model.stages.count("analysis") != 1:
            raise AssertionError("failed to reuse validated report")
        result["manual"] = {"total": report["total"], "topics": len(report["topics"]),
                            "analysis_calls": 1, "delivery": output.kind}
        if png:
            if output.kind != "image":
                raise RuntimeError("PNG needs Pillow and a Chinese font")
            with png.open("xb") as handle:
                handle.write((root / output.asset).read_bytes())
        ask("weekly", WEEKLY, {"action": "create", "period": "this_week", "format": "image",
                               "trigger": {"kind": "weekly", "weekday": 5, "hour": 21}})
        for i, at in enumerate([stamp(MONDAY + timedelta(days=7)), stamp(FRIDAY) - 1,
                                stamp(FRIDAY), stamp(FRIDAY) + 300000]):
            app.receive(SCOPE, Message(f"boundary-{i}", "bob", "校对结果已完成", at))
        now[0] = stamp(FRIDAY) + 600000
        if app.register_due() != 1:
            raise AssertionError("timer was not claimed")
        app.close()
        app = create()
        model.responses.append({"topics": [{"title": "校对", "body": "校对结果已完成", "refs": [1, 2]}]})
        timed = app.work_one()
        weekly = app.report(SCOPE, timed)
        if weekly["total"] != 2 or weekly["end"] != stamp(FRIDAY) or app.register_due():
            raise AssertionError("schedule window or replay drift")
        result["weekly"] = {"total": weekly["total"], "cutoff": display(weekly["end"]), "delivery": send().kind}
        ask("monthly", MONTHLY, {"action": "create", "trigger": {"kind": "monthly", "day": 4}, "text": "发月报"})
        monthly = next(j for j in app.jobs(SCOPE, ACTOR) if not j.period)
        ask("edit", "改五号吧", {"action": "edit", "ref": monthly.ref, "changes": {"day": 5}})
        job = next(j for j in app.jobs(SCOPE, ACTOR) if not j.period)
        if job.id != monthly.id or job.revision != 2:
            raise AssertionError("calendar edit created a duplicate")
        ask("skip", "下个月跳过一次", {"action": "skip", "ref": job.ref})
        revised = next(j for j in app.jobs(SCOPE, ACTOR) if not j.period)
        calls = len(model.stages)
        now[0] = revised.next_at
        app.register_due()
        if "发月报" not in send().text or app.register_due() or len(model.stages) != calls:
            raise AssertionError("invalid fixed reminder")
        result["monthly"] = {"original": display(monthly.next_at), "edited": display(job.next_at),
                             "skipped_to": display(revised.next_at), "model_calls_at_trigger": len(model.stages) - calls}
        return result
    finally:
        app.close()


def compare(png=None):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        old = measure(root)
        new = {}
        for skewed in (False, True):
            evidence = select(Evidence(*r) for r in history(skewed))
            new["skewed" if skewed else "uniform"] = {
                "total": evidence.total, "people": evidence.people, "sample": len(evidence.rows),
                "dates": [int(d[-2:]) for d, _, n in evidence.coverage if n],
            }
        new.update(rehearsal(root, png))
        return {"control_v2": old, "candidate_v3": new}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--png", type=Path, help="write the synthetic PNG to a new file")
    print(json.dumps(compare(parser.parse_args().png), indent=2, ensure_ascii=False))
