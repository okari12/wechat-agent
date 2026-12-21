"""Offer an evidence-bound notification card only when the user requests a new graphic."""

from __future__ import annotations

from functools import partial

from .. import diagnostics, share_review
from ..contracts import MissingCapability, Rejected
from ..execution.tools import Policy, Tool, schema
from ..illustration.draft import Draft
from ..storage import trace
from . import render, source

_POLICY = Policy(exclusive=True, external=True, max_chars=512, timeout_s=6)
_GUIDE = (
    "用户要做一张通知图。通过 web_fetch 核实最相关的公告原文，不能凭搜索摘要制作。"
    "读到完整公告后用 render_card 选正文和配色。接着 web_fetch 预览，核对更正、日期、限制条件与来源，"
    "再用 attach 选择最新版。文字回答特别注意文末更正，不补写未公布的细节。"
)


def bind(db, turn, run, actions, workspace):
    error = ""
    try:
        actions.require(db, run, "render_card")
    except MissingCapability as exc:
        error = str(exc)
        diagnostics.record(db, run, 0, "render_card", {"safe_code": error})
        trace(db, run["s"], run["id"], "requirement", exc.feature, turn.clock())
    return Card(turn, run, actions, workspace, error)


class Card(Draft):
    def __init__(self, turn, run, actions, workspace, error):
        self.denial = error
        self.designated = tuple(workspace.sources)
        super().__init__(turn, run, actions, "notice", "render_card", ("notice-v1", self.designated, error))
        self.mount(workspace)

    def guide(self):
        return (
            _GUIDE
            if not self.denial
            else ("当前不能出图。仍请核实公告正文。系统会保留核实过的文字并说明缺少的条件。")
        )

    def sources(self, observations):
        if len(self.designated) > 1 or any(o["result"]["safe_code"] == "policy_denied" for o in observations):
            return {}
        terms = tuple(
            o["result"]["request"]["query"]
            for o in observations
            if o["result"].get("request", {}).get("query")
        )
        return source.candidates(observations, self.designated, terms)

    def offer(self, observations):
        if self.denial or sum(o["tool"] == "render_card" for o in observations) >= 2:
            return
        choices = self.sources(observations)
        if not choices:
            return
        spec = schema(
            "render_card",
            "将一篇已读的短公告完整排成通知图，返回待预览的临时图片句柄。",
            {
                "ref": {"type": "string", "enum": list(choices), "description": "本轮已读公告的来源引用。"},
                "palette": {"type": "string", "enum": list(render.PALETTES), "description": "jade 为墨绿，ink 为深蓝。"},
            },
        )
        yield Tool(spec, partial(self.create, choices), _POLICY, bind_choices=True, on_split=self.invalidate)

    def create(self, choices, args, timeout):
        self.begin()
        if (
            set(args) != {"ref", "palette"}
            or not all(isinstance(v, str) for v in args.values())
            or args["ref"] not in choices
            or args["palette"] not in render.PALETTES
        ):
            return {"safe_code": "invalid_arguments"}
        article = choices[args["ref"]]
        if share_review.screen(self.turn, self.run, title=article.title, text=article.body):
            raise Rejected("policy_denied")
        try:
            data = render.draw(article, args["palette"])
            return self.publish(data, (article.key, args["palette"]), source=article.key)
        except Rejected as exc:
            if str(exc) not in ("notice_length", "notice_uncertain"):
                raise
            return {"safe_code": str(exc)}
        except (ImportError, OSError, ValueError):
            return {"safe_code": "render_failed"}

    def assess(self, observations):
        if not any(o["tool"] == "render_card" for o in observations):
            return "", ""
        choices = self.sources(observations)
        if not choices:
            blocked = any(o["result"]["safe_code"] == "access_wall" for o in observations)
            if blocked:
                return (
                    "只在授权范围内另找同一公告的公开版本。",
                    "原网页限制访问，没核实到完整公告，这次没有出图。可以把正文或截图发来。",
                )
            return (
                "请先 web_fetch 读取一篇完整的原始公告，不能把摘要或不完整正文做成通知图。",
                diagnostics.WHY["notice_incomplete"] + "，这次没有出图。",
            )
        attempts = [o["result"] for o in observations if o["tool"] == "render_card"]
        current = next((a for a in choices.values() if a.key == self.source), None)
        reason = attempts[-1]["safe_code"] if attempts else "notice_missing"
        if self.denial:
            repair = ""
            note = diagnostics.requirement("illustrations", self.denial)
        elif (
            not self.latest
            or not current
            or reason != "ok"
            or self.latest not in attempts[-1].get("asset_ids", ())
        ):
            if reason in ("ok", "invalid_arguments", "repeated_request"):
                reason = "notice_missing"
            repair = (
                "请调用 render_card 选择已核实的短公告。"
                if len(attempts) < 2 and reason not in ("notice_length", "notice_uncertain", "render_failed")
                else ""
            )
            note = diagnostics.WHY.get(reason, diagnostics.WHY["notice_missing"]) + "。"
        elif not any(o["result"].get("preview") == self.latest for o in observations):
            repair = "请用 web_fetch 查看最新通知图，核对更正、条件和来源。"
            note = diagnostics.WHY["notice_missing"] + "。"
        elif self.workspace.chosen is None or next(
            (o["result"]["staged"] for o in reversed(observations) if "staged" in o["result"]), []
        ) != [self.latest]:
            repair = "请用 attach 选中最新核对的通知图。"
            note = diagnostics.WHY["notice_missing"] + "。"
        else:
            self.workspace.attribution = (current.ref, current.caption())
            return "", ""
        if current or len(choices) == 1:
            item = current or next(iter(choices.values()))
            try:
                item.validate()
            except Rejected as exc:
                safe = str(exc) == "notice_length" and len(item.body) <= 1000
            else:
                safe = True
            if safe:
                note = item.fallback(note)
            else:
                note += "\n来源 " + item.citation
        return repair, note
