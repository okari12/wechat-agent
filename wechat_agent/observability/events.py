"""An allowlist, with no open-ended payload field, for process-local diagnostics."""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps

import httpx

from wechat_agent.core import share_review

STAGES = frozenset("""
ingress duplicate caption cleanup route context policy planner model request retry tool speech transcribe link
cache fetch download transcode frames enqueue lease begin receipt expire turn_commit command_commit
queue voice_ready merge render defer wait prompt assembly media charge
""".split()) | share_review.STAGES
LABELS = frozenset("""
dm group text image media sticker voice card quote file forward video system image_batch forward_bundle
codex openai_compat planner agent summary caption digest memory analysis unknown
inspect_media read_skill read_url reminder search_history send_sticker web_search
help new_session daily_fortune group_stats list_memories save_self_preference remember remember_member
remember_group forget persona list_groups enable_group disable_group status voice_policy quote_board
delete_quote list_stickers save_sticker delete_sticker add_reminder list_reminders delete_reminder
group_digest group_chime group_proactive group_auto_url group_free_reply grant_permission revoke_permission
list_permissions update_group_policy toggle_group_feature upgrade_feature evolution_checkup evolution_status_report
run_code group_wordcloud save_quote random_quote send_voice group_summary group_report member_profile
url_summary summarize_recent_share x xiaohongshu bilibili public_page web weibo asr tts transfer interpret
""".split()) | share_review.SOURCES
REASONS = frozenset("""
other queue_full timeout connection rejected budget_exceeded forbidden unauthorized unavailable disabled
error invalid empty duplicate_event backfill_ingested admin_dm_only voice_skipped cooldown hourly_cap
group_ambient_recorded group_other_member_mention_skipped stale_backlog_skipped coalesced_into_empty_mention coalesced_into_inflight_turn coalesced_into_burst coalesced_into_group_burst
group_same_prompt_deduped batched_single_flight group_disabled_while_queued empty_mention_cooldown
auto_url_duplicate_skipped auto_url_duplicate_replied auto_url_summary auto_url_async_dispatched auto_url_unreadable_skipped
auto_url_disabled auto_url_filtered auto_url_unverified auto_url_skipped auto_url_superseded auto_url_dispatch_failed auto_url_expired
sticker_saved command_handled proactive_cooldown proactive_disabled sticker_disabled sticker_only_no_match sticker_only planner_connection_failed
planner_skip outbound_deduped agent_replied group_repeater ambient_bubble delivery_unconfirmed
expired_before_submit retry_limit voice_synthesis_failed managed_voice_before_submit
text_input_missing text_input_focus text_input_draft text_input_empty text_input_changed text_window_blocked
group_msg_unverified group_chat_open_failed group_reply_expired text_input_retries_exhausted
turn_timeout_exceeded tool_not_found tool_disabled permission_denied tool_error rate_limited
download_timeout download_failed too_large too_long too_large_after_compress not_video unsupported
preview frame_missing hit miss missing skipped late_completed late_ack failed_before_submit
cjk_font_missing voice_too_long voice_download_failed voice_audio_invalid voice_provider_failed
voice_not_configured voice_network_failed voice_budget_failed voice_storage_failed
missing_credentials invalid_input link_timeout partial_result share_unavailable tool_call_budget_exceeded tools_disabled_for_turn
media_placeholder_without_image
""".split()) | share_review.ERRORS | frozenset(share_review.CATEGORIES)
STATES = frozenset("ok failed skipped pending inflight queued sent running uncertain rejected retry partial".split())


def code(value, choices=REASONS, fallback="other"):
    return value if type(value) is str and value in choices else fallback


def token(raw):
    return hashlib.sha256(raw.encode("utf8")).hexdigest()[:16] if raw else ""


def failure(exc):
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(exc, (httpx.ConnectError, ConnectionError)):
        return "connection"
    if type(exc).__name__ == "BudgetExceeded":
        return "budget_exceeded"
    return "error"


class _BeforeCommit:
    """Hold early timings (ASR, outer transactions) until the inbox row is durable."""
    def __init__(self, sink):
        self._sink = sink
        self._pending = []

    @property
    def adapter(self):
        return self._sink.adapter

    @property
    def policy(self):
        return getattr(self._sink, "policy", 0)

    def submit(self, event):
        if self._pending is None:
            self._sink.submit(event)
        elif len(self._pending) < 64:
            self._pending.append(event)
        else:
            self._sink.dropped += 1

    def accept(self):
        buffered, self._pending = self._pending, None
        for event in buffered or ():
            try:
                self._sink.submit(event)
            except Exception:
                pass


@dataclass(frozen=True)
class Event:
    trace: str
    span: str
    parent: str
    stage: str
    status: str
    name: str
    reason: str
    started: float
    duration: float
    count: int
    command: str
    attempt: str
    adapter: str


@dataclass(frozen=True)
class Context:
    sink: object
    trace: str
    room: str
    parent: str
    started: float


_current: ContextVar[Context | None] = ContextVar("message_trace", default=None)


def current_id():
    current = _current.get()
    return current.trace if current else ""


