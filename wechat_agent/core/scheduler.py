"""Atomic SQLite-backed scheduler for reminders and daily group digests.

Key reliability invariants (per Astra architecture review):
1. `fire_due_reminders()` advances/marks each due reminder AND inserts its outbound command
   inside the SAME `BEGIN IMMEDIATE` SQLite transaction -> zero missed reminders on crash.
2. Daily digests claim `(group_id, biz_date)` atomically in `group_settings` before running.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from datetime import datetime
from itertools import islice
from typing import Callable

from wechat_agent.core.reminder_time import TZ_CN, next_trigger
from wechat_agent.storage.db import Database


def fire_due_reminders(db: Database, *, now: float | None = None, allowed_peers=None,
                       admin_user_id: str = "") -> list[str]:
    """Atomically transition due reminders and enqueue their outbound messages in ONE transaction."""
    ts = now if now is not None else time.time()
    enqueued: list[str] = []
    with db.transaction() as conn:
        rows = conn.execute(
            """
            SELECT r.id,r.scope_id,r.conversation_id,r.creator_name,r.content,r.trigger_at,r.repeat_spec
            FROM reminders r
            WHERE r.status='active' AND r.trigger_at<=?
              AND (r.scope_id='dm:' || r.conversation_id OR (
                EXISTS(SELECT 1 FROM scopes s WHERE s.scope_id=r.scope_id AND s.scope_type='group'
                  AND s.conversation_id=r.conversation_id AND s.enabled=1)
                AND (r.repeat_spec='' OR (r.creator_id!='' AND r.creator_id=?)
                  OR (r.creator_id!='' AND EXISTS(
                    SELECT 1 FROM group_member_access a WHERE a.scope_id=r.scope_id
                    AND a.permission='repeat_reminder'))
                  OR EXISTS(
                    SELECT 1 FROM member_grants g WHERE g.scope_id=r.scope_id AND g.user_id=r.creator_id
                    AND g.capability IN ('repeat_reminder','group_mod')))))
            ORDER BY r.trigger_at,r.id
            """,
            (ts, admin_user_id),
        ).fetchall()

        for r in rows:
            if allowed_peers is not None and r["conversation_id"] not in allowed_peers:
                continue
            rid = int(r["id"])
            conv_id = str(r["conversation_id"])
            is_group = str(r["scope_id"]).startswith("group:")
            who = str(r["creator_name"] or "").strip()
            tag = f"（{who} 设定）" if (is_group and who) else ""
            text = f"⏰ 定时提醒{tag}：{r['content']}"
            nxt = next_trigger(float(r["trigger_at"]), str(r["repeat_spec"] or ""), ts)
            if nxt is not None:
                conn.execute(
                    "UPDATE reminders SET trigger_at = ?, updated_at = ? WHERE id = ?",
                    (nxt, ts, rid),
                )
            else:
                conn.execute(
                    "UPDATE reminders SET status = 'fired', updated_at = ? WHERE id = ?",
                    (ts, rid),
                )

            cmd_id = f"remind-{rid}-{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO outbound_commands
                    (command_id, conversation_id, kind, text, media_url, media_file, status, attempts, lease_until, created_at, updated_at)
                VALUES (?, ?, 'text', ?, '', '', 'pending', 0, 0, ?, ?)
                """,
                (cmd_id, conv_id, text, ts, ts),
            )
            enqueued.append(cmd_id)

    return enqueued


def _due_digests(conn, dt, allowed_peers):
    today = dt.date().isoformat()
    rows = conn.execute(
        """
        SELECT gs.scope_id, gs.conversation_id, gs.digest_time
        FROM group_settings gs
        JOIN scopes s ON s.scope_id = gs.scope_id AND s.conversation_id = gs.conversation_id
        WHERE s.enabled=1 AND s.scope_type='group' AND s.scope_id='group:' || s.conversation_id
          AND gs.digest_time!='' AND gs.digest_last_date < ? AND trim(gs.digest_time)<=?
        ORDER BY gs.digest_time, gs.scope_id
        """,
        (today, dt.strftime("%H:%M")),
    )
    for row in rows:
        if allowed_peers is not None and row["conversation_id"] not in allowed_peers:
            continue
        if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", row["digest_time"].strip()):
            yield row["scope_id"], row["conversation_id"], today


def claim_due_digests(db: Database, *, now_dt: datetime | None = None, allowed_peers=None,
                      one: bool = False) -> list[tuple[str, str, str]]:
    """Claim (scope_id, conversation_id, biz_date) atomically. Workers take one at a time."""
    dt = now_dt or datetime.now(TZ_CN)
    dt = dt.astimezone(TZ_CN) if dt.tzinfo else dt.replace(tzinfo=TZ_CN)
    with db.transaction() as conn:
        due = _due_digests(conn, dt, allowed_peers)
        claimed = list(islice(due, 1)) if one else list(due)
        for scope, _, date in claimed:
            conn.execute(
                "UPDATE group_settings SET digest_last_date=?, updated_at=? WHERE scope_id=?",
                (date, dt.timestamp(), scope),
            )
        return claimed


