"""D7–D9. A lease is never evidence of submission or receipt."""
from __future__ import annotations

from hashlib import sha256

from .. import contracts
from ..activity import assistant
from ..context import scene
from ..contracts import Packet, Rejected, encode, identifier, identity, parse
from ..documents.formats import MIME
from ..execution.submission import Route
from ..persistence.storage import trace, valid
from ..scheduling import alerts
from . import addressing, bubbles, devices

LEASE = 60_000
TTL = 900_000
MAX_ATTEMPTS = 3
DEFAULT_ROUTE = Route()
AUTO_REPLY_MS = 12_000


def _resolve_route(db, run, now, route):
    """Auto-quote only the trigger, never another participant's interruption."""
    auto = not route.reply_to and (now - run["anchor"] >= AUTO_REPLY_MS or db.execute(
        "SELECT 1 FROM events e JOIN scopes r ON e.s=r.s WHERE e.s=? AND e.seq>? "
        "AND e.origin='live' AND NOT e.excluded AND e.actor NOT IN (?,r.account) LIMIT 1",
        (run["s"], run["through_seq"], run["actor"]),
    ).fetchone())
    if not auto and not route.mentions and route.reply_to in ("", "none"):
        return route
    rows = scene.reply_targets(db, run)
    route.check(rows)
    anchor = next((r["reply_to"] for r in rows if r.get("trigger")), "") if auto else route.reply_to
    return Route(route.layout, anchor, route.mentions)


def _prefix(rows, route):
    """Plain display fallback only. No fabricated native quote or notification."""
    members = list(route.mentions)
    target = next((r for r in rows if r["reply_to"] == route.reply_to), {})
    if target.get("member") and target["member"] not in members and len(members) < 3:
        members.append(target["member"])
    names = {row["member"]: row.get("speaker", "") for row in reversed(rows) if "member" in row}
    return " ".join("@" + names[m] for m in members if names.get(m) and not any(
        r.get("speaker", "").casefold() == names[m].casefold() and r.get("member") != m for r in rows
    ))


def _put(db, s, rid, now, part, kind, text, asset, *, route, handles=(), deadline=None, caption=False):
    """Persist the requested form separately from the device-safe rendering."""
    requested = {**route.declaration(), "asset_ids": list(handles)}
    actual, reasons = addressing.provisional(kind, requested, caption)
    if kind == "text" and ("reply_unsupported" in reasons or route.mentions):
        run = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (s, rid)).fetchone()
        prefix = _prefix(scene.reply_targets(db, run), route)
        if prefix and not text.lstrip().startswith((prefix, prefix.replace("@", "＠"))) and len(text) + len(prefix) < 2000:
            text = prefix + " " + text
            actual.update(text_prefix=True, prefix_size=len(prefix) + 1)
    item = identity()
    expires = now + TTL if deadline is None else min(now + TTL, deadline)
    values = (kind, text, asset, encode(requested), encode(actual), ",".join(reasons))
    if not db.execute(
        "INSERT INTO outbox(s,id,run,part,kind,text,asset,requested,actual,fallback_reason,state,ready,expires) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?) ON CONFLICT(s,run,part) DO NOTHING",
        (s, item, rid, part, *values, now, expires),
    ).rowcount:
        existing = db.execute(
            "SELECT id,kind,text,asset,requested,actual,fallback_reason FROM outbox WHERE s=? AND run=? AND part=?",
            (s, rid, part),
        ).fetchone()
        if tuple(existing)[1:] != values:
            raise Rejected("invalid_packet")
        return existing["id"]
    trace(db, s, rid, "delivery", "layout_unsupported" if "layout_unsupported" in reasons else "layout", now,
          detail={"part": part, "requested_layout": route.layout, "actual_layout": actual["layout"],
                  "fallback_reason": ",".join(reasons)})
    return item


