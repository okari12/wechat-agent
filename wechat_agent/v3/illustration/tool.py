"""A local, opt-in illustration plugin. It can publish a draft, never send it."""

from __future__ import annotations

from .. import diagnostics, share_review
from ..contracts import Rejected, encode
from ..execution.tools import Policy, Tool, schema
from .draft import Draft
from .scene import Brief, eligible

_POLICY = Policy(exclusive=True, external=True, max_chars=1024, timeout_s=6)
_DESCRIPTION = (
    "在本地绘制单只动物的卡通插画。按请求选择主角、动作、场景、配色和点缀。"
    "top 和 bottom 是上下两行原文，没指定就填空字符串。不能增删指定文案。"
    "输出临时图片。必须用 web_fetch 传 asset_id 预览核对，必要时可以调整一次，再用 attach 选最新版。"
    "最终简短回应，无需描述操作过程。"
)


def enabled(db, turn, run, actions, event):
    if "付费生图" in event["body"]:
        from .hosted_image import bind

        return bind(db, turn, run, actions, event)
    port = turn.native_read.hosted_image
    if port and port.billing == "included":
        from .hosted_image import bind

        if draft := bind(db, turn, run, actions, event, paid=False):
            return draft
    if (eligible(event) and turn.illustrator and turn.native_read.image_in and turn.native_read.actions
            and "illustrations" in actions.visible(db, run)[0] and not share_review.denies(event["body"])):
        return Creative(turn, run, actions, Brief(event["body"]))


class Creative(Draft):
    def __init__(self, turn, run, actions, brief):
        super().__init__(turn, run, actions, "illustration", "create_image", brief.text)
        self.brief = brief

    def offer(self, observations):
        if sum(o["tool"] == "create_image" for o in observations) < 2:
            spec = schema("create_image", _DESCRIPTION, self.brief.spec())
            yield Tool(spec, self.create, _POLICY, bind_choices=True, on_split=self.invalidate)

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
            message = "插画未生成。" + diagnostics.WHY.get(code, diagnostics.WHY["illustration_missing"])
            return ("请按用户原文调用 create_image 绘制插画。" if len(calls) < 2 else "", message + "。")
        if not any(o["result"].get("preview") == self.latest for o in observations):
            return "先用 web_fetch 查看最新绘制的图片。", "插画还没核对过，这次没有发送。"
        return "", ""
