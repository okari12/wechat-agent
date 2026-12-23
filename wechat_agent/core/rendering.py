"""Render model output into ordered WeChat items. No network calls inside the publication transaction."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Sequence

from wechat_agent.core import sticker_delivery, voice_delivery
from wechat_agent.core.bubbles import split_conversational_bubbles
from wechat_agent.core.hooks import observe
from wechat_agent.core.loop import LoopResult
from wechat_agent.observability import events
from wechat_agent.types import OutboundItem


def bundle_group_multi_media(
    items: Sequence[OutboundItem],
    *,
    enabled: bool = True,
    staging_chat: str = "",
    min_media_items: int = 2,
) -> tuple[OutboundItem, ...]:
    """Pack group replies containing 2+ images/videos into a single `forward_bundle` chat record.

    - Single image (sticker, wordcloud, single chart) stays direct `kind="image"`.
    - File attachments (`kind="file"`) remain separate so they deliver via `send_file`.
    - Already-bundled `forward_bundle` items pass through untouched.
    """
    if not enabled or not items or any(it.kind == "forward_bundle" for it in items):
        return tuple(items)
    media_items = [it for it in items if it.kind in ("image", "video") and it.media_url]
    if len(media_items) < max(1, int(min_media_items)):
        return tuple(items)

    text_parts = [it.text.strip() for it in items if it.kind == "text" and (it.text or "").strip()]
    file_items = [it for it in items if it.kind not in ("text", "image", "video")]
    bundle_payload: dict[str, Any] = {
        "text": "\n".join(text_parts),
        "items": [
            {
                "kind": it.kind,
                "mediaUrl": it.media_url,
                "mediaFile": it.media_file,
            }
            for it in media_items
        ],
    }
    if staging_chat:
        bundle_payload["stagingChat"] = staging_chat
    bundled = OutboundItem(
        kind="forward_bundle",
        text=json.dumps(bundle_payload, ensure_ascii=False),
    )
    return (bundled, *file_items)


def pack_outbound_items(
    items: Sequence[OutboundItem],
    *,
    batch_images: bool = True,
) -> tuple[OutboundItem, ...]:
    """Pack consecutive `image` items (2+) into a single `image_batch` command.

    A single image stays `kind="image"` for full backward compatibility with
    stickers, wordclouds, and single-plot sandbox runs.
    """
    if not batch_images or len(items) < 2:
        return tuple(items)
    out: list[OutboundItem] = []
    img_run: list[OutboundItem] = []

    def _flush_imgs() -> None:
        if not img_run:
            return
        if len(img_run) == 1:
            out.append(img_run[0])
        else:
            payload = {
                "items": [
                    {"mediaUrl": it.media_url, "mediaFile": it.media_file}
                    for it in img_run
                    if it.media_url
                ]
            }
            if len(payload["items"]) >= 2:
                out.append(
                    OutboundItem(
                        kind="image_batch",
                        text=json.dumps(payload, ensure_ascii=False),
                    )
                )
            else:
                out.extend(img_run)
        img_run.clear()

    for item in items:
        if item.kind == "image" and item.media_url and not item.sticker:
            img_run.append(item)
        else:
            _flush_imgs()
            out.append(item)
    _flush_imgs()
    return tuple(out)


def pack_for_chat(items, conversation_id, config):
    if (conversation_id.endswith("@chatroom") and config.link_merge_forward
            and not any(it.sticker for it in items)):
        items = bundle_group_multi_media(items, staging_chat=config.link_merge_forward_staging_chat)
    return pack_outbound_items(items, batch_images=config.image_batch_enabled)


LONG_TEXT_FILE_CHARS: int = 600


def _long_text_file_items(rt, text: str, addressing: dict[str, Any] | None) -> tuple[OutboundItem, ...] | None:
    full = text.strip()
    if len(full) < LONG_TEXT_FILE_CHARS:
        return None
    media_dir = getattr(getattr(rt, "config", None), "media_dir", None)
    if media_dir is None:
        return None
    media_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M")
    filename = f"reply_{stamp}_{uuid.uuid4().hex[:6]}.txt"
    (media_dir / filename).write_text(full + "\n", encoding="utf-8")

    first_line = next((line.strip() for line in full.splitlines() if line.strip()), "")
    preview = first_line[:64].rstrip("，,、：: ")
    if len(first_line) > 64 or len(full) > len(first_line):
        preview += "……"
    lead = f"{preview}\n（全文较长，共 {len(full)} 字，已整理成 txt 文件发出）"
    return (
        OutboundItem(kind="text", text=lead, addressing=addressing),
        OutboundItem(kind="file", media_url=f"/wechat/agent/media/{filename}", media_file=filename),
    )


@dataclass
class RenderedReply:
    result: LoopResult
    voice: voice_delivery.VoicePlan
    index: int | None = None
    state: str = ""
    manifest: str = ""
    items: tuple[OutboundItem, ...] = ()

    def prepare(self, rt, scope, actor, event_id, persona, *, bubbles):
        self.items = self.result.outbound_items
        self.index = next((i for i, it in enumerate(self.items) if it.kind == "voice"), None)
        if self.index is not None:
            if not voice_delivery.permitted(rt, scope, actor, self.voice):
                self._text("disabled")
                return
            observe("progress", rt.progress, event_id, "合成语音")
            items = list(self.items)
            try:
                audio = rt.speech.synthesize(items[self.index], persona, scope.scope_id, limit=self.voice.limit)
            except Exception:
                self._text("synthesis_failed")
                return
            self.manifest = audio.media_file
            items[self.index] = audio
            self.items = tuple(items)
            self.state = "pending"
            self.result = voice_delivery.with_items(self.result, items, self.state)
        elif (self.items and self.result.final_text
              and all(i.kind == "text" for i in self.items)):
            file_items = _long_text_file_items(rt, self.result.final_text, self.items[0].addressing)
            if file_items is not None:
                self.items = file_items
            elif bubbles:
                parts = split_conversational_bubbles(self.result.final_text)
                if len(parts) > 1:
                    addr = self.items[0].addressing
                    self.items = tuple(
                        OutboundItem(text=b, addressing=addr if idx == 0 else None)
                        for idx, b in enumerate(parts)
                    )
        self.result, self.items = sticker_delivery.pending_reply(self.result, self.items)

    def _text(self, state):
        self.state = state
        items = list(self.items)
        text = items[self.index].text
        if state == "synthesis_failed":
            text = voice_delivery.SYNTHESIS_FAILED + text
        elif self.voice.requested:
            text = voice_delivery.DISABLED + "\n" + text
        items[self.index] = OutboundItem(text=text)
        self.items = tuple(items)
        self.result = voice_delivery.with_items(self.result, items, state)
        events.point("voice_ready", name="send_voice", status="failed",
                     reason="disabled" if state == "disabled" else "voice_synthesis_failed")

    def for_commit(self, rt, scope, actor):
        if self.state == "pending" and not voice_delivery.permitted(rt, scope, actor, self.voice):
            self._text("disabled")
        self.result, self.items = sticker_delivery.before_commit(rt, scope, actor, self.result, self.items)
        return self.result, self.items

    def record(self, conn, scope, event_id, commands):
        if self.state == "synthesis_failed":
            conn.execute("UPDATE outbound_commands SET last_error='voice_synthesis_failed' WHERE command_id=?",
                         (commands[self.index],))
        if self.state == "pending":
            voice_delivery.record(conn, commands[self.index], scope, event_id, self.voice.requested)

    def cleanup(self, speech, committed):
        if self.manifest and (not committed or self.state != "pending"):
            observe("voice_cleanup", speech.cleanup, self.manifest)
