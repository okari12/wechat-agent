"""Scoped lifecycle of automatic share cards, from claim to atomic publication."""
from __future__ import annotations

import json
import tempfile
import time
import uuid
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path

from wechat_agent.core.hooks import observe
from wechat_agent.core.links import ShareCard
from wechat_agent.core.preprocess import preprocess_inbound
from wechat_agent.features import disabled_features
from wechat_agent.observability import events
from wechat_agent.core.outcome import ProcessOutcome
from wechat_agent.core.video_limits import read_video_limits
from wechat_agent.core.wechat_text import wechat_text
from wechat_agent.tools import share_policy
from wechat_agent.tools.share_cache import publish_files
from wechat_agent.tools.share_source import Target, canonicalize_social_url, source_for_event
from wechat_agent.tools.web import UnavailableShare, lookup_blocked_url, save_last_share
from wechat_agent.types import OutboundItem, Scope

LEASE_S = 600
MAX_ATTEMPTS = 2


@dataclass(frozen=True)
class LinkJob:
    task_id: str
    event_id: str
    scope: Scope
    account_id: str
    url: str
    text: str
    key: str
    owner: str
    explicit: bool = False
    card: ShareCard | None = None


def _skip(reason):
    return ProcessOutcome(accepted=True, ambient_only=True, reason=reason)


def _owns(conn, job):
    return conn.execute(
        "SELECT 1 FROM inbox_tasks WHERE task_id=? AND scope_id=? AND status='running' "
        "AND job_owner=? AND job_until>?", (job.task_id, job.scope.scope_id, job.owner, time.time()),
    ).fetchone()


def _enabled(conn, job, allowed):
    if allowed is not None and job.scope.conversation_id not in allowed:
        return None
    row = conn.execute(
        "SELECT s.persona,g.disabled_tools_json FROM scopes s JOIN group_settings g ON g.scope_id=s.scope_id "
        "WHERE s.scope_id=? AND s.conversation_id=? AND s.enabled=1 AND g.auto_url_summary=1",
        (job.scope.scope_id, job.scope.conversation_id),
    ).fetchone()
    if not row:
        return None
    if "read_url" in disabled_features(row["disabled_tools_json"]):
        return None
    return row["persona"]


def _outbound(config, text, media):
    if not media or not config.link_merge_forward:
        return ((OutboundItem(text=text),) if text else ()) + media
    data = {"text": text, "items": [
        {"kind": i.kind, "mediaUrl": i.media_url, "mediaFile": i.media_file} for i in media if i.media_url
    ]}
    if config.link_merge_forward_staging_chat:
        data["stagingChat"] = config.link_merge_forward_staging_chat
    return (OutboundItem(kind="forward_bundle", text=json.dumps(data, ensure_ascii=False)),)