def enqueue(db, s, run_id, now, text, asset="", part=0, *, deadline=None, kind=None, route=DEFAULT_ROUTE):
    kind = kind or ("image" if asset else "text")
    if kind not in ("text", "image", "voice", "video") or bool(asset) != (kind != "text"):
        raise Rejected("invalid_packet")
    if not text and not asset:
        raise Rejected("empty_reply")
    return _put(db, s, run_id, now, part, kind, text, asset, route=route, deadline=deadline)


def _get(db, s, device, attempt):
    row = db.execute(
        "SELECT o.*,a.device,a.begun,a.result FROM attempts a JOIN outbox o ON o.s=a.s AND o.id=a.item "
        "WHERE a.s=? AND a.id=? AND a.device=?", (s, attempt, device),
    ).fetchone()
    if row is None:
        raise Rejected("attempt_not_found")
    return row


def _enqueue_reply(db, run, now, text, reply, header, *, split):
    deadline = run["deadline"] if run["job"] else None
    parts = (
        bubbles.split_conversational_bubbles(text)
        if split and not reply.asset and reply.kind in (None, "text")
        and not run["job"] and run["request_key"].startswith(("event:", "follow:", "voice:"))
        else [text]
    ) or [text]
    for index, chunk in enumerate(parts):
        enqueue(db, run["s"], run["id"], now, chunk, "" if index else reply.asset, part=index,
                kind=None if index else reply.kind, route=header if index == 0 else Route("direct"),
                deadline=deadline)
    return len(parts)


def submit(db, run, now, plan, reply, rows, *, bundle=False):
    """Only the first packet may address anyone. The transaction covers all parts."""
    route = _resolve_route(db, run, now, plan.selection.route if plan and plan.selection else DEFAULT_ROUTE)
    eligible = bool(rows) and not plan.change
    media_only = eligible and plan.selection.only
    text = plan.with_receipt(reply) if plan else reply.text
    files = any(row["mime"] in MIME.values() for row in rows)
    caption = "" if media_only else text
    share = eligible and bundle and run["request_key"].startswith("auto-share:")
    crowded = len(rows) >= 5
    combine = not files and (route.layout == "bundle" or route.layout == "auto" and (share or crowded))
    if combine and eligible and bundle:
        return present(db, run, rows, now, part=0, route=route, caption=caption)
    part = 0
    if not media_only and not reply.shared:
        # A separate caption/transaction receipt is not a failed attempt at bundling the originals.
        header = Route("direct", route.reply_to, route.mentions) if combine and len(rows) >= 2 else route
        part = _enqueue_reply(db, run, now, text, reply, header, split=not rows and not (plan and plan.change))
    if files and len(rows) > 3:
        raise Rejected("invalid_asset")
    groups = [rows] if rows and combine else [(row,) for row in rows]
    for index, group in enumerate(groups, start=part):
        present(db, run, group, now, part=index, route=Route(route.layout) if index else route)


def present(db, run, rows, now, *, part, route=DEFAULT_ROUTE, caption=""):
    """Only verified, selected originals form the packet. Never import a history item."""
    generated = [row for row in rows if row["source"] == "derived"]
    if generated:
        from ..workspace import derived

        derived.submitted(db, run, generated)
    kind = "image" if len(rows) == 1 and not caption else "forward_bundle"
    fallback = "当前微信设备还不能核验原图发送。" if kind == "image" else "当前微信设备未支持原图合并转发，这次没有拆开发。"
    if generated and len(rows) == 1:
        fallback = "生成的图片未能发送。"
    if kind == "image" and rows[0]["mime"] in MIME.values():
        kind, fallback = "file", "文件未能发送，设备不支持或文件校验失败。"
    video = next((row["original"] for row in rows if row["mime"] == "video/mp4"), "")
    if kind == "forward_bundle":
        contracts.native_media((["text"] if caption else []) +
                     ["video" if r["mime"] == "video/mp4" else "image" for r in rows])
    elif video:
        kind, fallback = "video", "设备暂时无法发送这段视频。"
    item = _put(db, run["s"], run["id"], now, part, kind, caption or fallback,
                video if kind == "forward_bundle" else rows[0]["original"], route=route,
                handles=[row["handle"] for row in rows if row["handle"]], caption=bool(caption),
                deadline=run["deadline"] if run["job"] else None)
    if kind != "video" and not (generated and kind == "image"):
        db.executemany("INSERT OR IGNORE INTO presentations VALUES(?,?,?,?,?)",
                       ((run["s"],item,i,row["id"],row["sha"]) for i,row in enumerate(rows,1)))


