"""A local, opt-in illustration plugin. It can publish a draft, never send it."""

from __future__ import annotations

from ..activity import diagnostics
from ..contracts import Rejected, encode
from ..execution.tools import Policy, Tool, schema
from ..web import screening as share_review
from ..workspace.draft import Draft
from .scene import Brief, eligible

_POLICY = Policy(exclusive=True, external=True, max_chars=1024, timeout_s=6)
_DESCRIPTION = "在本地绘制单只动物的卡通插画，返回待预览的临时图片句柄。必要时可调整一次。"


def enabled(db, turn, run, actions, event):
    if (not eligible(event) or not turn.native_read.image_in or not turn.native_read.actions
            or share_review.denies(event["body"])):
        return None
    visible, _ = actions.visible(db, run)
    local = turn.illustrator and "illustrations" in visible
    if turn.native_read.hosted_image and "hosted_image" in visible:
        from .hosted_image import bind

        if hosted := bind(db, turn, run, actions, event, local=bool(local)):
            return hosted
    if local:
        return Creative(turn, run, actions, Brief(event["body"]))


class Creative(Draft):
    def __init__(self, turn, run, actions, brief):
        super().__init__(turn, run, actions, "illustration", "create_image", brief.text)
        self.brief = brief

    def offer(self, observations):
        if sum(o["tool"] == "create_image" for o in observations) < 2:
            spec = schema("create_image", _DESCRIPTION, self.brief.spec())
            yield Tool(spec, self.create, _POLICY, bind_choices=True, on_refusal=self.invalidate)

    def create(self, args, timeout):
        self.begin()
        try:
            scene = self.brief.validate(args)
        except Rejected as exc:
            return {"safe_code": "invalid_arguments", "detail": diagnostics.code(str(exc))}
        if share_review.screen(self.turn, self.run, text=encode([scene.top, scene.bottom])):
            raise Rejected("policy_denied")
        try:
            return self.publish(self.turn.illustrator.draw(scene), args)
        except Rejected:
            raise
        except (ImportError, OSError, ValueError):
            return {"safe_code": "render_failed"}

    def assess(self, observations):
        calls = [o["result"] for o in observations if o["tool"] == "create_image"]
        if not calls:
            return "", ""
        if calls[-1]["safe_code"] != "ok" or not self.latest:
            code = calls[-1]["safe_code"]
            return ("请核对本地绘图支持的参数。" if len(calls) < 2 else "", code)
        if not any(o["result"].get("preview") == self.latest for o in observations):
            return "先用 web_fetch 查看最新绘制的图片。", "illustration_missing"
        return "", ""
