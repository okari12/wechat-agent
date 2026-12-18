"""Deterministic local rehearsal. No real model, adapter, account, bot or timers."""
from __future__ import annotations

import argparse
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.calendar import stamp, display
from wechat_agent.v3.reports import Evidence, select

from .baseline import measure
from .scenarios import FRIDAY, MONDAY, MONTHLY, WEEKLY, history

SCOPE = Scope("demo", "group", "sample")
ACTOR = "alice"
# Source numbers refer to chronological text and share cards. Media contributes to totals only.
DATA = (
    (0, 9, "甲", "周五前先把导出流程走一遍，谁来测中文文件名？"),
    (0, 9, "乙", "我测一下带空格的路径。"),
    (0, 10, "丙", "我负责核对导出后的数量。"),
    (1, 18, "乙", "我复现了，目录里带空格时导出失败。"),
    (1, 18, "甲", "把目录名和文件名分开测一下。"),
    (1, 18, "乙", "文件名用中文没问题，确实是目录名。"),
    (2, 11, "甲", "换了输出目录，中文和空格都能正常导出了。"),
    (2, 15, "丙", "这次导出了 24 份，数量也对得上。"),
    (3, 9, "丁", "同名文件会不会直接覆盖？"),
    (3, 10, "乙", "先别关问题，等周五再测一次。"),
    (4, 17, "甲", "新版本已经放到原来的地方了。"),
    (4, 18, "丙", "我检查了重复文件和覆盖选项，结果都正确。"),
    (4, 18, "乙", "我原来那条带空格的路径也能用了。"),
    (4, 18, "甲", "那这个问题可以关了。"),
    (5, 12, "丁", "能把导出步骤写到说明里吗？"),
    (5, 19, "甲", "最好也写清楚同名文件怎么处理。"),
    (6, 16, "丙", "我来补说明，周一一起看。"),
    (6, 18, "乙", "周一我再照着说明试一遍。"),
)
TOPICS = [
    {"title": "带空格的路径能导出了", "body": "周二定位到问题出在目录名。周三更换输出目录后，中文文件名和带空格的路径都能正常导出，"
     "24 份文件的数量也对上了。", "refs": [1, 4, 6, 7, 8]},
    {"title": "同名文件检查通过", "body": "周四有人担心文件被直接覆盖。周五复测了重复文件、覆盖选项和原来出错的路径，"
     "确认可以关闭这个问题。", "refs": [9, 10, 12, 13, 14]},
    {"title": "周一核对使用说明", "body": "大家希望补上导出步骤和同名文件的处理方法。有人认领了文档，"
     "周一还会有人照着说明再试一次。", "refs": [15, 16, 17, 18]},
]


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
        return Application(root, provider=model, clock=lambda: now[0])

    def send():
        pkt = app.delivery.claim(SCOPE, "mock")
        if not pkt or not app.delivery.begin(SCOPE, "mock", pkt.attempt):
            raise AssertionError("missing packet or invalid submission")
        if app.delivery.receipt(SCOPE, "mock", pkt.attempt, "confirmed") != "confirmed":
            raise AssertionError("invalid receipt")
        return pkt

    def ask(key, body, *answers):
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
