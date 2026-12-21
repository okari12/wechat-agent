"""Task-scoped preview, selection and ordered verification of expiring attachments."""

import re
from functools import partial

from . import artifacts, derived, public_media, scene, video
from .contracts import Rejected
from .egress import indirect_order, unquoted
from .execution.tools import SELECT, State, Tool, argument_hint, schema
from .submission import Route, Selection
from .workspace import Workspace


class MediaAccess:
    def __init__(self, db, turn, run, event):
        self.run, request = run, event["body"]
        self.audience = derived.Audience.from_request(request)
        self.may_read = not run["job"] and not re.search(r"纯文字|只要文字|(?:禁止|别|不要|不用|不许|无需|不必|勿|不可).{0,9}(?:图|照片|下载|读取|上传)", unquoted(request))
        self.can_deliver = self.may_read and self.audience.here and not indirect_order(request)
        self.clip = False
        unavailable = not turn.native_read.image_in or not getattr(turn.web, "allow_media", False)
        self.denial = public_media.denial(db, run) or ("image_input_unavailable" if not turn.native_read.image_in else "service_unavailable" if unavailable else "")
        self.clip_denial = public_media.denial(db, run, True) or ("image_input_unavailable" if not turn.native_read.image_in else "service_unavailable" if unavailable else "")
        limits = video.settings(db, run["s"])
        self.limit, self.search_limit = limits.max_images, limits.search_candidates or limits.max_images
        self.reuse = []

    def choose_clip(self):
        if not self.may_read:
            raise Rejected("invalid_arguments")
        self.clip = True

    def authorize(self, db, clip=False):
        if not self.may_read or (self.clip_denial if clip else self.denial) or public_media.denial(db, self.run, clip):
            raise Rejected("permission_denied")

    def matches(self, rows):
        videos = sum(r["mime"] == "video/mp4" for r in rows)
        return not rows or self.can_deliver and videos <= 1 and len(rows) - videos <= self.limit and all(r["source"] != "inspection" for r in rows)

    def previous(self, db, workspace, event):
        if not self.can_deliver or self.denial or event.get("binding") or event.get("record"):
            return
        ref = event["reply_to"]
        rows = db.execute(
            "WITH last AS (SELECT o.s,o.id,o.state,o.kind FROM runs r JOIN outbox o ON o.s=r.s AND o.run=r.id "
            "WHERE r.s=? AND r.actor=? AND r.state='committed' AND r.through_seq<? "
            "AND (o.kind IN ('image','forward_bundle') OR EXISTS "
            "(SELECT 1 FROM presentations p WHERE p.s=o.s AND p.item=o.id)) AND (?='' OR o.id=? OR r.event=?) "
            "ORDER BY r.through_seq DESC,o.part DESC LIMIT 1) "
            "SELECT p.asset,p.position FROM last l JOIN presentations p ON p.s=l.s AND p.item=l.id "
            "JOIN artifacts a ON a.s=p.s AND a.id=p.asset WHERE l.kind!='text' AND l.state='confirmed' AND a.expires>? "
            "AND a.source NOT IN ('derived','automatic') AND a.mime!='video/mp4' ORDER BY p.position",
            (self.run["s"], self.run["actor"], self.run["through_seq"], ref, ref, ref, workspace.turn.clock()))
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
            "layout": {"type": "string", "enum": ["auto", "direct", "bundle"], "description": "自动、直发或合并转发。合并时可将最终正文和本轮所选图片、视频放进同一张卡片。"},
            "reply_to": {"type": "string", "maxLength": 8, "description": "填本轮 msg，none 关闭引用。"},
            "mention_user_ids": {"type": "array", "items": {"type": "string", "maxLength": 8}, "maxItems": 3, "description": "填本轮 uid，最多三人。"},
        }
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