def link_follower(conn, leader):
    key = current_id()
    if not key or not leader:
        return
    try:
        conn.execute("UPDATE inbound_events SET leader_trace_id=? WHERE trace_id=? AND trace_id!='' "
                     "AND scope_id=(SELECT scope_id FROM inbound_events WHERE trace_id=? AND trace_id!='')",
                     (leader, key, leader))
        point("merge")
    except sqlite3.Error:
        pass


def link_batch(conn, task_ids):
    key = current_id()
    if not key or not task_ids:
        return
    try:
        conn.executemany("UPDATE inbound_events SET leader_trace_id=? WHERE event_id=("
                         "SELECT event_id FROM inbox_tasks WHERE task_id=?)",
                         ((key, task) for task in task_ids))
        point("merge", count=len(task_ids))
    except sqlite3.Error:
        pass


def trace_id(room):
    current = _current.get()
    return current.trace if current and current.room == room else ""


def record(sink, key, stage, *, name="", status="ok", reason="", count=0, started=None,
           duration=0.0, command="", attempt="", parent=None, span_id=""):
    if sink is None or not key:
        return
    try:
        if stage not in STAGES or not re.fullmatch("[0-9a-f]{32}", key):
            return
        if any(value and not re.fullmatch("[0-9a-f]{16}", value) for value in (span_id, parent)):
            return
        start = time.time() if started is None else float(started)
        event = Event(
            key, span_id or uuid.uuid4().hex[:16], key[:16] if parent is None else parent, stage,
            code(status, STATES, "failed"), code(name, LABELS, "unknown") if name else "",
            code(reason) if reason else "", start, min(max(0, float(duration)), 86400000),
            min(max(0, int(count)), 2**31 - 1), token(command), token(attempt), sink.adapter,
        )
        sink.submit(event)
    except Exception:
        # This path may be called by the outbox after a successful DB commit.
        return


def point(stage, **values):
    cur = _current.get()
    if cur:
        record(cur.sink, cur.trace, stage, parent=cur.parent, **values)


@contextmanager
def span(stage, **values):
    """Mark nested timing with monotonic durations. The caller owns the result."""
    cur = _current.get()
    if not cur:
        yield values
        return
    key = uuid.uuid4().hex[:16]
    marker = _current.set(replace(cur, parent=key))
    start, tick = time.time(), time.monotonic()
    try:
        yield values
    except BaseException as exc:
        values.update(status="failed", reason=values.get("reason") or failure(exc))
        raise
    finally:
        _current.reset(marker)
        point(stage, span_id=key, started=start, duration=(time.monotonic()-tick)*1000, **values)


def timed(stage, **values):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*a, **kw):
            if not _current.get():
                return fn(*a, **kw)
            with span(stage, **values):
                return fn(*a, **kw)
        return wrapped
    return decorate


def received(db, name):
    cur = _current.get()
    if cur:
        db.after_commit(cur.sink.accept)
        db.after_commit(lambda: record(cur.sink, cur.trace, "ingress", span_id=cur.trace[:16],
                                       parent="", name=name, count=cur.sink.policy, started=cur.started))


def queued(db, room, cid, kind):
    cur = _current.get()
    if cur and room == cur.room:
        at = time.time()
        db.after_commit(lambda: record(cur.sink, cur.trace, "enqueue", command=cid, name=kind, started=at,
                                       parent=cur.parent, status="queued"))


def delivered(db, sink, row, stage, **values):
    if sink is not None and row["trace_id"]:
        at = time.time()
        db.after_commit(lambda: record(sink, row["trace_id"], stage, started=at, command=row["command_id"],
                                       name=row["kind"], **values))


def traced(fn):
    @wraps(fn)
    def call(runtime, event):
        sink = getattr(runtime, "telemetry", None)
        if sink is None:
            return fn(runtime, event)
        key = uuid.uuid4().hex
        start, tick = time.time(), time.monotonic()
        gate = _BeforeCommit(sink)
        marker = _current.set(Context(gate, key, event.conversation_id, key[:16], start))
        reason, status = "", "failed"
        try:
            result = fn(runtime, event)
            reason = result.reason
            if reason == "group_not_enabled":
                sink.excluded += 1
            elif result.outbound_ids:
                status = "queued"
            elif reason == "auto_url_async_dispatched":
                status = "running"
            elif reason not in {"budget_exceeded", "auto_url_skipped", "auto_url_dispatch_failed",
                                "planner_connection_failed"}:
                status = "skipped"
            return result
        except BaseException as exc:
            reason = failure(exc)
            raise
        finally:
            _current.reset(marker)
            if reason not in {"group_not_enabled", "duplicate_event"}:
                duration = (time.monotonic() - tick) * 1000
                runtime.db.after_commit(lambda: record(gate, key, "route", status=status, reason=reason,
                                                       started=start, duration=duration))
    return call


@contextmanager
def resume(sink, key, room):
    if not sink or not key or _current.get():
        yield
        return
    marker = _current.set(Context(sink, key, room, key[:16], time.time()))
    try:
        yield
    finally:
        _current.reset(marker)