def _split_bundle(db, row, now):
    """Degrade a pre-send failed forward_bundle into direct text + media parts."""
    s, rid = row["s"], row["run"]
    run = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (s, rid)).fetchone()
    if not run or not _can_send(db, row, now):
        return False
    actual = parse(row["actual"]) if row["actual"] else {}
    requested = parse(row["requested"]) if row["requested"] else {}
    items = db.execute(
        "SELECT a.id,a.original,a.mime,a.source,p.sha FROM presentations p JOIN artifacts a "
        "ON a.s=p.s AND a.id=p.asset WHERE p.s=? AND p.item=? ORDER BY p.position",
        (s, row["id"]),
    ).fetchall()
    if not items:
        return False
    handles = requested.get("asset_ids") or []
    rows = [dict(item, handle=handles[i] if i < len(handles) else "") for i, item in enumerate(items)]
    next_part = db.execute("SELECT coalesce(max(part),0)+1 FROM outbox WHERE s=? AND run=?", (s, rid)).fetchone()[0]
    direct = Route("direct")
    if actual.get("caption") and row["text"]:
        enqueue(db, s, rid, now, row["text"], part=next_part, route=direct,
                deadline=run["deadline"] if run["job"] else None)
        next_part += 1
    for offset, media in enumerate(rows):
        present(db, run, [media], now, part=next_part + offset, route=direct)
    trace(db, s, rid, "delivery", "forward_bundle_fallback", now, detail={"part": row["part"]})
    return True
def _parts(db, row):
    if row["kind"] not in ("image","forward_bundle"):
        return ()
    caption = row["actual"] and parse(row["actual"]).get("caption")
    prefix = (("", sha256(row["text"].encode()).hexdigest()),) if caption else ()
    return prefix + tuple((item["original"],item["sha"]) for item in db.execute(
        "SELECT a.original,p.sha FROM presentations p JOIN artifacts a ON a.s=p.s AND a.id=p.asset "
        "WHERE p.s=? AND p.item=? ORDER BY p.position",(row["s"],row["id"])))


def _proof(parts):
    return contracts.native_media("text" if not path else "video" if path.endswith(".mp4") else "image"
                        for path, _ in parts)


def _can_send(db, item, now):
    run = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (item["s"], item["run"])).fetchone()
    if item["part"] == alerts.NOTICE:
        return item["kind"] == "text" and not item["asset"] and alerts.authorized(db, run)
    if (run["state"] != "committed" or not valid(db, run, now=now)
            or scene.candidate(run) and scene.overtaken(db, run)
            or run["reason"] == "progress"):
        return False
    try:
        request = parse(item["requested"]) if item["requested"] else {}
        if request.get("reply_to") not in (None, "none") or request.get("mention_user_ids"):
            Route.parse(request, scene.reply_targets(db, run))
    except Rejected:
        return False
    return True


def _is_image_notice(row, reason):
    # Ordinary image replies can contain private body text, unlike a presentation fallback.
    return reason == "proof_unsupported" or bool(parse(row["requested"]).get("asset_ids"))


