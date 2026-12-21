"""Offer an evidence-bound notification card only when the user requests a new graphic."""

from __future__ import annotations

from functools import partial

from ..activity import diagnostics
from ..contracts import MissingCapability, Rejected
from ..execution.tools import Policy, Tool, schema
from ..persistence.storage import trace
from ..web import screening as share_review
from ..workspace.draft import Draft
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
            else ("当前不能出图。请核实公告，说明结论和缺口。")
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
        yield Tool(spec, partial(self.create, choices), _POLICY, bind_choices=True, on_refusal=self.invalidate)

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
            draft = self.publish(data, (article.key, args["palette"]), source=article.key)
            return dict(draft, source_ref=article.ref)
        except Rejected as exc:
            if str(exc) not in ("notice_length", "notice_uncertain"):
                raise
            return {"safe_code": str(exc)}
        except (ImportError, OSError, ValueError):
            return {"safe_code": "render_failed"}

    def assess(self, observations):
        attempts = [o["result"] for o in observations if o["tool"] == "render_card"]
        if not attempts:
            return "", ""
        choices = self.sources(observations)
        if not choices:
            return "请核实同一公告的完整正文，不能凭摘要制图。", "notice_incomplete"
        latest = attempts[-1]
        reason = latest["safe_code"]
        if self.denial:
            return "", self.denial
        if (reason != "ok" or self.latest not in latest.get("asset_ids", ())
                or not any(item.key == self.source for item in choices.values())):
            retry = len(attempts) < 2 and reason not in ("notice_length", "notice_uncertain", "render_failed")
            return ("请选已核实的短公告。" if retry else "", "notice_missing")
        if not any(o["result"].get("preview") == self.latest for o in observations):
            return "预览最新通知图，核对更正、条件和来源。", "notice_missing"
        if not self.workspace.chosen or self.latest not in self.workspace.chosen:
            return "请选择最新核对的通知图。", "notice_missing"
        return "", ""
