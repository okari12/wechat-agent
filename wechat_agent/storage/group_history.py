"""Read one group's human conversation from the indexed transcript, in China time."""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from wechat_agent.storage.db import Database

TZ_CN = timezone(timedelta(hours=8))


def period_since(value: str) -> tuple[float, str]:
    now = datetime.fromtimestamp(time.time(), TZ_CN)
    if value.strip().lower() in ("本周", "week", "7d", "7天"):
        return (now - timedelta(days=7)).timestamp(), "近7天"
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(), "今日"


@dataclass(frozen=True)
class GroupHistory:
    db: Database
    scope_id: str
    event_id: str = ""

    @classmethod
    def for_request(cls, ctx):
        if ctx.scope.scope_type != "group":
            raise ValueError("group required")
        return cls(ctx.db, ctx.scope.scope_id, ctx.event_id)

    def _query(self, conn, *, since=None, sender_id=None, quote=False):
        # group_messages includes pre-migration rows and uses the original message
        # time for created_at. The row id fences later arrivals, including backfills.
        filters = ["g.scope_id=?", "g.is_bot=0", "g.created_at<=?",
                   "trim(g.content, char(9,10,13,32,12288)) NOT LIKE '/%'",
                   "trim(g.content, char(9,10,13,32,12288))<>''"]
        params = [self.scope_id, time.time()]
        if self.event_id:
            anchor = conn.execute(
                "SELECT g.id, n.account_id, n.msg_type, n.refer_event_id, n.refer_svrid, n.refer_summary "
                "FROM group_messages g LEFT JOIN normalized_messages n "
                "ON n.scope_id=g.scope_id AND n.event_id=g.event_id "
                "WHERE g.scope_id=? AND g.event_id=?", (self.scope_id, self.event_id),
            ).fetchone()
            if anchor:
                filters.append("g.id<?")
                params.append(anchor["id"])
                if anchor["account_id"]:
                    filters.append("EXISTS (SELECT 1 FROM normalized_messages n WHERE n.scope_id=g.scope_id "
                                   "AND n.event_id=g.event_id AND n.account_id=? AND n.is_bot=0)")
                    params.append(anchor["account_id"])
                if quote and (anchor["msg_type"] == "quote" or anchor["refer_event_id"]
                              or anchor["refer_svrid"] or anchor["refer_summary"]):
                    if not anchor["refer_event_id"]:
                        filters.append("0")
                    else:
                        filters.append("g.event_id=?")
                        params.append(anchor["refer_event_id"])
        if since is not None:
            filters.append("g.created_at>=?")
            params.append(since)
        if sender_id is not None:
            filters.append("g.sender_id=?")
            params.append(sender_id)
        return " FROM group_messages g WHERE " + " AND ".join(filters), params

    def recent(self, *, since=None, sender_id=None, limit=200, quote=False):
        with self.db.read() as conn:
            query, params = self._query(conn, since=since, sender_id=sender_id, quote=quote)
            rows = conn.execute("SELECT sender_id, sender_name, content, created_at" + query
                                + " ORDER BY created_at DESC, id DESC LIMIT ?",
                                (*params, max(1, min(1500, int(limit))))).fetchall()
        return list(reversed(rows))

    def ranking(self, since):
        with self.db.read() as conn:
            query, params = self._query(conn, since=since)
            return conn.execute(
                "WITH ranked AS (SELECT sender_id, sender_name AS name, "
                "count(*) OVER (PARTITION BY sender_id) AS cnt, "
                "row_number() OVER (PARTITION BY sender_id ORDER BY created_at DESC, id DESC) AS pos"
                + query + ") SELECT name, cnt FROM ranked WHERE pos=1 ORDER BY cnt DESC, sender_id LIMIT 10",
                params,
            ).fetchall()
