"""Task-scoped preview, selection and ordered verification of expiring attachments."""

import re
from functools import partial

from ..context import scene
from ..contracts import Rejected
from ..execution.submission import Route, Selection
from ..execution.tools import SELECT, State, Tool, argument_hint, schema
from ..media import video
from ..policy.egress import indirect_order, unquoted
from ..web import media as public_media
from . import artifacts, derived
from .session import Workspace


class MediaAccess:
    def __init__(self, db, turn, run, event):
        self.run, request = run, event["body"]
        self.audience = derived.Audience.from_request(request)
        self.may_read = not re.search(r"纯文字|只要文字|(?:禁止|别|不要|不用|不许|无需|不必|勿|不可).{0,9}(?:图|照片|下载|读取|上传)", unquoted(request))
        self.can_deliver = self.may_read and self.audience.here and not indirect_order(request)
        self.clip = False
        ready = getattr(turn.web, "allow_media", False)
        denial = "image_input_unavailable" if not turn.native_read.image_in else "" if ready else "service_unavailable"
        self.denial = public_media.denial(db, run) or denial
        self.clip_denial = public_media.denial(db, run, True) or denial
        limits = video.settings(db, run["s"])
        self.limit, self.search_limit = limits.max_images, limits.search_candidates or limits.max_images
        if run["job"]:
            self.limit = run["bound_task"]["outputs"].get("image", 0)
        self.reuse = []

    def authorize(self, db, clip=False):
        if not self.may_read or (self.clip_denial if clip else self.denial) or public_media.denial(db, self.run, clip):
            raise Rejected("permission_denied")

    def matches(self, rows):
        videos = sum(r["mime"] == "video/mp4" for r in rows)
        return not rows or self.can_deliver and videos <= 1 and len(rows) - videos <= self.limit and all(r["source"] != "inspection" for r in rows)

    def previous(self, db, workspace, event):
        if not self.can_deliver or self.denial or event.get("binding") or event.get("record"):
            return
        rows = artifacts.previous_images(db, self.run, event["reply_to"], workspace.turn.clock())
        self.reuse = [{"target": workspace.register("original", asset), "ordinal": i} for asset, i in rows]


class Basket:
    """A host tool over authorized handles. No producer names or network clients."""

    def __init__(self, workspace: Workspace, targets, wire, data):
        self.workspace, self.targets, self.wire = workspace, targets, wire
        self.nearby, self.trigger = data.get("nearby", ()), data.get("trigger", {})
        self.route = Route()

    def tracking(self):
        return State("routing", lambda: self.route.declaration() if self.workspace.chosen is not None else {},
                     lambda state: setattr(self, "route", Route.parse(state, self.targets)))

    def offer(self, observations=()):
        handles, limit = self.workspace.choices(observations)
        if not limit and not self.targets:
            return []
        prompt = "暂存本轮图片、视频、文件或表情包，随微信回复发送，可选直发、合并转发、引用或 @ 提醒。只发图或纯合并转发时选好附件后留空正文。"
        fields = {
            "asset_ids": {"type": "array", "items": {"type": "string", "enum": handles} if handles else {"type": "string"}, "maxItems": limit, "description": "从本轮预览中选择已核实、可安全公开的 asset_id，存疑不选。[] 清空。"},
            "layout": {"type": "string", "enum": ["auto", "direct", "bundle"], "description": "默认 auto，三件以内直发，四件起合并。要求合并转发或聊天记录卡片时选 bundle，逐件发选 direct。"},
            "reply_to": {"type": "string", "maxLength": 8, "description": "填本轮 msg，none 关闭引用。"},
            "mention_user_ids": {"type": "array", "items": {"type": "string", "maxLength": 8}, "maxItems": 3, "description": "填本轮 uid，最多三人。"},
        }
        if not self.targets:
            fields = {k: fields[k] for k in ("asset_ids", "layout")}
        spec = schema("attach", prompt, fields, optional=tuple(fields))
        return [Tool(spec, partial(self.select, spec, handles), SELECT, serial=bool(handles), terminal=bool(handles and not self.workspace.chosen), on_refusal=self.workspace.invalidate)]

    def select(self, spec, handles, args, timeout):
        try:
            visible = [{"reply_to": x["msg"], "member": x.get("uid")} for x in (*self.nearby, self.trigger) if "msg" in x]
            requested = Route.parse(args, visible)
            route = Route(requested.layout, self.wire.get(requested.reply_to, requested.reply_to),
                          tuple(self.wire[m] for m in requested.mentions))
            ids = args.get("asset_ids", [])
            if not isinstance(ids, list) or not all(isinstance(h, str) and h in handles for h in ids):
                raise Rejected("invalid_asset")
            self.workspace.chosen = list(dict.fromkeys(ids))
            if self.workspace.run["job"] and len(ids) != len(self.workspace.chosen):
                raise Rejected("invalid_asset")
            with self.workspace.turn.store.read() as db:
                if route.mentions or route.reply_to not in ("", "none"):
                    route.check(scene.reply_targets(db, self.workspace.run))
                self.workspace.selection(db, self.workspace.turn.clock())
        except Rejected as exc:
            self.workspace.invalidate()
            field = exc.field or ("asset_ids" if str(exc) == "invalid_asset" else "")
            return {"safe_code": str(exc), "staged": [], "hint": argument_hint(spec, args, field)}
        self.route = route
        return {"safe_code": "ok", "staged": self.workspace.chosen}

    def prepare(self, handles, *, only):
        route = self.route if self.workspace.chosen is not None else Route()
        if handles:
            turn = self.workspace.turn
            with turn.store.read() as db:
                chosen = self.workspace.selection(db, turn.clock())
            for row in chosen:
                artifacts.verified(turn.store.root, row)
        return Selection(handles, self.workspace.selection, only, route) if handles or route != Route() else None
