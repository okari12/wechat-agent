"""Generate daily summaries outside the write lock, then publish allowed parts once."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import re
import time

from wechat_agent.core.tools import ToolContext
from wechat_agent.core.wechat_text import wechat_text
from wechat_agent.features import disabled_features
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.group_history import TZ_CN
from wechat_agent.types import Actor, OutboundItem, Scope

_LOG = logging.getLogger(__name__)
_SYSTEM = Actor(kind="system", user_id="system", display_name="系统日报", is_admin=False)
_PARTS = ("group_summary", "group_wordcloud")


@dataclass(frozen=True)
class Digest:
    scope: Scope
    date: str
    scheduled: str


def _current(runtime, conn, scope_id, conversation_id, date):
    if scope_id != Scope.make_id("group", conversation_id):
        return None, set()
    if runtime.allowed_peers is not None and conversation_id not in runtime.allowed_peers:
        return None, set()
    now = datetime.now(TZ_CN)
    if date != now.date().isoformat():
        return None, set()
    row = conn.execute(
        "SELECT s.context_version,s.display_name,g.digest_time,g.disabled_tools_json "
        "FROM scopes s JOIN group_settings g ON s.scope_id=g.scope_id AND s.conversation_id=g.conversation_id "
        "WHERE s.enabled=1 AND s.scope_type='group' AND s.scope_id=? AND s.conversation_id=? "
        "AND g.digest_last_date=? AND g.digest_time!='' AND g.digest_time<=?",
        (scope_id, conversation_id, date, now.strftime("%H:%M")),
    ).fetchone()
    if not row:
        return None, set()
    scope = Scope(scope_type="group", scope_id=scope_id, conversation_id=conversation_id,
                  context_version=row["context_version"], display_name=row["display_name"])
    disabled = disabled_features(row["disabled_tools_json"])
    if "group_digest" in disabled:
        return None, set()
    allowed = set()
    for name in _PARTS:
        spec = runtime.registry.get(name)
        if spec and runtime.registry.check_authorized(
            spec, scope=scope, actor=_SYSTEM, source="command", disabled=disabled,
        )[0]:
            allowed.add(name)
    return Digest(scope, date, row["digest_time"]), allowed


def _discard(runtime, items):
    for item in items:
        if re.fullmatch(r"(?:wc_[0-9a-f]{12}|gr_[0-9a-f]{32})\.png", item.media_file or ""):
            try:
                (runtime.config.media_dir / item.media_file).unlink(missing_ok=True)
            except OSError:
                _LOG.warning("digest_cleanup_failed")


def run_daily_digest(runtime, scope_id, conversation_id, biz_date):
    args = (scope_id, conversation_id, biz_date)
    # The scheduler reserves a date. Consume the callback just once too, even
    # when callbacks race or a worker is retried after the first enqueue.
    with runtime.db.transaction() as conn:
        digest, allowed = _current(runtime, conn, *args)
        if not digest or not allowed:
            return
        claimed = conn.execute(
            "INSERT INTO kv_state(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at "
            "WHERE kv_state.value < excluded.value",
            ("digest:started:" + scope_id, biz_date, time.time()),
        )
        if not claimed.rowcount:
            return

    generated = {}
    kept = set()
    try:
        for name in _PARTS:
            if name not in allowed:
                continue
            with runtime.db.read() as conn:
                current, active = _current(runtime, conn, *args)
            if current != digest:
                return
            if name not in active:
                continue
            ctx = ToolContext(
                scope=digest.scope, actor=_SYSTEM, memory=ScopedMemory(runtime.db, digest.scope),
                db=runtime.db, registry=runtime.registry, source="command", config=runtime.config,
                provider=runtime.provider, event_id=f"digest:{conversation_id}:{biz_date}:{name}", raw_args="今日",
            )
            try:
                with runtime.billing.scope(scope_id, event_id=ctx.event_id):
                    options = {"format": "image"} if name == "group_summary" else {}
                    result = runtime.registry.get(name).handler(ctx, options)
                if result.ok:
                    text = (OutboundItem(kind="text", text=wechat_text(result.display_text)),) if result.display_text else ()
                    generated[name] = (*text, *result.outbound_media)
            except Exception as exc:
                _LOG.warning("digest_part_failed tool=%s error=%s", name, type(exc).__name__)

        with runtime.db.transaction() as conn:
            current, active = _current(runtime, conn, *args)
            if current != digest:
                return
            # Publish each image as its own chat item, in the same transaction.
            # Otherwise the link packer hides both pictures in a forwarded conversation.
            parts = [part for name, part in generated.items() if name in active and part]
            if not parts:
                return
            for part in parts:
                runtime._enqueue_outbound_in_tx(conn, conversation_id=conversation_id, items=part)
            runtime._wake_on_commit()
        kept = active
    finally:
        for name, part in generated.items():
            if name not in kept:
                _discard(runtime, part)