class LinkJobs:
    def __init__(self, runtime):
        self.rt = runtime
        self.review_version = share_policy.version(runtime.config.link_review_topics)

    def excluded(self, scope_id, text, urls=()):
        """Local checks also apply when a question with a URL goes straight to the model."""
        with share_policy.reviewing(self.rt.provider, self.rt.config.link_review_topics):
            return share_policy.blocked(text=text) or any(
                lookup_blocked_url(self.rt.db, scope_id, url) for url in urls
            )

    def repeated_notice(self, scope, event, *, url=""):
        """Compare the actual scoped targets, not the generic text of two refusal notices."""
        window = self.rt.config.output_dedup_window_s
        if scope.scope_type != "group" or not self.review_version or window <= 0:
            return False
        db = self.rt.db
        with db.read() as conn:
            recent = conn.execute(
                "SELECT substr(m.event_id, 5) FROM normalized_messages m "
                "JOIN outbound_commands c ON c.command_id=m.outbound_command_id "
                "WHERE m.scope_id=? AND m.account_id=? AND m.is_bot=1 AND m.content=? "
                "AND m.source_time>=? AND c.conversation_id=? AND c.status IN ('pending','inflight','sent') "
                "ORDER BY m.source_time DESC LIMIT 10",
                (scope.scope_id, event.account_id, share_policy.SKIP, time.time() - window, scope.conversation_id),
            ).fetchall()
        if not recent:
            return False

        def target(event_id):
            source = source_for_event(db, scope.scope_id, event_id)
            return canonicalize_social_url(source.url) if source else ""

        key = canonicalize_social_url(url) if url else target(event.event_id)
        return bool(key and any(target(row[0]) == key for row in recent))

    def seen_key(self, scope_id):
        suffix = f":{self.review_version}" if self.review_version else ""
        return f"auto_url_seen:{scope_id}{suffix}"

    def duplicate(self, scope, event, task_id, key, *, explicit):
        """An explicit re-share gets one text receipt, without another model or media request."""
        rt = self.rt
        job = LinkJob(task_id, event.event_id, scope, event.account_id, key, "", key, "", explicit)
        with rt.db.transaction() as conn:
            persona = _enabled(conn, job, rt.allowed_peers) if explicit else None
            seen = explicit and key in rt._load_persisted_scope_urls(
                scope.scope_id, now=time.time(), window_s=rt.config.auto_url_dedup_window_s,
            )
            return self._duplicate_in_tx(conn, job, persona, seen)

    def _duplicate_in_tx(self, conn, job, persona, seen):
        rt = self.rt
        reply = job.explicit and persona is not None
        reason = "auto_url_duplicate_replied" if reply else "auto_url_duplicate_skipped"
        if job.owner:
            changed = self._finish(conn, job, "done", reason)
        else:
            changed = conn.execute(
                "UPDATE inbox_tasks SET status='done',error=?,updated_at=? "
                "WHERE task_id=? AND scope_id=? AND status='pending'",
                (reason, time.time(), job.task_id, job.scope.scope_id),
            ).rowcount
        if not changed:
            return _skip("auto_url_superseded")
        if not reply:
            return _skip(reason)
        text = "这条链接刚才解析过了，想了解哪一部分可以直接问我。" if seen else "这条链接还在解析中，稍等一下。"
        ids = rt._enqueue_outbound_in_tx(
            conn, conversation_id=job.scope.conversation_id, items=(OutboundItem(text=text),),
        )
        rt._record_bot_silver_in_tx(conn, scope=job.scope, event_id=job.event_id, persona=persona,
                                   text=text, outbound_ids=ids, account_id=job.account_id)
        rt.db.after_commit(lambda: observe("link_notify", rt._notify_outbound))
        return ProcessOutcome(accepted=True, reply_text=text, outbound_ids=tuple(ids), reason=reason)

    def start(self, scope, event, task_id, url, text, parser, *, explicit=False, card=None):
        job = LinkJob(task_id, event.event_id, scope, event.account_id, url, text,
                      canonicalize_social_url(url) or url, uuid.uuid4().hex, explicit, card)
        now = time.time()
        with self.rt.db.transaction() as conn:
            changed = conn.execute(
                "UPDATE inbox_tasks SET status='running',job_owner=?,job_until=?,job_attempts=1,updated_at=? "
                "WHERE task_id=? AND scope_id=? AND status='pending'",
                (job.owner, now + LEASE_S, now, task_id, scope.scope_id),
            ).rowcount
        if not changed:
            return _skip("auto_url_superseded")
        if self.rt.config.auto_url_async:
            return self._submit(job, parser)
        return self._run(job, parser)

    def _submit(self, job, parser):
        rt = self.rt
        rt._begin_work()
        observe("progress", rt.progress, job.event_id, "解析链接")
        try:
            rt._url_executor.submit(copy_context().run, self._background, job, parser)
        except Exception:
            try:
                return self._drop(job, "auto_url_dispatch_failed", "failed")
            finally:
                rt._end_work()
        return ProcessOutcome(accepted=True, reason="auto_url_async_dispatched")

    def _background(self, job, parser):
        result = None
        try:
            with self.rt.billing.scope(job.scope.scope_id, event_id=job.event_id):
                result = self._run(job, parser)
        finally:
            try:
                stage = "解析失败"
                if result and result.outbound_ids:
                    stage = "等待发送"
                elif result and result.reason not in ("auto_url_skipped", "auto_url_unverified"):
                    stage = "无需回复"
                if not result or result.reason != "auto_url_superseded":
                    observe("progress", self.rt.progress, job.event_id, stage, result.outbound_ids if result else ())
            finally:
                self.rt._end_work()

    def _drop(self, job, reason, status="dropped"):
        with self.rt.db.transaction() as conn:
            changed = self._finish(conn, job, status, reason)
        if not changed:
            return _skip("auto_url_superseded")
        with self.rt._rate_lock:
            self.rt._recent_scope_urls.pop((job.scope.scope_id, job.key), None)
        return _skip(reason)

    @staticmethod
    def _finish(conn, job, status, error):
        return conn.execute(
            "UPDATE inbox_tasks SET status=?,error=?,job_owner='',job_until=0,updated_at=? "
            "WHERE task_id=? AND status='running' AND job_owner=?",
            (status, error, time.time(), job.task_id, job.owner),
        ).rowcount

    def _run(self, job, parser):
        with events.span("link", name="url_summary") as stage:
            outcome = self._parse_and_commit(job, parser)
            stage.update(reason=outcome.reason, count=len(outcome.outbound_ids),
                         status="queued" if outcome.outbound_ids else
                         "failed" if outcome.reason in ("auto_url_skipped", "auto_url_unverified") else "skipped")
            return outcome

    def _parse_and_commit(self, job, parser):
        rt = self.rt
        cfg = rt.config
        published = []
        committed = False
        try:
            with rt.db.read() as conn:
                if not _owns(conn, job):
                    return _skip("auto_url_superseded")
                enabled = _enabled(conn, job, rt.allowed_peers)
                limits, _ = read_video_limits(conn, cfg)
            if enabled is None:
                return self._drop(job, "auto_url_disabled")
            cfg.media_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=cfg.media_dir, prefix=".link-") as folder:
                work = Path(folder)
                x_key = cfg.x_read_key
                extra_kw = {"twitterapi_io_key": x_key} if x_key else {}
                reply = parser(
                    provider=rt.provider, url=job.url, fallback_text=job.text,
                    card=job.card, review_topics=cfg.link_review_topics,
                    media_dir=work, cache_root=cfg.media_dir,
                    max_video_bytes=limits.max_video_mb * 1024 * 1024,
                    video_target_bytes=limits.video_target_mb * 1024 * 1024,
                    video_send_max_bytes=limits.video_send_max_mb * 1024 * 1024,
                    max_video_duration_s=limits.video_max_duration_s,
                    bilibili_max_duration_s=limits.bilibili_video_max_duration_s,
                    cache_ttl_s=max(0.0, float(cfg.url_cache_ttl_s)), db=rt.db, scope_id=job.scope.scope_id,
                    **extra_kw,
                )
                text, media, share = reply
                if (share or {}).get("filtered") and not job.explicit:
                    if share.get("unverified"):
                        return self._drop(job, "auto_url_unverified", "failed")
                    return self._drop(job, "auto_url_filtered", "done")
                text = wechat_text(text)
                if not text and not media:
                    return self._drop(job, "auto_url_unreadable_skipped", "done")
                media, share = publish_files(work, cfg.media_dir, media, share, published)
            with rt._scope_lock(job.scope.scope_id):
                if text == share_policy.SKIP and self.repeated_notice(job.scope, job, url=job.url):
                    return self._drop(job, "outbound_deduped", "done")
                result = self._commit(job, text, media, share, readable=not isinstance(reply, UnavailableShare))
                committed = result.reason == "auto_url_summary" and bool(result.outbound_ids)
                return result
        except Exception:
            return self._drop(job, "auto_url_skipped")
        finally:
            if not committed:
                for path in published:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _commit(self, job, text, media, share, *, readable):
        rt = self.rt
        scope = job.scope
        resolved = (share or {}).get("url") or ""
        resolved = canonicalize_social_url(resolved) or resolved
        keys = [job.key] + ([resolved] if resolved and resolved != job.key else [])
        items = _outbound(rt.config, text, media)
        with rt.db.transaction() as conn:
            now = time.time()
            if not _owns(conn, job):
                return _skip("auto_url_superseded")
            persona = _enabled(conn, job, rt.allowed_peers)
            if persona is None:
                return self._drop(job, "auto_url_disabled")
            seen = rt._load_persisted_scope_urls(
                scope.scope_id, now=now, window_s=rt.config.auto_url_dedup_window_s,
            )
            duplicate = job.key in seen or (
                len(keys) > 1 and rt._is_scope_url_seen(scope.scope_id, resolved, now=now)
            )
            if duplicate:
                # An alternative short link inherits the original expiry. Never mark
                # a still-running target successful if only its reservation exists.
                stamp = seen.get(job.key, seen.get(resolved))
                if stamp is not None and job.key not in seen:
                    observe("link_cache", rt._persist_scope_url_seen, scope.scope_id, [job.key], now=stamp)
                outcome = self._duplicate_in_tx(conn, job, persona, stamp is not None)
            else:
                source = Target.parse(job.url)
                if (share is not None and not share.get("filtered") and source
                        and source.cache_key and rt.config.url_cache_ttl_s > 0):
                    save_last_share(rt.db, scope.scope_id, share, account_id=job.account_id)
                ids = rt._enqueue_outbound_in_tx(conn, conversation_id=scope.conversation_id, items=items)
                rt._record_bot_silver_in_tx(
                    conn, scope=scope, event_id=job.event_id, persona=persona, text=text,
                    outbound_ids=ids, outbound_items=items, account_id=job.account_id,
                )
                self._finish(conn, job, "done", "")
                if readable:
                    observe("link_cache", rt._persist_scope_url_seen, scope.scope_id, keys, now=now)
        if duplicate:
            with rt._rate_lock:
                if stamp is None:
                    rt._recent_scope_urls.pop((scope.scope_id, job.key), None)
                else:
                    rt._recent_scope_urls[(scope.scope_id, job.key)] = stamp
            return outcome
        observe("link_notify", rt._notify_outbound)
        with rt._rate_lock:
            if readable:
                for key in keys:
                    rt._recent_scope_urls[(scope.scope_id, key)] = now
            else:
                rt._recent_scope_urls.pop((scope.scope_id, job.key), None)
        return ProcessOutcome(accepted=True, reply_text=text, outbound_ids=tuple(ids), reason="auto_url_summary")

    def recover(self, parser):
        """Take over expired tasks once. The old owner can no longer publish."""
        rt = self.rt
        now = time.time()
        jobs = []
        allowed = None if rt.allowed_peers is None else json.dumps(list(rt.allowed_peers))
        with rt.db.transaction() as conn:
            rows = conn.execute(
                "SELECT t.*,s.conversation_id,s.context_version,e.account_id,e.trace_id,e.raw_msg_type,e.raw_payload FROM inbox_tasks t "
                "JOIN scopes s ON s.scope_id=t.scope_id LEFT JOIN inbound_events e ON e.event_id=t.event_id "
                "WHERE t.status='running' AND s.scope_type='group' AND t.job_until<=? "
                "AND (? IS NULL OR s.conversation_id IN "
                "(SELECT value FROM json_each(?))) ORDER BY t.created_at LIMIT 10", (now, allowed, allowed),
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError):
                    payload = {}
                url = payload.get("auto_url") if isinstance(payload, dict) else None
                if (not isinstance(url, str) or not url or not isinstance(payload.get("text"), str)
                        or not 0 < row["job_attempts"] < MAX_ATTEMPTS
                        or now - row["created_at"] > LEASE_S * MAX_ATTEMPTS):
                    conn.execute("UPDATE inbox_tasks SET status='dropped',error='auto_url_expired',"
                                 "job_until=0,job_owner='',updated_at=? WHERE task_id=?", (now, row["task_id"]))
                    continue
                scope = Scope("group", row["scope_id"], row["conversation_id"], row["context_version"])
                owner = uuid.uuid4().hex
                conn.execute("UPDATE inbox_tasks SET job_owner=?,job_until=?,job_attempts=job_attempts+1,"
                             "updated_at=? WHERE task_id=?", (owner, now + LEASE_S, now, row["task_id"]))
                parsed = preprocess_inbound(
                    raw_msg_type=row["raw_msg_type"] or "", raw_payload=row["raw_payload"] or "",
                    fallback_text="", has_media=False,
                )
                job = LinkJob(row["task_id"], row["event_id"], scope, row["account_id"] or "",
                              url, payload["text"], canonicalize_social_url(url) or url, owner,
                              bool(payload.get("explicit")), parsed.card)
                jobs.append((job, row["trace_id"]))
        for job, trace in jobs:
            with events.resume(rt.telemetry, trace, job.scope.conversation_id):
                self._submit(job, parser)
        return len(jobs)
