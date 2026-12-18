"""D7–D9. A lease is never evidence of submission or receipt."""
from __future__ import annotations

from . import devices
from .contracts import Packet, Rejected, identity, identifier
from .storage import trace, valid

LEASE = 60_000
TTL = 900_000
MAX_ATTEMPTS = 3


def enqueue(db, s, run_id, now, text, asset="", part=0, *, deadline=None, kind=None):
    kind = kind or ("image" if asset else "text")
    if kind not in ("text", "image", "voice", "video") or bool(asset) != (kind != "text"):
        raise Rejected("invalid_packet")
    if not text and not asset:
        raise Rejected("empty_reply")
    expires = now + TTL if deadline is None else min(now + TTL, deadline)
    db.execute(
        "INSERT INTO outbox(s,id,run,part,kind,text,asset,state,ready,expires) "
        "VALUES(?,?,?,?,?,?,?,'pending',?,?)",
        (s, identity(), run_id, part, kind, text, asset, now, expires),
    )


def _get(db, s, device, attempt):
    row = db.execute(
        "SELECT o.*,a.device,a.begun,a.result FROM attempts a JOIN outbox o ON o.s=a.s AND o.id=a.item "
        "WHERE a.s=? AND a.id=? AND a.device=?", (s, attempt, device),
    ).fetchone()
    if row is None:
        raise Rejected("attempt_not_found")
    return row


def _can_send(db, item):
    run = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (item["s"], item["run"])).fetchone()
    return run["state"] == "committed" and valid(db, run)


def _transition(db, item, state, now, *, ready=None):
    db.execute("UPDATE outbox SET state=?,ready=coalesce(?,ready) WHERE s=? AND id=?",
               (state, ready, item["s"], item["id"]))
    if state in ("failed", "cancelled", "expired"):
        db.execute("UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND part>? AND state='pending'",
                   (item["s"], item["run"], item["part"]))
    trace(db, item["s"], item["run"], "delivery", state, now)


