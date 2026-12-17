"""Pin images by original event at ingress. Wait outside the DB, group and model locks."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import threading
import time

from wechat_agent.core.forward_media import MAX_BYTES
from wechat_agent.core.outcome import ProcessOutcome
from wechat_agent.core.preprocess import resolve_safe_media_path
from wechat_agent.observability import events
from wechat_agent.types import MediaAttachment, OutboundItem

RECENT_SECONDS = 300
OWN_SECONDS = 180
TRANSFER_SECONDS = 120
# Text only. A link title, a nested record or a quoted body cannot select another image.
_IMAGE_REF = re.compile(
    r"图片|截图|照片|相片|图[上里中文像表]|[张幅看读识发的这那上配解]图|这张|那张|这两张|画面|表情包|"
    r"上面是|[这那]是?谁|这是什么|这是啥|认一下|认认|什么梗|识别一下|OCR", re.I
)
_SHORT_FOLLOWUP = re.compile(r"^(?:请|帮我)?(?:看看|看下|看一下|翻译一下|翻译|什么意思|啥意思|分析一下)[啊呢嘛吗呀？?！!。 ]*$")
_PLURAL = re.compile(r"[两二2几多]张|[两双多]图|两幅|对比|比较")
_OWN = re.compile(r"我(?:刚刚?|刚才|上面)?发|我的[图照]|我这张")


@dataclass(frozen=True)
class PendingPhoto:
    """Same-sender image folded into a bare @ while its bytes are still in flight."""
    event_id: str


def replay_keys(payload):
    keys = payload.get("image_keys")
    if isinstance(keys, list) and len(keys) <= 2 and all(type(k) is str and k for k in keys):
        return tuple(keys)
    return ()  # Older tasks cannot acquire unrelated images on replay.


def repin(conn, task, keys):
    import json
    conn.execute("UPDATE inbox_tasks SET payload_json=json_set(payload_json, '$.image_keys', json(?), "
                 "'$.has_media', json(?)) WHERE task_id=? AND status='pending'",
                 (json.dumps(keys), json.dumps(bool(keys)), task))


def register(conn, event_id):
    now = time.time()
    conn.execute("UPDATE media_dependencies SET state='expired' WHERE state IN ('pending','fetching') "
                 "AND expires_at<=?", (now,))
    conn.execute("INSERT INTO media_dependencies(event_id,state,expires_at) VALUES(?,'pending',?)",
                 (event_id, now + TRANSFER_SECONDS))


def bind(conn, scope_id, event, parsed, text, reference):
    """Bind even unreadable media. Filtering it out would silently substitute an older photo."""
    if not event.is_group or event.media:
        return ()
    if event.pinned_images is not None:
        return event.pinned_images
    if parsed.msg_type == "quote":
        if not reference:
            return ()
        row = conn.execute(
            "SELECT event_id FROM normalized_messages WHERE account_id=? AND scope_id=? AND event_id=? "
            "AND msg_type='image' AND is_bot=0", (event.account_id, scope_id, reference),
        ).fetchone()
        return (reference,) if row else ()
    explicit = _IMAGE_REF.search(text)
    if parsed.msg_type != "text" or not (explicit or _SHORT_FOLLOWUP.fullmatch(text.strip())):
        return ()
    at = event.source_time or event.timestamp or time.time()
    # Include failures in the lookup. Arrival order resolves ties within one WeChat second.
    query = (
        "SELECT m.event_id,m.source_time FROM normalized_messages m "
        "JOIN inbound_events e ON e.event_id=m.event_id AND e.account_id=m.account_id AND e.scope_id=m.scope_id "
        "WHERE m.scope_id=? AND m.account_id=? AND m.is_bot=0 AND m.msg_type='image' AND e.ingest_mode='live' "
        "AND m.source_time BETWEEN ? AND ? AND m.id<(SELECT id FROM normalized_messages WHERE event_id=?) "
        "AND e.received_at<=? "
    )
    order = "ORDER BY m.source_time DESC, m.id DESC LIMIT "
    params = (scope_id, event.account_id, at - RECENT_SECONDS, at, event.event_id, event.timestamp or time.time())
    own = conn.execute(query + "AND m.sender_id=? " + order + "2", (*params, event.sender_id)).fetchall()
    if own and at - own[0]["source_time"] <= OWN_SECONDS:
        limit = 2 if _PLURAL.search(text) else 1
        return tuple(r["event_id"] for r in reversed(own[:limit]) if at - r["source_time"] <= OWN_SECONDS)
    if not explicit or _OWN.search(text):
        return ()
    latest = conn.execute(query + order + "1", params).fetchone()
    return (latest["event_id"],) if latest else ()


@dataclass(frozen=True)
class Resolved:
    images: tuple[MediaAttachment, ...] = ()
    reason: str = ""

    def unavailable(self, work, event, persona, trigger):
        rt, scope = work.rt, work.scope
        text = ("图片还没准备好，稍后可以引用原图再问一次。" if self.reason == "timeout"
                else "没能读取对应的图片，请重新发一下原图。")
        items = (OutboundItem(text=text),)
        with rt.db.transaction() as conn:
            if not work.may_publish(conn):
                return ProcessOutcome(accepted=False, ambient_only=True, reason="group_disabled_while_queued")
            ids = rt._enqueue_outbound_in_tx(conn, conversation_id=scope.conversation_id, items=items)
            rt._record_bot_silver_in_tx(conn, scope=scope, event_id=event.event_id, persona=persona,
                                        text=text, outbound_ids=ids, outbound_items=items, account_id=event.account_id)
            work.publish(conn, ids, trigger, text)
        return ProcessOutcome(accepted=True, reply_text=text, reason="media_placeholder_without_image",
                              outbound_ids=tuple(ids))


class MediaDependencies:
    def __init__(self, runtime):
        self.rt = runtime
        self.timeout = 35.0
        self.changed = threading.Condition()
        self._generation = 0
        self._slots = threading.BoundedSemaphore(32)

    def notify(self):
        with self.changed:
            self._generation += 1
            self.changed.notify_all()

    def _read(self, scope_id, account, keys):
        with self.rt.db.read() as conn:
            rows = [conn.execute(
                "SELECT m.media_id,m.media_path,m.media_mime,m.sender_name,d.state,d.expires_at "
                "FROM normalized_messages m JOIN scopes s ON s.scope_id=m.scope_id AND s.enabled=1 "
                "LEFT JOIN media_dependencies d ON d.event_id=m.event_id "
                "WHERE m.event_id=? AND m.scope_id=? AND m.account_id=? AND m.msg_type='image' AND m.is_bot=0",
                (key, scope_id, account),
            ).fetchone() for key in keys]
        images = []
        for row in rows:
            if not row or row["state"] in ("failed", "expired"):
                return Resolved(reason="unavailable")
            if row["state"] in ("pending", "fetching"):
                if row["expires_at"] <= time.time():
                    return Resolved(reason="unavailable")
                continue
            raw = row["media_path"]
            path = resolve_safe_media_path(self.rt.config.media_dir, raw)
            try:
                if path is None or Path(raw).is_symlink() or not 0 < path.stat().st_size <= MAX_BYTES:
                    return Resolved(reason="missing")
            except OSError:
                return Resolved(reason="missing")
            images.append(MediaAttachment(kind="image", mime=row["media_mime"] or "image/jpeg",
                                          local_path=str(path), media_id=row["media_id"],
                                          caption=f"(来自 {row['sender_name']} 的图片)"))
        return Resolved(tuple(images)) if len(images) == len(keys) else None

    def wait(self, scope_id, account, keys):
        end = time.monotonic() + self.timeout
        with events.span("wait", name="image", count=len(keys)) as stats:
            if not self._slots.acquire(blocking=False):
                stats.update(status="failed", reason="queue_full")
                return Resolved(reason="timeout")
            try:
                while True:
                    with self.changed:
                        generation = self._generation
                    result = self._read(scope_id, account, keys)
                    if result is not None:
                        if result.reason:
                            stats.update(status="failed", reason=result.reason)
                        return result
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        stats.update(status="failed", reason="timeout")
                        return Resolved(reason="timeout")
                    with self.changed:
                        self.changed.wait_for(lambda: generation != self._generation, min(remaining, 1.0))
            finally:
                self._slots.release()
