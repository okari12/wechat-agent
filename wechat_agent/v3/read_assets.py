"""Task-scoped preview, selection and ordered verification of expiring attachments."""

import re
from functools import partial

from . import artifacts, derived, public_media, scene, video
from .contracts import Rejected
from .egress import indirect_order, unquoted
from .execution.tools import SELECT, State, Tool, schema
from .submission import Route, Selection
from .workspace import Workspace


class MediaAccess:
    def __init__(self, db, turn, run, event):
        self.run = run
        request = event["body"]
        self.audience = derived.Audience.from_request(request)
        self.may_read = not run["job"] and not re.search(r"纯文字|只要文字|(?:禁止|别|不要|不用|不许|无需|不必|勿|不可).{0,9}(?:图|照片|下载|读取|上传)", unquoted(request))
        self.can_deliver = self.may_read and self.audience.here and not indirect_order(request)
        self.clip = self.asked = False
        unavailable = not turn.native_read.image_in or not getattr(turn.web, "allow_media", False)
        self.denial = public_media.denial(db, run) or ("image_input_unavailable" if not turn.native_read.image_in else "service_unavailable" if unavailable else "")
        self.clip_denial = public_media.denial(db, run, True) or ("service_unavailable" if unavailable else "")
        limits = video.settings(db, run["s"])
        self.limit, self.search_limit = limits.max_images, limits.search_candidates or limits.max_images
        self.reuse = []

    def choose_clip(self):
        if not self.can_deliver:
            raise Rejected("invalid_arguments")
        self.clip = self.asked = True
        self.denial, self.limit = self.clip_denial, 1

    def authorize(self, db):
        if not self.may_read or self.denial or public_media.denial(db, self.run, self.clip):
            raise Rejected("permission_denied")

    def matches(self, rows):
        return not rows or (self.can_deliver and len(rows) <= self.limit and
            all((r["mime"] == "video/mp4") == self.clip for r in rows))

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
            "AND a.source!='derived' ORDER BY p.position",
            (self.run["s"], self.run["actor"], self.run["through_seq"], ref, ref, ref, workspace.turn.clock()))
        self.reuse = [{"target": workspace.register("original", asset), "ordinal": i} for asset, i in rows]


class Basket:
    """A host tool over authorized handles. No producer names or network clients."""

    def __init__(self, workspace: Workspace, targets=()):
        self.workspace, self.targets = workspace, targets
        self.route = Route()

    def tracking(self):
        def restore(state):
            self.route = Route.parse(state, self.targets)
        return State("routing", lambda: self.route.declaration() if self.workspace.chosen is not None else {}, restore)

    def offer(self, observations=()):
        handles, limit = self.workspace.choices(observations)
        if not handles and not self.targets:
            return []
        prompt = ("替换本轮出站声明。只用当前 asset_id，空声明清空。layout 选自动、直发或合并。"
                  "引用只用 reply_targets 的 reply_to，none 关闭自动引用。点名只用 member，最多三人。"
                  "仅暂存，设备可能降级，不能声称已经发出。")
        asset = {"type": "string", "enum": handles} if handles else {"type": "string"}
        fields = {
            "asset_ids": {"type": "array", "items": asset, "maxItems": limit if handles else 0},
            "layout": {"type": "string", "enum": ["auto", "direct", "bundle"]},
            "reply_to": {"type": "string", "maxLength": 20},
            "mention_user_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        }
        spec = schema("attach", prompt, fields, optional=tuple(fields))
        return [Tool(spec, partial(self.select, handles), SELECT, serial=bool(handles), on_split=self.workspace.invalidate)]

    def select(self, handles, args, timeout):
        try:
            route = Route.parse(args, self.targets)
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
            return {"safe_code": str(exc), "staged": []}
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
        if handles or route != Route():
            return Selection(handles, self.workspace.selection, only, route)