class Delivery:
    def __init__(self, store, clock):
        self.store, self.clock = store, clock

    def recover(self, db, s, now):
        rows = db.execute(
            "SELECT * FROM outbox WHERE s=? AND ((state IN ('leased','submitting') AND until_ms<=?)"
            " OR (state='pending' AND expires<=?))", (s, now, now),
        ).fetchall()
        for row in rows:
            if row["state"] == "submitting":
                state = "uncertain"
            elif row["expires"] <= now:
                state = "expired"
            elif row["attempts"] >= MAX_ATTEMPTS:
                state = "failed"
            else:
                state = "pending"
            _transition(db, row, state, now)

    def claim(self, scope, device, *, ready=True, lease=None):
        identifier(device)
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            self.recover(db, s, now)
            if lease is not None and not devices.require(db, s, device, lease, now):
                return None
            if not ready:
                return None
            owner = db.execute("SELECT * FROM senders WHERE account=?", (scope.account,)).fetchone()
            if owner and owner["device"] != device and owner["until_ms"] > now:
                return None
            while True:
                row = db.execute(
                    "SELECT * FROM outbox o WHERE s=? AND state='pending' AND ready<=? AND expires>? "
                    "AND attempts<? AND NOT EXISTS (SELECT 1 FROM outbox p WHERE p.s=o.s AND p.run=o.run "
                    "AND p.part<o.part AND p.state!='confirmed') ORDER BY ready,rowid LIMIT 1",
                    (s, now, now, MAX_ATTEMPTS),
                ).fetchone()
                if not row:
                    return None
                if _can_send(db, row):
                    break
                _transition(db, row, "cancelled", now)
            attempt = identity()
            until = min(now + LEASE, row["expires"])
            db.execute("INSERT INTO senders VALUES(?,?,?) ON CONFLICT(account) DO UPDATE SET "
                       "device=excluded.device,until_ms=excluded.until_ms", (scope.account, device, now + LEASE))
            db.execute("UPDATE outbox SET state='leased',attempts=attempts+1,current=?,until_ms=? "
                       "WHERE s=? AND id=?", (attempt, until, s, row["id"]))
            number = row["attempts"] + 1
            db.execute("INSERT INTO attempts(s,id,item,number,device,claimed) VALUES(?,?,?,?,?,?)",
                       (s, attempt, row["id"], number, device, now))
            if lease is not None:
                db.execute("INSERT INTO attempt_leases VALUES(?,?,?)", (s, attempt, lease))
            trace(db, s, row["run"], "delivery", "leased", now)
            return Packet(attempt, row["id"], row["kind"], row["text"], row["asset"], number)

    def downgrade(self, scope, device, attempt, render_text):
        """Replace a missing or unsupported artifact in the same unsubmitted attempt."""
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            row = _get(db, s, device, attempt)
            if (row["state"] != "leased" or row["kind"] not in ("image", "voice", "video") or row["current"] != attempt
                    or row["until_ms"] <= now or not _can_send(db, row)):
                return None
            source = db.execute(
                "SELECT p.data FROM reports p JOIN runs r ON p.s=r.s AND p.id=r.report_id "
                "WHERE r.s=? AND r.id=?", (s, row["run"]),
            ).fetchone()
            if not source and not row["text"]:
                _transition(db, row, "failed", now)
                return None
            text = render_text(source["data"]) if source else row["text"]
            if row["kind"] == "voice":
                text = "语音通道暂不可用，先发文字。\n" + text
            db.execute("UPDATE outbox SET kind='text',asset='',text=? WHERE s=? AND id=?",
                       (text, s, row["id"]))
            trace(db, s, row["run"], "delivery", row["kind"]+"_fallback", now)
            return Packet(attempt, row["id"], "text", text, "", row["attempts"])

    def video_asset(self, scope, device, attempt, lease):
        with self.store.read() as db:
            now, s = self.clock(), scope.key
            row = _get(db, s, device, attempt)
            if (not devices.require(db, s, device, lease, now) or row["state"] != "leased" or
                    row["kind"] != "video" or row["current"] != attempt or row["until_ms"] <= now or
                    not db.execute("SELECT 1 FROM attempt_leases WHERE s=? AND attempt=? AND lease=?",
                                   (s, attempt, lease)).fetchone() or not _can_send(db, row)):
                raise Rejected("invalid_chunk")
            return row["asset"]

    def begin(self, scope, device, attempt, *, lease=None):
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            row = _get(db, s, device, attempt)
            if lease is not None and (
                not devices.require(db, s, device, lease, now)
                or not db.execute("SELECT 1 FROM attempt_leases WHERE s=? AND attempt=? AND lease=?",
                                  (s, attempt, lease)).fetchone()
            ):
                return False
            if row["state"] != "leased" or row["current"] != attempt or row["until_ms"] <= now:
                return False
            owner = db.execute("SELECT 1 FROM senders WHERE account=? AND device=? AND until_ms>?",
                               (scope.account, device, now)).fetchone()
            if not owner or not _can_send(db, row):
                _transition(db, row, "cancelled", now)
                return False
            db.execute("UPDATE attempts SET begun=? WHERE s=? AND id=?", (now, s, attempt))
            _transition(db, row, "submitting", now)
            return True

    def receipt(self, scope, device, attempt, result):
        if result not in ("confirmed", "uncertain", "before_submit", "failed"):
            raise Rejected("invalid_receipt")
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            row = _get(db, s, device, attempt)
            if row["begun"] is None and result in ("confirmed", "uncertain"):
                raise Rejected("missing_begin")
            written = db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?)",
                                 (s, attempt, result, now)).rowcount
            if not written or row["current"] != attempt or row["state"] not in ("leased", "submitting", "uncertain"):
                return row["state"]
            db.execute("UPDATE attempts SET result=? WHERE s=? AND id=?", (result, s, attempt))
            state = result
            if row["begun"] is not None and result != "confirmed":
                # Once the one-shot permit was issued, contradictory reports cannot prove no send.
                state = "uncertain"
            elif result == "before_submit":
                state = "pending" if row["attempts"] < MAX_ATTEMPTS and now < row["expires"] else "failed"
            _transition(db, row, state, now, ready=now + 1000 * row["attempts"] if state == "pending" else None)
            return state
