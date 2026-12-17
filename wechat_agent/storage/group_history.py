"""Scope-bound, bounded access to the current transcript and older group rows."""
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


_HUMAN = ("is_bot=0 AND trim(content, char(9,10,13,32,12288)) NOT LIKE '/%' "
          "AND trim(content, char(9,10,13,32,12288))<>''")
_NEWEST = "created_at DESC, current_copy DESC, id DESC"


@dataclass(frozen=True)
class ReportData:
    total: int
    people: int
    characters: int
    hours: tuple[int, ...]
    formats: tuple[int, ...]  # text, shared links/cards, other media, stickers
    sample: tuple[dict, ...]

    @property
    def stickers(self):
        return self.formats[3]


@dataclass(frozen=True)
class Window:
    source: str
    params: tuple

    def ranking(self, conn):
        return conn.execute(
            "WITH ranked AS (SELECT coalesce(nullif(sender_id,''),sender_name) AS uid, sender_name AS name, "
            "count(*) OVER (PARTITION BY coalesce(nullif(sender_id,''),sender_name)) AS cnt, "
            "row_number() OVER (PARTITION BY coalesce(nullif(sender_id,''),sender_name) ORDER BY "
            + _NEWEST + ") AS pos FROM " + self.source + " WHERE " + _HUMAN +
            ") SELECT name,cnt FROM ranked WHERE pos=1 ORDER BY cnt DESC,uid LIMIT 10", self.params,
        ).fetchall()

    def search(self, conn, *, query, sender_id, sender_name, limit):
        clauses = ["1"]
        params = list(self.params)
        if query:
            # Treat '%' and '_' in messages as literal text.
            clauses.append("(instr(lower(content),lower(?)) OR instr(lower(refer_summary),lower(?)) "
                           "OR instr(lower(media_summary),lower(?)))")
            params.extend([query] * 3)
        if sender_id:
            clauses.append("is_bot=0 AND sender_id=?")
            params.append(sender_id)
        elif sender_name:
            clauses.append("is_bot=0 AND instr(lower(sender_name),lower(?))")
            params.append(sender_name)
        sql = " FROM " + self.source + " WHERE " + " AND ".join(clauses)
        total, earliest = conn.execute("SELECT COUNT(*),MIN(created_at)" + sql, params).fetchone()
        selected = conn.execute(
            "SELECT substr(sender_name,1,96) AS sender_name,is_bot,substr(content,1,220) AS content,"
            "substr(refer_summary,1,120) AS refer_summary,substr(media_id,1,160) AS media_id,"
            "substr(media_summary,1,1200) AS media_summary,created_at AS source_time"
            + sql + " ORDER BY " + _NEWEST + " LIMIT ?", (*params, limit),
        ).fetchall()
        stats = self.ranking(conn) if not query and not sender_name else ()
        return [dict(r) for r in reversed(selected)], total, earliest, [(r["name"], r["cnt"]) for r in stats]


@dataclass(frozen=True)
class Transcript:
    db: Database
    scope_id: str
    event_id: str = ""
    scheduled: bool = False

    def window(self, conn, *, since=0, quote=False):
        # Use insertion ids as well as source time: backfills received during a
        # turn must not change its history, even if the messages have old dates.
        args = (self.scope_id, since, time.time())
        live = ["scope_id=?", "source_time BETWEEN ? AND ?"]
        older = ["scope_id=?", "created_at BETWEEN ? AND ?"]
        current, legacy = list(args), list(args)
        if self.scheduled:
            # No triggering message to bind a digest to an account. Never join two histories.
            accounts = conn.execute(
                "SELECT DISTINCT account_id FROM normalized_messages "
                "WHERE scope_id=? AND source_time BETWEEN ? AND ? AND is_bot=0 LIMIT 2", args,
            ).fetchall()
            if len(accounts) > 1:
                live.append("0")
                older.append("0")
            elif accounts and accounts[0][0]:
                live.append("account_id=?")
                current.append(accounts[0][0])
                older.append("0")
        elif self.event_id:
            key = (self.scope_id, self.event_id)
            anchor = conn.execute(
                "SELECT id,account_id,msg_type,refer_event_id,refer_svrid,refer_summary "
                "FROM normalized_messages WHERE scope_id=? AND event_id=?", key).fetchone()
            previous = conn.execute("SELECT id FROM group_messages WHERE scope_id=? AND event_id=?", key).fetchone()
            if previous:
                older.append("g.id<?")
                legacy.append(previous[0])
            if anchor:
                live.extend(["id<?", "account_id=?"])
                current.extend([anchor["id"], anchor["account_id"]])
                if anchor["account_id"]:
                    older.append("0")  # legacy-only records have no provable account
                if quote and (anchor["msg_type"] == "quote" or anchor["refer_event_id"]
                              or anchor["refer_svrid"] or anchor["refer_summary"]):
                    older.append("0")
                    if anchor["refer_event_id"]:
                        live.append("event_id=?")
                        current.append(anchor["refer_event_id"])
                    else:
                        live.append("0")

        # Prefer the normalized row even if its current contents no longer match
        # a search term. A legacy mirror must not resurrect an old version.
        source = (
            "(SELECT id,1 AS current_copy,sender_id,sender_name,is_bot,source_time AS created_at,"
            "coalesce(nullif(n.content,''),(SELECT content FROM group_messages g WHERE g.scope_id=n.scope_id "
            "AND g.event_id=n.event_id),'') AS content,refer_summary,media_id,media_summary,msg_type "
            "FROM normalized_messages n WHERE " + " AND ".join(live) +
            " UNION ALL SELECT id,0,sender_id,sender_name,is_bot,created_at,content,'','','','text' "
            "FROM group_messages g WHERE " + " AND ".join(older) +
            " AND NOT EXISTS (SELECT 1 FROM normalized_messages n "
            "WHERE n.scope_id=g.scope_id AND n.event_id=g.event_id))"
        )
        return Window(source, (*current, *legacy))


