"""Own the interval from claiming a synchronous turn to releasing its waiters."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import time
from typing import TYPE_CHECKING

from wechat_agent.core.coalescer import InflightTurn, normalize_dedup_text
from wechat_agent.core.hooks import observe
from wechat_agent.core.rendering import RenderedReply
from wechat_agent.observability import events
from wechat_agent.providers.base import CONNECTION_ERRORS
from wechat_agent.storage.turns import TurnBatch, allow_publish
from wechat_agent.types import Actor, Scope

if TYPE_CHECKING:
    from wechat_agent.core.session import SessionRuntime


@dataclass
class TurnWork:
    rt: SessionRuntime
    scope: Scope
    actor: Actor
    batch: TurnBatch
    text: str
    prompt: str
    token: InflightTurn | None = None
    rendered: RenderedReply | None = None
    committed: bool = False

    def claim(self, account_id, semantic_skip, trigger):
        with self.rt.db.transaction() as conn:
            self.batch, extra = self.batch.claim(conn, self.actor.user_id, account_id, semantic_skip, trigger)
            if self.batch.followers:
                events.link_batch(conn, self.batch.followers)
        if extra:
            key = normalize_dedup_text(self.text)
            self.text = "\n".join([self.text, *(line for line in extra if normalize_dedup_text(line) != key)])

    def may_publish(self, conn):
        return allow_publish(conn, self.scope, self.rt.allowed_peers, self.batch.leader, self.batch.followers)

    def skip(self, reason, *, limited=False):
        with self.rt.db.transaction() as conn:
            self.batch.settle(conn, reason, status="dropped" if limited else "done", release=limited)

    def publish(self, conn, outbound_ids, trigger, text="", *, empty=False):
        self.batch.settle(conn)
        if outbound_ids:
            self.rt.db.after_commit(partial(self._sent_to_queue, trigger, text, empty))

    def _sent_to_queue(self, trigger, text, empty):
        self.committed = True
        observe("notify_outbound", self.rt._notify_outbound)
        observe("reply_state", self._remember_reply, trigger, text, empty)

    def _remember_reply(self, trigger, text, empty):
        rt, scope, actor = self.rt, self.scope, self.actor
        now_done = time.time()
        with rt._rate_lock:
            rt._last_bot_reply_at[scope.scope_id] = now_done
            if empty:
                rt._last_empty_mention_reply_at[scope.scope_id] = now_done

        if scope.scope_type == "group":
            if text:
                rt._record_outbound_text(scope.scope_id, text)
            is_proactive_turn = trigger in ("group_repeater", "ambient_bubble")
            # A genuine text reply (even when initiated by ambient_bubble) means the bot
            # is now actively conversing with `actor.user_id`; refresh their dialog momentum
            # so an immediate follow-up is not silently dropped by proactive_cooldown.
            # Repeater chimes stay non-sticky.
            should_refresh_dialog = (
                (not is_proactive_turn)
                or (
                    rt.heartflow.mode == "soft"
                    and trigger == "ambient_bubble"
                    and bool(text)
                )
            )
            rt.heartflow.mark_reply(
                scope.scope_id,
                proactive=is_proactive_turn,
                sender_id=actor.user_id,
                refresh_dialog=should_refresh_dialog,
            )
            rt.heartflow.finish_turn(scope.scope_id, replied=True)
            with rt._rate_lock:
                # Reset ambient bubble counter on any bot reply so it never fires right after speaking
                rt._ambient_since_probe[scope.scope_id] = 0
                if is_proactive_turn:
                    rt._last_proactive_reply_at[scope.scope_id] = now_done
                if should_refresh_dialog:
                    rt._active_dialog_until[(scope.scope_id, actor.user_id)] = (
                        now_done + float(rt.config.in_dialog_window_s)
                    )

    def finish(self):
        # Followers claimed from the inbox are distinct from live same-intent waiters.
        # Only a committed send should suppress a waiting follow-up.
        try:
            if self.rendered:
                self.rendered.cleanup(self.rt.speech, self.committed)
            if self.prompt and not self.committed:
                self.rt._release_group_prompt(self.scope.scope_id, self.actor.user_id, self.prompt)
        finally:
            self.rt.coalescer.finish_inflight_turn(self.token, reply_committed=self.committed)


@contextmanager
def turn_work(rt, scope, actor, task_id, text, *, account_id, merge, semantic_skip, trigger, prompt, alert_group):
    work = TurnWork(rt, scope, actor, TurnBatch(scope.scope_id, task_id), text, prompt)
    try:
        if merge:
            work.claim(account_id, semantic_skip, trigger)
        work.token = rt.coalescer.begin_inflight_turn(
            scope_id=scope.scope_id, sender_id=actor.user_id, text=work.text,
        )
        yield work
    except Exception as exc:
        if not work.committed:
            with rt.db.transaction() as conn:
                failed = work.batch.settle(conn, events.failure(exc), status="failed", release=True)
            if failed and isinstance(exc, CONNECTION_ERRORS):
                rt._record_connection(True, alert_group)
        raise
    finally:
        # An embedded caller can own the outermost transaction.
        rt.db.after_rollback(work.finish)
        rt.db.after_commit(work.finish)
