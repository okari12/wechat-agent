"""Durable, conversation-scoped desktop intake. No window or clipboard dependency."""
from __future__ import annotations

import time
from dataclasses import replace

from wechat_agent.v3.contracts import Rejected, digest

from .messages import Directory, decode, numeric, source_key
from .records import expand


def check_account(chat, scope):
    info = chat.get_self_info()
    expected = scope if isinstance(scope, str) else scope.account
    if not info or info.get("username") != expected:
        raise Rejected("wrong_account")
    return info


def directory(chat, scope, info, *, picker=False):
    if scope.kind == "dm":
        return Directory({scope.peer: (str(chat.get_nickname(scope.peer) or "")[:256],)})
    groups = [g for g in chat.get_groups() if g.get("username") == scope.peer]
    if len(groups) != 1:
        raise Rejected("group_unavailable")
    names,public = {},{}
    for m in groups[0].get("members") or ():
        user = m.get("username")
        if not user:
            continue
        # Remarks and ambiguous display names may be private to the logged-in account.
        pair = tuple(" ".join(str(m.get(k) or "").replace("\x00","").split())[:256]
                     for k in ("room_nick","nick_name"))
        card,nick=(v if v!=user else "" for v in pair)
        names[user] = tuple(dict.fromkeys(v for v in (card,nick) if v))
        public[user] = card,nick
        if picker:
            # Local veto only. Never offer a private remark as a target or send it upstream.
            remarks = (" ".join(str(m.get(k) or "").split()) for k in ("remark", "remark_name"))
            names[user] += tuple(name for name in remarks if name)
    if info.get("nick_name"):
        names[scope.account] = names.get(scope.account, ()) + (info["nick_name"],)
    return Directory(names,public)


def sequence(row):
    raw = numeric(row.get("sort_seq"))
    if not raw or int(raw) > 2**63 - 1:
        raise Rejected("invalid_sequence")
    return int(raw)


def _aliases(row):
    # The native server ID may arrive after local insertion or change the ordering field.
    local = numeric(row.get("local_id"))
    server = numeric(row.get("server_id"))
    if local:
        yield digest("slot", str(row.get("shard") or ""), local, str(row.get("create_time")))
    if server:
        yield source_key(server)


def origin(device, source, row, *, register=False):
    """A slot may gain its first server id. It must never change owners or replace an id."""
    sid = numeric(row.get("server_id"))
    strong = source_key(sid) if sid else ""
    if strong and source.startswith("wx:") and strong != source:
        return False
    slot = next(_aliases(row), "")
    sender = digest(str(row.get("sender_username") or ""), str(row.get("type") or ""))
    args = device.binding, source
    old = device.db.execute("SELECT slot,sender,server FROM wx_origins WHERE b=? AND source=?", args).fetchone()
    if old:
        if old[0] != slot or old[1] != sender or old[2] and strong and old[2] != strong:
            return False
        if strong and not old[2]:
            return bool(device.db.execute(
                "UPDATE wx_origins SET server=? WHERE b=? AND source=? AND server IN ('',?)",
                (strong, *args, strong)).rowcount)
        return True
    if not register:
        return False
    device.db.execute("INSERT INTO wx_origins VALUES(?,?,?,?,?)", (*args, slot, sender, strong))
    return True