class BackgroundScheduler:
    """Lightweight daemon thread ticking reminders, digests, diagnosis, and consolidation."""

    def __init__(
        self,
        *,
        db: Database,
        on_outbound_added: Callable[[], None],
        on_recover_links: Callable[[], None] | None = None,
        on_digest_due: Callable[[str, str, str], None] | None = None,
        on_diagnosis_due: Callable[[], None] | None = None,
        on_consolidation_due: Callable[[], None] | None = None,
        diagnosis_interval_s: float = 21600.0,
        consolidation_interval_s: float = 21600.0,
        consolidation_join_timeout_s: float = 5.0,
        interval_s: float = 10.0,
        admin_user_id: str = "",
    ) -> None:
        self.allowed_peers = None
        self._admin_user_id = admin_user_id
        self._db = db
        self._on_outbound_added = on_outbound_added
        self._on_recover_links = on_recover_links
        self._on_digest_due = on_digest_due
        self._on_diagnosis_due = on_diagnosis_due
        self._diagnosis_interval_s = max(0.0, float(diagnosis_interval_s))
        self._last_diagnosis_ts: float = time.time()
        self._on_consolidation_due = on_consolidation_due
        self._consolidation_interval_s = max(0.0, float(consolidation_interval_s))
        self._last_consolidation_ts: float = time.time()
        self._join_timeout_s = max(0.0, float(consolidation_join_timeout_s))
        self._workers: dict[str, threading.Thread] = {}
        self._workers_lock = threading.Lock()
        self._interval_s = max(1.0, interval_s)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def stopping(self) -> bool:
        """True once shutdown began; long-running background callbacks should abort."""
        return self._stop.is_set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="agent-scheduler", daemon=True)
        self._thread.start()

    def stop(self, *, timeout_s: float | None = None) -> None:
        self._stop.set()
        self.wait_for_idle(self._join_timeout_s if timeout_s is None else timeout_s)

    def wait_for_idle(self, timeout_s: float) -> bool:
        """Wait on one deadline. After stop(), no new worker can be admitted."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._workers_lock:
            threads = (self._thread, *self._workers.values())
        for thread in threads:
            if thread is None or not thread.is_alive():
                continue
            if thread is threading.current_thread():
                return False
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
        return True

    def _launch_once(self, name: str, work: Callable[[], None]) -> bool:
        """Each slow callback can have at most one live thread, with no in-memory backlog."""
        def run():
            try:
                if not self.stopping:
                    work()
            except Exception as exc:
                print(f"[scheduler:{name}-err] {type(exc).__name__}", flush=True)

        with self._workers_lock:
            previous = self._workers.get(name)
            if self.stopping or (previous is not None and previous.is_alive()):
                return False
            thread = threading.Thread(target=run, name=f"agent-{name}", daemon=True)
            self._workers[name] = thread
            thread.start()
            return True

    def _run_digests(self) -> None:
        # Claim only when a worker is ready. A restart leaves other groups eligible.
        while not self.stopping:
            due = claim_due_digests(self._db, allowed_peers=self.allowed_peers, one=True)
            if not due:
                return
            try:
                self._on_digest_due(*due[0])
            except Exception as exc:
                print(f"[scheduler:digest-err] {type(exc).__name__}", flush=True)

    def tick_once(self) -> None:
        if self.stopping:
            return
        fired = fire_due_reminders(self._db, allowed_peers=self.allowed_peers, admin_user_id=self._admin_user_id)
        if fired:
            self._on_outbound_added()
        if self._on_recover_links and not self.stopping:
            try:
                self._on_recover_links()
            except Exception as exc:
                print(f"[scheduler:link-recovery] {type(exc).__name__}", flush=True)
        if self._on_digest_due is not None and not self.stopping:
            # A read-only preflight keeps idle ticks cheap. The worker rechecks in its write transaction.
            with self._db.read() as conn:
                ready = next(_due_digests(conn, datetime.now(TZ_CN), self.allowed_peers), None)
            if ready:
                self._launch_once("digest", self._run_digests)
        now_ts = time.time()
        if (self._on_diagnosis_due is not None and self._diagnosis_interval_s > 0
                and now_ts - self._last_diagnosis_ts >= self._diagnosis_interval_s):
            if self._launch_once("diagnosis", self._on_diagnosis_due):
                self._last_diagnosis_ts = now_ts
        if (self._on_consolidation_due is not None and self._consolidation_interval_s > 0
                and now_ts - self._last_consolidation_ts >= self._consolidation_interval_s):
            if self._launch_once("consolidation", self._on_consolidation_due):
                self._last_consolidation_ts = now_ts

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception as exc:
                print(f"[scheduler:err] {type(exc).__name__}", flush=True)
            self._stop.wait(self._interval_s)
