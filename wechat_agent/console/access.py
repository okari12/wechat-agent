"""One-time SSH tickets and authenticator sign-in for the private console."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import struct
import time

TICKET_TTL = 90
SESSION_TTL = 8 * 3600
IDLE_TTL = 45 * 60


def mobile_code(seed, now):
    mac = hmac.digest(seed, struct.pack(">Q", int(now // 30)), "sha1")
    offset = mac[-1] & 15
    code = int.from_bytes(mac[offset:offset+4], "big") & 0x7fffffff
    return f"{code % 1000000:06d}"


def _hash(token):
    if isinstance(token, str) and re.fullmatch("[a-zA-Z0-9_-]{43}", token):
        return hashlib.sha256(token.encode()).hexdigest()
    return ""


class Access:
    def __init__(self, home, *, clock=time.time):
        self.home = home
        self.clock = clock
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if home.is_symlink() or (os.name != "nt" and (
                home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077)):
            raise ValueError("Unsafe management directory")
        self.path = home / "access.sqlite3"
        if self.path.is_symlink():
            raise ValueError("Unsafe management file")
        with self._db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS tokens (digest TEXT PRIMARY KEY, audience TEXT,"
                      " created REAL, expiry REAL, seen REAL)")
            c.execute("CREATE TABLE IF NOT EXISTS connections (ticket TEXT PRIMARY KEY, session TEXT UNIQUE)")
            c.execute("CREATE TABLE IF NOT EXISTS mobile (id INTEGER PRIMARY KEY, used INTEGER,"
                      " start REAL, failures INTEGER)")
            c.execute("INSERT OR IGNORE INTO mobile VALUES (1,-1,0,0)")

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=2)) as c, c:
            c.execute("BEGIN IMMEDIATE")
            yield c

    def _issue(self, c, audience):
        token = secrets.token_urlsafe(32)
        now = self.clock()
        c.execute("DELETE FROM tokens WHERE expiry<=? OR seen<=?", (now, now-IDLE_TTL))
        c.execute("DELETE FROM connections WHERE session NOT IN (SELECT digest FROM tokens)")
        ttl = TICKET_TTL if audience == "ticket" else SESSION_TTL
        c.execute("INSERT INTO tokens VALUES(?,?,?,?,?)", (_hash(token), audience, now, now + ttl, now))
        return token

    def ticket(self):
        with self._db() as c:
            return self._issue(c, "ticket")

    def redeem(self, token, audience):
        digest = _hash(token)
        if not digest or audience != "mac":
            return None
        now = self.clock()
        with self._db() as c:
            if c.execute("DELETE FROM tokens WHERE digest=? AND audience='ticket' AND created<=? AND expiry>?",
                         (digest, now, now)).rowcount:
                session = self._issue(c, audience)
                c.execute("INSERT INTO connections VALUES(?,?)", (digest, _hash(session)))
                return session

    def connected(self, ticket):
        """Follow a single SSH session through redemption, without extending its expiry."""
        key = _hash(ticket)
        now = self.clock()
        with self._db() as c:
            return c.execute("SELECT 1 FROM tokens WHERE created<=? AND expiry>? AND seen>? AND "
                             "((digest=? AND audience='ticket') OR (audience='mac' AND digest="
                             "(SELECT session FROM connections WHERE ticket=?)))",
                             (now, now, now-IDLE_TTL, key, key)).fetchone() is not None

    def detach(self, ticket):
        key = _hash(ticket)
        with self._db() as c:
            c.execute("DELETE FROM tokens WHERE (digest=? AND audience='ticket') OR "
                      "(audience='mac' AND digest=(SELECT session FROM connections WHERE ticket=?))", (key, key))
            c.execute("DELETE FROM connections WHERE ticket=?", (key,))

    def valid(self, token, audience, *, touch=True):
        digest = _hash(token)
        if not digest or audience not in ("mac", "phone"):
            return False
        now = self.clock()
        with self._db() as c:
            row = c.execute("SELECT seen FROM tokens WHERE digest=? AND audience=? AND expiry>? AND seen>? "
                            "AND created<=?", (digest, audience, now, now - IDLE_TTL, now)).fetchone()
            if row and touch and now - row[0] >= 15:
                c.execute("UPDATE tokens SET seen=? WHERE digest=?", (now, digest))
            return bool(row)

    def revoke(self, token, audience):
        with self._db() as c:
            c.execute("DELETE FROM tokens WHERE digest=? AND audience=?", (_hash(token), audience))

    def revoke_all(self):
        with self._db() as c:
            c.execute("DELETE FROM tokens")
            c.execute("DELETE FROM connections")

    def mobile(self, code):
        if not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code):
            return None
        path = self.home / "mobile.key"
        if (path.is_symlink() or not path.is_file() or
                (os.name != "nt" and path.stat().st_mode & 0o077)):
            return None
        seed = path.read_bytes()
        if not 20 <= len(seed) <= 64:
            return None
        now = self.clock()
        with self._db() as c:
            used, start, count = c.execute("SELECT used,start,failures FROM mobile WHERE id=1").fetchone()
            if now >= start + 60:
                start, count = now, 0
            if count >= 5:
                return None
            for step in (int(now // 30), int(now // 30)-1, int(now // 30)+1):
                if step > used and hmac.compare_digest(mobile_code(seed, step * 30), code):
                    c.execute("UPDATE mobile SET used=?,start=?,failures=0 WHERE id=1", (step, now))
                    return self._issue(c, "phone")
            c.execute("UPDATE mobile SET start=?,failures=? WHERE id=1", (start, count+1))
