"""Bind the existing SSH ticket and private mobile login to an auditable device session."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass

from wechat_agent.console.access import IDLE_TTL, Access, _hash

from ..contracts import Rejected, encode, identity
from ..persistence.storage import capabilities

LIMITED = frozenset({"observe", "history", "settings", "voice", "persona", "stickers", "schedule", "simulate"})

_LIVE = (
    " FROM tokens t LEFT JOIN connections c ON c.session=t.digest "
    "JOIN console_devices d ON d.credential=COALESCE(c.ticket,t.digest) AND d.audience=t.audience "
    "LEFT JOIN scopes s ON d.s=s.s LEFT JOIN members m ON m.s=d.s AND m.actor=d.actor "
    "WHERE NOT d.revoked AND t.created<=? AND t.expiry>? AND t.seen>? "
    "AND (d.s='' OR (s.enabled=1 AND m.revision=d.bound)) "
)


@dataclass(frozen=True)
class Operator:
    device: str
    scope: str
    actor: str
    rights: frozenset[str]

    @property
    def owner(self):
        return not self.scope

    def permits(self, scope, right):
        return self.owner or (self.scope == scope and right in self.rights)

    def require(self, scope, right):
        if not self.permits(scope, right):
            raise Rejected("unavailable")


class Sessions(Access):
    """Use the application's single writer, including during session revocation."""

    def __init__(self, store, *, clock=time.time):
        self.store = store
        super().__init__(store.root/".console", clock=clock)
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS console_devices("
                "id TEXT PRIMARY KEY,credential TEXT NOT NULL UNIQUE,audience TEXT NOT NULL,s TEXT NOT NULL,"
                "actor TEXT NOT NULL,bound INTEGER NOT NULL,rights TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0)"
            )

            db.execute(
                "CREATE TRIGGER IF NOT EXISTS revoke_console_bindings AFTER UPDATE OF enabled ON scopes "
                "WHEN NOT NEW.enabled BEGIN UPDATE console_devices SET revoked=1 WHERE s=NEW.s; END"
            )

    def _db(self):
        return self.store.write()

    @staticmethod
    def _bind(db, token, audience, *, scope="", actor="", revision=0, rights=()):
        db.execute("INSERT INTO console_devices VALUES(?,?,?,?,?,?,?,0)",
                   (identity(), _hash(token), audience, scope, actor, revision, encode(sorted(rights))))

    def _issue(self, db, audience):
        token = super()._issue(db, audience)
        if audience in ("ticket", "phone"):
            self._bind(db, token, "mac" if audience == "ticket" else "phone")
        return token

    def group_ticket(self, scope, actor, rights):
        """SSH operator issuance only. Request bodies never supply a role when signing in."""
        if not isinstance(rights, set) or not rights or rights - LIMITED or scope.kind != "group":
            raise Rejected("invalid_binding")
        s = scope.key
        with self._db() as db:
            member = db.execute("SELECT m.revision FROM members m JOIN scopes c ON m.s=c.s "
                                "WHERE c.enabled AND m.s=? AND m.actor=?", (s, actor)).fetchone()
            if not member or ("history" in rights and "history.read" not in capabilities(db, s, actor)):
                raise Rejected("invalid_binding")
            token = super()._issue(db, "ticket")
            self._bind(db, token, "mac", scope=s, actor=actor, revision=member[0], rights=rights)
            return token

    def redeem(self, token, audience):
        session = super().redeem(token, audience)
        if session and not self.valid(session, audience):
            self.detach(token)
            return None
        return session

    def _time(self):
        now = self.clock()
        return now, now, now - IDLE_TTL

    def authority(self, db, token, audience):
        row = db.execute("SELECT d.id,d.s,d.actor,d.rights" + _LIVE + "AND t.digest=? AND t.audience=?",
                         (*self._time(), _hash(token), audience)).fetchone()
        if not row:
            raise Rejected("session_expired")
        return Operator(row["id"], row["s"], row["actor"], frozenset(json.loads(row["rights"])))

    def valid(self, token, audience, *, touch=True):
        if touch and not super().valid(token, audience, touch=True):
            return False
        try:
            with self.store.read() as db:
                self.authority(db, token, audience)
            return True
        except Rejected:
            return False

    def devices(self, db, operator):
        operator.require("", "devices")
        rows = db.execute("SELECT d.id,d.audience,d.s,t.created,t.seen,t.expiry" + _LIVE +
                          "ORDER BY t.created DESC,d.id", self._time())
        return [dict(r, current=r["id"] == operator.device) for r in rows]

    def revoke_device(self, db, operator, device):
        operator.require("", "devices")
        if device == operator.device:
            raise Rejected("use_logout")
        row = db.execute("SELECT t.digest" + _LIVE + "AND d.id=?", (*self._time(), device)).fetchone()
        if not row:
            raise Rejected("unavailable")
        db.execute("UPDATE console_devices SET revoked=1 WHERE id=?", (device,))
        db.execute("DELETE FROM tokens WHERE digest=?", (row[0],))
        db.execute("DELETE FROM connections WHERE session=?", (row[0],))