def _transition(db, item, state, now, *, ready=None):
    db.execute("UPDATE outbox SET state=?,ready=coalesce(?,ready) WHERE s=? AND id=?",
               (state, ready, item["s"], item["id"]))
    if state in ("failed", "cancelled", "expired", "pending") and item["current"]:
        db.execute("DELETE FROM address_attempts WHERE s=? AND attempt=?", (item["s"], item["current"]))
    if item["part"] >= 0 and state in ("failed", "cancelled", "expired"):
        db.execute("UPDATE outbox SET state='cancelled' WHERE s=? AND run=? AND part>? AND state='pending'",
                   (item["s"], item["run"], item["part"]))
        if state != "cancelled":
            alerts.notify(db, item["s"], item["run"], "delivery_" + state, now)
    detail = addressing.layout(item) if state == "confirmed" else {"part": item["part"]}
    trace(db, item["s"], item["run"], "delivery", state, now, detail=detail)


class Delivery:
    def __init__(self, store, clock, *, notice=None):
        self.store, self.clock, self.notice = store, clock, notice

    @staticmethod
    def recover(db, s, now):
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

    @staticmethod
    def _candidates(db, s, now):
        # Preserve order until submission resolves. An unknown receipt is never a retry permit
        # and must not strand the other independently validated packets in this submission.
        return db.execute(
            "SELECT * FROM outbox o WHERE s=? AND state='pending' AND ready<=? AND expires>? "
            "AND attempts<? AND NOT EXISTS (SELECT 1 FROM outbox p WHERE p.s=o.s AND p.run=o.run "
            "AND p.part<o.part AND p.state NOT IN ('confirmed','uncertain') "
            "AND NOT (p.kind='forward_bundle' AND p.state='cancelled')) ORDER BY ready,rowid",
            (s, now, now, MAX_ATTEMPTS),
        )

    def pending(self, db, s, now):
        """Directory hint only. Never lease a part or return its contents to pick a window."""
        return any(_can_send(db, item, now) for item in self._candidates(db, s, now))

    def claim(self, scope, device, *, ready=True, lease=None, native_address=False):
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
                row = self._candidates(db, s, now).fetchone()
                if not row:
                    return None
                if _can_send(db, row, now):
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
            trace(db, s, row["run"], "delivery", "leased", now, detail={"part": row["part"], "attempt": number})
            text, plan = addressing.issue(db, row, attempt) if native_address else (row["text"], None)
            packet = Packet(attempt, row["id"], row["kind"], text, row["asset"], number, _parts(db,row), plan)
        if self.notice and row["part"] == 0 and number == 1 and packet.kind == "text":
            return self.notice(s, device, packet)
        return packet

    def downgrade(self, scope, device, attempt, render_text, *, reason=""):
        """Replace a missing or unsupported artifact in the same unsubmitted attempt."""
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            row = _get(db, s, device, attempt)
            if (row["state"] != "leased" or row["kind"] not in ("image", "voice", "video", "file", "forward_bundle") or row["current"] != attempt
                    or row["until_ms"] <= now or not _can_send(db, row, now)):
                return None
            source = db.execute(
                "SELECT p.data FROM reports p JOIN runs r ON p.s=r.s AND p.id=r.report_id "
                "WHERE r.s=? AND r.id=?", (s, row["run"]),
            ).fetchone()
            if not source and not row["text"]:
                _transition(db, row, "failed", now)
                return None
            text = render_text(source["data"]) if source else row["text"]
            if reason == "proof_unsupported":
                text = "当前设备无法核验原图内容和顺序，本次未发送原图。"
            elif reason == "asset_unavailable" and _parts(db, row):
                text = "原图文件缺失或校验失败，本次未发送原图。"
            caption = row["kind"] == "forward_bundle" and parse(row["actual"]).get("caption")
            if caption:
                text = row["text"][:1980] + "\n附件未能合并转发。"
            if row["kind"] == "voice":
                text = "语音通道暂不可用，先发文字。\n" + text
            reason = reason if reason in ("proof_unsupported", "format_unsupported", "device_unverified",
                                         "asset_unavailable") else "device_fallback"
            actual = encode({"kind": "text", "layout": "direct", "asset_ids": [],
                             "reply_to": "none", "mention_user_ids": []})
            db.execute("UPDATE outbox SET kind='text',asset='',text=?,actual=?,fallback_reason=? WHERE s=? AND id=?",
                       (text, actual, ",".join(filter(None, [row["fallback_reason"], reason])), s, row["id"]))
            if reason in ("proof_unsupported", "format_unsupported", "device_unverified", "asset_unavailable"):
                trace(db, s, row["run"], "delivery", reason, now)
            trace(db, s, row["run"], "delivery", row["kind"]+"_fallback", now,
                  detail=addressing.layout(dict(row, actual=actual, fallback_reason=reason)))
            packet = Packet(attempt, row["id"], "text", text, "", row["attempts"])
        if not self.notice or packet.number != 1 or source or row["kind"] == "image" and not _is_image_notice(row, reason):
            return packet
        return self.notice(s, device, packet, (row["kind"], reason, caption))

    def video_asset(self, scope, device, attempt, lease, *, checksum=""):
        with self.store.read() as db:
            now, s = self.clock(), scope.key
            row = _get(db, s, device, attempt)
            if (not devices.require(db, s, device, lease, now) or row["state"] != "leased" or
                    row["kind"] not in ("video", "forward_bundle") or
                    row["current"] != attempt or row["until_ms"] <= now or
                    not db.execute("SELECT 1 FROM attempt_leases WHERE s=? AND attempt=? AND lease=?",
                                   (s, attempt, lease)).fetchone() or not _can_send(db, row, now)):
                raise Rejected("invalid_chunk")
            if checksum and row["kind"] == "forward_bundle":
                match = next((p for p, sha in _parts(db, row) if p.endswith(".mp4") and sha == checksum), "")
                if not match:
                    raise Rejected("invalid_chunk")
                return match
            if not row["asset"].endswith(".mp4"):
                raise Rejected("invalid_chunk")
            return row["asset"]

    def begin(self, scope, device, attempt, *, lease=None, originals=None, verified=()):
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
            if not owner or not _can_send(db, row, now):
                _transition(db, row, "cancelled", now)
                return False
            if lease is not None:
                parts = _parts(db, row)
                if parts or originals is not None or row["kind"] == "forward_bundle":
                    fmt = "original_image" if row["kind"] == "image" else "forward_bundle"
                    expected = {"item": row["id"], "kind": row["kind"], "digests": [sha for _, sha in parts]}
                    if parts and isinstance(originals, dict) and "native" in originals:
                        expected["native"] = _proof(parts)
                    if not parts or originals != expected or (s, device, fmt) not in verified:
                        trace(db, s, row["run"], "delivery", "original_proof_mismatch", now)
                        _transition(db, row, "failed", now)
                        return False
                    if "native" in expected:
                        actual = dict(parse(row["actual"]), proof=expected["native"]["method"])
                        db.execute("UPDATE outbox SET actual=? WHERE s=? AND id=?", (encode(actual), s, row["id"]))
            db.execute("UPDATE attempts SET begun=? WHERE s=? AND id=?", (now, s, attempt))
            _transition(db, row, "submitting", now)
            return True

    def staging(self, scope, device, attempt, lease, verified):
        """Fence a live transfer without issuing another submission permit."""
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            row = _get(db, s, device, attempt)
            if (row["kind"] != "forward_bundle" or row["state"] != "submitting"
                    or row["current"] != attempt or row["until_ms"] <= now or row["begun"] is None
                    or parse(row["actual"]).get("proof") != "native_card"
                    or (s, device, "forward_bundle") not in verified or not _can_send(db, row, now)
                    or not devices.require(db, s, device, lease, now)
                    or not db.execute("SELECT 1 FROM attempt_leases WHERE s=? AND attempt=? AND lease=?",
                                      (s, attempt, lease)).fetchone()):
                return False
            until = min(row["expires"], row["begun"] + 180_000, now + LEASE)
            return devices.keep_sender(db, scope, device, lease, row["id"], now, until)

    def withdraw(self, scope, device, item, *, lease=None):
        """Hide this part without rewriting the original delivery receipt."""
        with self.store.write() as db:
            s = scope.key
            if lease is not None:
                devices.require(db, s, device, lease, self.clock())
            return bool(db.execute(
                "UPDATE assistant_parts SET withdrawn=1 WHERE s=? AND item=? AND linked=1 AND EXISTS "
                "(SELECT 1 FROM outbox o JOIN attempts a ON a.s=o.s AND a.id=o.current AND a.item=o.id "
                "WHERE o.s=assistant_parts.s AND o.id=assistant_parts.item AND a.device=? AND o.state='confirmed')",
                (s, item, device),
            ).rowcount)

    def receipt(self, scope, device, attempt, result, *, digests=(), reply_item=None, address=None,
                native=None, verified=()):
        if result not in ("confirmed", "uncertain", "before_submit", "failed"):
            raise Rejected("invalid_receipt")
        s = scope.key
        with self.store.write() as db:
            now = self.clock()
            row = _get(db, s, device, attempt)
            if (address is not None and reply_item is None
                    or reply_item is not None and (reply_item != row["id"] or result != "confirmed")):
                raise Rejected("invalid_receipt")
            if row["begun"] is None and result in ("confirmed", "uncertain"):
                raise Rejected("missing_begin")
            expected = _parts(db,row)
            if native is not None and result != "confirmed":
                raise Rejected("invalid_receipt")
            if expected and result == "confirmed" and parse(row["actual"]).get("proof"):
                fmt = "original_image" if row["kind"] == "image" else "forward_bundle"
                if (digests or reply_item != row["id"]
                        or (s, device, fmt) not in verified or native != _proof(expected)
                        or native["method"] != parse(row["actual"])["proof"]):
                    result, native = "uncertain", None
            elif native is not None:
                raise Rejected("invalid_receipt")
            elif expected and result == "confirmed" and (
                not isinstance(digests, (list, tuple)) or tuple(digests) != tuple(sha for _, sha in expected)
                or any(kind != "image" for kind in _proof(expected)["parts"])
            ):
                result = "uncertain"
            written = db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?)",
                                 (s, attempt, result, now)).rowcount
            if not written or row["current"] != attempt or row["state"] not in ("leased", "submitting", "uncertain"):
                return row["state"]
            if result == "confirmed":
                # The legacy rendering is provisional until the device confirms the actual route.
                fallback = addressing.record(db, row, attempt, address)
                row = dict(row, fallback_reason=fallback)
                for reason in fallback.split(","):
                    if reason.startswith(("reply_", "mention_")):
                        trace(db, s, row["run"], "delivery", reason, now)
            elif address is not None:
                raise Rejected("invalid_receipt")
            db.execute("DELETE FROM address_attempts WHERE s=? AND attempt=?", (s, attempt))
            db.execute("UPDATE attempts SET result=? WHERE s=? AND id=?", (result, s, attempt))
            state = result
            degrade = (row["kind"] == "forward_bundle" and result == "before_submit"
                       and _can_send(db, row, now) and bool(_parts(db, row)))
            if degrade:
                state = "cancelled"
            elif row["begun"] is not None and result != "confirmed":
                # Once the one-shot permit was issued, contradictory reports cannot prove no send.
                state = "uncertain"
            elif result == "before_submit":
                state = "pending" if row["attempts"] < MAX_ATTEMPTS and now < row["expires"] else "failed"
            receipt = {"attempt": attempt, "result": result, "state": state, "at": now}
            if native is not None:
                receipt["native"] = native
            if address is not None:
                receipt["address"] = address
            db.execute("UPDATE outbox SET receipt=? WHERE s=? AND id=?", (encode(receipt), s, row["id"]))
            _transition(db, row, state, now, ready=now + 1000 * row["attempts"] if state == "pending" else None)
            if degrade:
                _split_bundle(db, row, now)
            if state == "confirmed":
                assistant.confirmed(db, row, now, reply_item is not None)
            return state