class Inbox:
    def __init__(self, device, chat, *, page=32, ceiling=2048):
        if not 1 <= page <= ceiling <= 8192:
            raise ValueError("invalid_page")
        self.device, self.chat = device, chat
        self.page, self.ceiling = page, ceiling
        self.db, self.scope, self.binding = device.db, device.scope, device.binding
        self.rejected = 0
        self._refresh_at = 0
        self._directory = None
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS wx_generation(b TEXT PRIMARY KEY, owner TEXT NOT NULL, generation TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS wx_cursor(b TEXT PRIMARY KEY, seq INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS wx_seen(
                b TEXT, alias TEXT, source TEXT NOT NULL, PRIMARY KEY(b,alias)
            );
            CREATE TABLE IF NOT EXISTS wx_origins(
                b TEXT, source TEXT, slot TEXT, sender TEXT, server TEXT, PRIMARY KEY(b,source)
            );
        """)

    def _generation(self):
        value = self.db.execute("SELECT generation FROM wx_generation WHERE b=?", (self.binding,)).fetchone()
        return value[0] if value else ""

    def _read(self, mark):
        limit = self.page
        while True:
            rows = self.chat.get_messages(self.scope.peer, limit=limit)
            if rows is None:
                raise Rejected("history_unavailable")
            batch = []
            for row in rows:
                try:
                    sequence(row)
                except (Rejected, AttributeError):
                    continue
                batch.append(row)
            batch.sort(key=lambda row: (sequence(row), int(numeric(row.get("local_id")) or 0)))
            high = sequence(batch[-1]) if batch else 0
            if mark and high < mark:
                raise Rejected("history_regressed")
            # On first connection read the entire top sequence, even if it spans several pages.
            floor = high if mark is None else mark
            if len(rows) < limit or batch and sequence(batch[0]) < floor:
                self.rejected += len(rows) - len(batch)
                return batch
            if limit == self.ceiling:
                raise Rejected("history_gap")
            limit = min(self.ceiling, limit * 2)

    def _stage(self, row, initial):
        aliases = list(_aliases(row))
        if not aliases:
            self.rejected += 1
            return False
        keys = {match[0] for alias in aliases if (match := self.db.execute(
            "SELECT source FROM wx_seen WHERE b=? AND alias=?", (self.binding, alias)
        ).fetchone())}
        if len(keys) > 1:
            self.rejected += 1
            return False
        source = next(iter(keys), aliases[0])
        if keys and not origin(self.device, source, row, register=True):
            self.rejected += 1
            return False
        message = None
        if not keys and (not initial or self.device.generation):
            try:
                message = decode(self.scope, row, self._directory, resolve=self.device.resolve)
            except Rejected:
                self.rejected += 1
            if message is not None:
                source = message.key
                if message.reply_to.startswith("wx:"):
                    mapping = self.db.execute("SELECT source FROM wx_seen WHERE b=? AND alias=?",
                                              (self.binding, message.reply_to)).fetchone()
                    # A bootstrap slot is only a dedupe alias. It never identified an uploaded event.
                    if mapping and mapping[0].startswith(("local:", "wx:")):
                        message = replace(message, reply_to=mapping[0])
                self.device.stage(message, history=initial)
        if not keys and not origin(self.device, source, row, register=True):
            raise Rejected("source_conflict")
        self.db.executemany("INSERT OR IGNORE INTO wx_seen VALUES(?,?,?)",
                            ((self.binding, alias, source) for alias in aliases))
        return message is not None

    def scan(self):
        """Bootstrap without replay. Subsequent scans include ties at the high-water mark."""
        info = check_account(self.chat, self.scope)
        current = self.db.execute("SELECT seq FROM wx_cursor WHERE b=?", (self.binding,)).fetchone()
        generation = self._generation()
        restart = generation != self.device.generation
        mark = current[0] if current and not restart else None
        batch = self._read(mark)
        if self._directory is None or time.monotonic() >= self._refresh_at:
            self._directory = directory(self.chat, self.scope, info)
            self._refresh_at = time.monotonic() + 60
        if mark is not None:
            batch = [expand(self.chat, self.scope, row) if sequence(row) >= mark else row for row in batch]
        check_account(self.chat, self.scope)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # A second reader might have advanced while the native call was in flight.
            if (self.db.execute("SELECT seq FROM wx_cursor WHERE b=?", (self.binding,)).fetchone() != current
                    or generation != self._generation()):
                raise Rejected("cursor_changed")
            if restart:
                # A previous enrollment may have lost the final upload response before disable.
                self.db.execute("UPDATE uploads SET history=1 WHERE b=?", (self.binding,))
                self.db.execute("DELETE FROM media_uploads WHERE b=?", (self.binding,))
                self.db.execute("DELETE FROM file_uploads WHERE b=?", (self.binding,))
                self.db.execute("INSERT OR REPLACE INTO wx_generation VALUES(?,?,?)",
                                (self.binding, digest("directory", self.scope.account, self.device.device),
                                 self.device.generation))
            count = 0
            high = mark or 0
            for row in batch:
                seq = sequence(row)
                if mark is None or seq >= mark:
                    count += self._stage(row, mark is None)
                high = max(high, seq)
            self.db.execute("INSERT OR REPLACE INTO wx_cursor VALUES(?,?)", (self.binding, high))
            self.db.commit()
            return count
        except BaseException:
            self.db.rollback()
            raise
