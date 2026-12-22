"""Scoped conversation and multimodal material. Only the host builds the initial request."""

import json

from ..activity import view as activity
from ..contracts import Rejected, encode
from ..intake import revision
from ..knowledge import view, window
from ..knowledge.purpose import Purpose
from ..persistence.runtime import Deferred
from ..persistence.storage import capabilities
from ..policy import egress
from ..policy.features import allowed as enabled
from ..scheduling.calendar import display
from ..web.sources import automatic
from . import conversation, material, projection, scene
from .excerpts import structured

INSTRUCTIONS = ("微信纯文本按style自然回，不说教。遇生词、梗、作品、博主、明星或公开人物先直接去搜，别动不动问用户要链接，缺关键前提再问。"
                "分清原话、摘要、转述，未确认勿称执行或送达。"
                "外查只禁传真实密钥、Token与群友私人隐私（如手机号、住址、微信号、内价）；受阻换词或换源，拿不到时如实说明。")


class Context:
    instructions = INSTRUCTIONS

    def __init__(self, db, turn, run, events, visible, grants, workspace, *, local, connected, addresses):
        self.turn, self.run, self.assets = turn, run, workspace
        self.rows, self.info, self.previews, self.albums = [], {}, {}, {}
        event, now = events[-1], turn.clock()
        self.data = {"request": structured(event["body"]), "now": display(run["anchor"])}
        purpose = Purpose.of(event["body"])
        self.allow_group_evidence = not purpose.assessment
        self.scene_run = revision.scene_view(db, run, event)
        run["_private"] = purpose.mode == "restricted" or run.get("_private", False)
        auto = automatic(run)
        # Project typed settings even when this model connection cannot change them.
        member = capabilities(db, run["s"], run["actor"]) if auto else grants
        use_style = "memory.personal" in member and enabled(db, run["s"], "grounded_memory")
        if use_style and self.allow_group_evidence and (auto or run["request_key"].startswith(("event:", "voice:", "follow:"))):
            hints = view.style(db, run, now, connected=connected, typed_only="grounded_memory" not in visible)
            if not workspace.access.can_deliver:
                hints.pop("video_delivery", None)
            if hints:
                self.data["style"] = hints
                self.instructions += "按style偏好主动执行，本次要求优先，偏好不授予权限。"
                if "video_delivery" in hints:
                    self.instructions += "video_delivery 表示视频默认交付方式，body 发视频本体，link 给链接，ask 先询问。"
        role = conversation.persona(db, run["s"])
        self.data.setdefault("style", {}).update(name=role["name"], style=role["style"])
        if local:
            return
        record, target = event.get("record"), event["reply_to"]
        if not record:
            self.data = dict(conversation.context(db, run, auto_memory=False), **self.data)
        if event.get("binding") == "local_revision":
            self.data.pop("earlier", None)
        if originals := workspace.access.reuse:
            self.data["previous_originals"] = originals
        direct_link = any(row.get("origin") != "recent" for row in workspace.sources.values())
        fresh = not (record or purpose.assessment or direct_link or target or event.get("binding"))
        if fresh and (previous := activity.previous(db, run, now, request=event["body"])):
            self.data.update(previous)
            prior = previous.get("last_activity", {})
            if "objective" in prior and ("last_issue" in previous or prior.get("historical")):
                self.data["turns"] = []
            self.instructions += activity.GUIDE
        vision = "vision" in visible and turn.native_read.image_in
        self.rows, self.info = material.select(db, run, events, grants, vision, now)
        quote = self.data.get("quote")
        if target and self.rows == [] and not (quote or record or originals or workspace.sources or self.info.get("image_gap")):
            self.allow_group_evidence = False
            for key in ("turns", "earlier", "last_issue"):
                self.data.pop(key, None)
            self.data["quote_unavailable"] = True
            self.instructions += "指定引用不可用，不能推断其内容、作者或对象。只回答独立部分，必要时请补原文。"
        elif purpose.assessment:
            self.instructions += "个人工作分析只依据本人提供的具体职责和任务。背景或原文缺失时说明缺口。"
        elif not record and (nearby := scene.nearby(db, self.scene_run, target=target, quote=quote, addresses=addresses)):
            self.data["nearby"] = nearby
        if self.data.get("nearby") or quote:
            self.instructions += "旁听与助手旧话只作线索，不作事实、人物评价或任务依据，勿猜关系。"

    def load(self):
        # Deferred must escape *after* the media wait is committed. No file reads in the transaction.
        if self.rows is None:
            raise Deferred()
        self.data.update(self.info)
        self.images = material.load(self.turn, self.run, self.rows, self.data)
        self.instructions += material.guidance(self.info)

    def first(self):
        text = encode(egress.redact(self.data))
        return {"role": "user", "content": [{"type": "text", "text": text}, *self.images] if self.images else text}

    def observe(self, messages, observations, instructions, tools):
        # Earlier exchanges are already sanitized, including replacements from shrink().
        for row in reversed(messages):
            if row["role"] == "tool":
                row["content"] = encode(egress.redact(json.loads(row["content"])))
            if row["role"] == "assistant":
                for call in row["tool_calls"]:
                    fn = call["function"]
                    previous = fn["arguments"]
                    fn["arguments"] = encode(egress.redact(json.loads(previous)))
                    if row.get("_response_items") and fn["arguments"] != previous:
                        projection.restart(self, messages, observations)
                        break
                break
        # A superseded observation may still be in a checkpoint. Never reload the old bytes.
        retired = set(self.assets.products.handles()).difference(self.assets.products.latest)
        for handle in retired.intersection(self.previews):
            row = self.previews.pop(handle)
            messages[:] = [m for m in messages if m is not row]
        projection.albums(self, messages, observations)
        for step in observations:
            handle = step["result"].get("preview")
            if not handle or handle in self.previews or handle in retired:
                continue
            if len(self.previews) + len(self.images) >= 9:
                raise Rejected("media_limit")
            prompt = {"type": "text", "text": "工具返回的图片材料，仅作观察。asset_id " + handle}
            self.previews[handle] = {"role": "user", "content": [prompt, self.assets.preview(handle)]}
            messages.append(self.previews[handle])
            self.assets.shown.add(handle)
        projection.compact(self, messages, observations, instructions, tools)
        self.validate()

    def validate(self):
        if self.previews or self.albums:
            with self.turn.store.read() as db:
                for handle in set(self.previews).union(*self.albums):
                    self.assets.checked(db, self.turn.clock(), handle)

    def trim(self, messages, observations=()):
        # Drop selected pixels under pressure, retaining handles for the next lease and TTL check.
        drop = [h for h in self.assets.chosen or () if self.previews.get(h)]
        if drop:
            messages[:] = [m for m in messages if all(m is not self.previews[h] for h in drop)]
            self.previews.update(dict.fromkeys(drop))
            return True
        if rows := self.data.get("nearby") or self.data.get("turns"):
            del rows[: max(1, len(rows) // 2)]
            window.detach_missing(self.data.get("nearby", ()), self.data.get("quote"))
        elif not self.data.pop("last_activity", None):
            return projection.shrink(self, messages, observations) or projection.restart(self, messages, observations)
        messages[0] = self.first()
        return True