class GroupHistory(Transcript):
    @classmethod
    def for_request(cls, ctx):
        if ctx.scope.scope_type != "group":
            raise ValueError("group required")
        return cls(ctx.db, ctx.scope.scope_id, ctx.event_id,
                   scheduled=getattr(getattr(ctx, "actor", None), "kind", "") == "system")

    def recent(self, *, since=None, sender_id=None, limit=200, quote=False):
        with self.db.read() as conn:
            window = self.window(conn, since=since or 0, quote=quote)
            sql = "SELECT sender_id,sender_name,content,created_at FROM " + window.source + " WHERE " + _HUMAN
            args = list(window.params)
            if sender_id is not None:
                sql += " AND sender_id=?"
                args.append(sender_id)
            rows = conn.execute(sql + " ORDER BY " + _NEWEST + " LIMIT ?",
                                (*args, max(1, min(1500, int(limit))))).fetchall()
        return list(reversed(rows))

    def report(self, since):
        """Aggregate all eligible rows. Only send a bounded, time-spread sample to the model."""
        hours = [0] * 24
        formats = [0] * 4
        characters = 0
        with self.db.read() as conn:
            window = self.window(conn, since=since)
            base = (
                "WITH human AS (SELECT *,CASE "
                "WHEN msg_type='sticker' OR content IN ('[表情包]','[动画表情]','[表情]') THEN 3 "
                "WHEN msg_type IN ('image','voice','video','file') OR content IN ('[图片]','[语音]','[视频]') THEN 2 "
                "WHEN msg_type IN ('card','forward') OR content LIKE '%https://%' OR content LIKE '%http://%' THEN 1 "
                "ELSE 0 END AS category FROM " + window.source + " WHERE " + _HUMAN + ") "
            )
            people = conn.execute(
                base + "SELECT count(DISTINCT coalesce(nullif(sender_id,''),sender_name)) FROM human", window.params,
            ).fetchone()[0]
            for hour, kind, count, chars in conn.execute(
                base + "SELECT cast(strftime('%H',created_at,'unixepoch','+8 hours') AS integer),category,"
                "count(*),sum(CASE WHEN category=0 THEN length(trim(content)) ELSE 0 END) "
                "FROM human GROUP BY 1,2", window.params,
            ):
                formats[kind] += count
                hours[hour] += count
                characters += chars
            # Integer buckets retain both endpoints even when a group has thousands of rows.
            sample = conn.execute(
                base + ", ordered AS (SELECT sender_id,substr(sender_name,1,48) AS sender_name,"
                "substr(content,1,200) AS content,created_at,category,count(*) OVER () AS n,"
                "row_number() OVER (ORDER BY created_at,current_copy,id) AS pos FROM human WHERE category IN (0,1)) "
                "SELECT sender_id,sender_name,content,created_at,category FROM ordered "
                "WHERE n<=240 OR pos=1 OR (pos-1)*239/(n-1) > (pos-2)*239/(n-1) ORDER BY pos", window.params,
            ).fetchall()
        return ReportData(sum(hours), people, characters, tuple(hours), tuple(formats), tuple(dict(r) for r in sample))

    def ranking(self, since):
        with self.db.read() as conn:
            return self.window(conn, since=since).ranking(conn)
