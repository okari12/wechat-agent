"""Atomic SQLite-backed scheduler for reminders and daily group digests.

Key reliability invariants (per Astra architecture review):
1. `fire_due_reminders()` advances/marks each due reminder AND inserts its outbound command
   inside the SAME `BEGIN IMMEDIATE` SQLite transaction -> zero missed reminders on crash.
2. Daily digests claim `(group_id, biz_date)` atomically in `group_settings` before running.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable

from wechat_agent.storage.db import Database

TZ_CN = timezone(timedelta(hours=8))


def _next_trigger(prev_ts: float, repeat_spec: str) -> float | None:
    if repeat_spec == "daily":
        return prev_ts + 86400.0
    if repeat_spec == "weekly":
        return prev_ts + 7 * 86400.0
    return None


def fire_due_reminders(db: Database, *, now: float | None = None) -> list[str]:
    """Atomically transition due reminders and enqueue their outbound messages in ONE transaction."""
    ts = now if now is not None else time.time()
    enqueued: list[str] = []
    with db.transaction() as conn:
        rows = conn.execute(
            """
            SELECT id, scope_id, conversation_id, creator_name, content, trigger_at, repeat_spec
            FROM reminders
            WHERE status = 'active' AND trigger_at <= ?
            ORDER BY trigger_at ASC
            """,
            (ts,),
        ).fetchall()

        for r in rows:
            rid = int(r["id"])
            conv_id = str(r["conversation_id"])
            is_group = str(r["scope_id"]).startswith("group:")
            who = str(r["creator_name"] or "").strip()
            tag = f"（{who} 设定）" if (is_group and who) else ""
            text = f"⏰ 定时提醒{tag}：{r['content']}"
            nxt = _next_trigger(float(r["trigger_at"]), str(r["repeat_spec"] or ""))
            if nxt is not None:
                while nxt <= ts:
                    nxt = _next_trigger(nxt, str(r["repeat_spec"])) or (ts + 86400.0)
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


def claim_due_digests(db: Database, *, now_dt: datetime | None = None) -> list[tuple[str, str, str]]:
    """Atomically claim groups whose daily digest HH:MM has arrived today.

    Returns list of `(scope_id, conversation_id, biz_date)`.
    """
    dt = now_dt or datetime.now(TZ_CN)
    today_str = dt.strftime("%Y-%m-%d")
    hhmm_now = dt.strftime("%H:%M")
    claimed: list[tuple[str, str, str]] = []

    with db.transaction() as conn:
        rows = conn.execute(
            """
            SELECT gs.scope_id, gs.conversation_id, gs.digest_time, gs.digest_last_date
            FROM group_settings gs
            JOIN scopes s ON s.scope_id = gs.scope_id
            WHERE s.enabled = 1 AND gs.digest_time != '' AND gs.digest_last_date != ?
            """,
            (today_str,),
        ).fetchall()
        for r in rows:
            target_hhmm = str(r["digest_time"]).strip()
            if hhmm_now >= target_hhmm:
                conn.execute(
                    "UPDATE group_settings SET digest_last_date = ?, updated_at = ? WHERE scope_id = ?",
                    (today_str, dt.timestamp(), r["scope_id"]),
                )
                claimed.append((str(r["scope_id"]), str(r["conversation_id"]), today_str))
    return claimed


class BackgroundScheduler:
    """Lightweight daemon thread ticking reminders, daily digests, and offline diagnosis."""

    def __init__(
        self,
        *,
        db: Database,
        on_outbound_added: Callable[[], None],
        on_digest_due: Callable[[str, str, str], None] | None = None,
        on_diagnosis_due: Callable[[], None] | None = None,
        diagnosis_interval_s: float = 21600.0,
        interval_s: float = 10.0,
    ) -> None:
        self._db = db
        self._on_outbound_added = on_outbound_added
        self._on_digest_due = on_digest_due
        self._on_diagnosis_due = on_diagnosis_due
        self._diagnosis_interval_s = max(0.0, float(diagnosis_interval_s))
        self._last_diagnosis_ts: float = time.time()
        self._interval_s = max(1.0, interval_s)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="agent-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def tick_once(self) -> None:
        fired = fire_due_reminders(self._db)
        if fired:
            self._on_outbound_added()
        if self._on_digest_due is not None:
            for scope_id, conv_id, biz_date in claim_due_digests(self._db):
                try:
                    self._on_digest_due(scope_id, conv_id, biz_date)
                except Exception as exc:
                    print(f"[scheduler:digest-err] {scope_id} {exc!r}", flush=True)
        if self._on_diagnosis_due is not None and self._diagnosis_interval_s > 0:
            now_ts = time.time()
            if (now_ts - self._last_diagnosis_ts) >= self._diagnosis_interval_s:
                self._last_diagnosis_ts = now_ts
                try:
                    self._on_diagnosis_due()
                except Exception as exc:
                    print(f"[scheduler:diagnosis-err] {exc!r}", flush=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception as exc:
                print(f"[scheduler:err] {exc!r}", flush=True)
            self._stop.wait(self._interval_s)
