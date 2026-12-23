"""Text routing is a device capability. Issue only scope-bound selectors, never a quoted body."""

from __future__ import annotations

from ..context import scene
from ..contracts import Rejected, digest, encode, parse

QUOTE_FAILURES = {"offscreen", "ambiguous", "unavailable", "unsupported"}
PLAIN = {"plain_ambiguous", "plain_picker", "plain_unavailable", "plain_unverified"}
OMITTED = {"missing", "limit"}


def provisional(kind, requested, caption):
    """Record the packet's physical layout before the device reports native addressing."""
    actual = {"kind": kind, "layout": "bundle" if kind == "forward_bundle" else "direct",
              "asset_ids": requested["asset_ids"], "mention_user_ids": [], "reply_to": "none"}
    if caption:
        actual["caption"] = True
    reasons = []
    if requested.get("layout", "auto") not in ("auto", actual["layout"]):
        reasons.append("layout_unsupported")
    if requested.get("reply_to") not in (None, "", "none"):
        reasons.append("reply_unsupported")
    if requested.get("mention_user_ids"):
        reasons.append("mention_unsupported")
    return actual, reasons


def layout(row):
    """Only the shape and closed reason codes leave the address record."""
    return {"part": row["part"], "requested_layout": parse(row["requested"] or "{}").get("layout", "auto"),
            "actual_layout": parse(row["actual"] or "{}").get("layout"), "fallback_reason": row["fallback_reason"]}


def member_id(s, actor):
    return digest("wx-member", s, actor)


def source_id(s, source):
    return digest("wx-source", s, source)


def checked(scope, plan):
    """Validate the wire schema before touching the editor. No free-form locators."""
    def token(v, n=64):
        return isinstance(v, str) and len(v) == n and all(c in "0123456789abcdef" for c in v)

    if (scope.kind != "group" or not isinstance(plan, dict) or plan.get("scope") != scope.key
            or plan.keys() - {"scope", "mentions", "reply", "fallback"}
            or not isinstance(plan.get("mentions"), list) or len(plan["mentions"]) > 3):
        raise Rejected("invalid_packet")
    if "reply" in plan:
        q = plan["reply"]
        if (not isinstance(q, dict) or set(q) != {"handle", "source", "sender"} or not token(q["handle"], 20)
                or not token(q["source"]) or not token(q["sender"])):
            raise Rejected("invalid_packet")
    elif "fallback" in plan or not plan["mentions"]:
        raise Rejected("invalid_packet")
    handles, people = set(), set()
    for m in [*plan["mentions"], *([plan["fallback"]] if "fallback" in plan else [])]:
        if (not isinstance(m, dict) or set(m) != {"handle", "identity", "name"}
                or not token(m["handle"], 20) or not token(m["identity"])
                or m["handle"] in handles or m["identity"] in people
                or not isinstance(m["name"], str) or len(m["name"]) > 80
                or m["name"].casefold().strip() in scene.RESERVED_NAMES
                or not m["name"].isprintable() or any(c in m["name"] for c in "@＠")):
            raise Rejected("invalid_packet")
        handles.add(m["handle"])
        people.add(m["identity"])
    if len(people) > 3 or ("fallback" in plan and plan["fallback"]["identity"] != plan["reply"]["sender"]):
        raise Rejected("invalid_packet")
    return plan


def recipients(plan, quote):
    members = list(plan["mentions"])
    extra = plan.get("fallback")
    if quote not in ("none", "quoted") and extra and len(members) < 3 and extra not in members:
        members.append(extra)
    return members


def issue(db, row, attempt):
    """Called in the claim transaction, following the live 30-message authorization check."""
    request = parse(row["requested"]) if row["requested"] else {}
    ref = request.get("reply_to") or "none"
    ids = request.get("mention_user_ids", [])
    if row["kind"] != "text" or (ref == "none" and not ids):
        return row["text"], None
    s = row["s"]
    run = db.execute("SELECT * FROM runs WHERE s=? AND id=?", (s, row["run"])).fetchone()
    targets = scene.reply_targets(db, run, device=True)
    members = {e["member"]: {"handle": e["member"], "identity": member_id(s, e["actor"]),
                              "name": e.get("speaker", "")} for e in reversed(targets) if e.get("member")}
    plan = {"scope": s, "mentions": [members[h] for h in ids]}
    if ref != "none":
        target = next(t for t in targets if t["reply_to"] == ref)
        plan["reply"] = {"handle": ref, "source": source_id(s, target["source"]),
                         "sender": member_id(s, target["actor"])}
        if target.get("member") and target["member"] not in ids and len(ids) < 3:
            plan["fallback"] = members[target["member"]]
    # The prefix is for older devices only. Never strip a user-supplied @ from the body.
    actual = parse(row["actual"])
    if actual.get("text_prefix") and "prefix_size" not in actual:
        return row["text"], None
    db.execute("INSERT INTO address_attempts VALUES(?,?,?)", (s, attempt, encode(plan)))
    return row["text"][actual.get("prefix_size", 0):], plan


def validate(plan, proof):
    if not isinstance(proof, dict) or set(proof) != {"quote", "members"}:
        raise Rejected("invalid_receipt")
    quote, states = proof["quote"], proof["members"]
    valid = QUOTE_FAILURES | {"quoted"} if "reply" in plan else {"none"}
    if not isinstance(quote, str) or quote not in valid or not isinstance(states, dict):
        raise Rejected("invalid_receipt")
    targets = recipients(plan, quote)
    if set(states) != {p["handle"] for p in targets} or len(targets) > 3:
        raise Rejected("invalid_receipt")
    for target in targets:
        mode = states[target["handle"]]
        if not isinstance(mode, str) or mode not in PLAIN | OMITTED | {"entity"}:
            raise Rejected("invalid_receipt")
        if mode not in OMITTED and not target["name"]:
            raise Rejected("invalid_receipt")
    return targets


def record(db, row, attempt, proof):
    """Receipt flags are bounded. Construct actual text only from the original host data."""
    s = row["s"]
    saved = db.execute("SELECT plan FROM address_attempts WHERE s=? AND attempt=?", (s, attempt)).fetchone()
    if not saved:
        if proof is not None:
            raise Rejected("invalid_receipt")
        return row["fallback_reason"]
    plan = parse(saved[0])
    targets = validate(plan, proof)
    actual = parse(row["actual"])
    body = row["text"][actual.pop("prefix_size", 0):]
    actual.pop("text_prefix", None)
    reasons = [c for c in row["fallback_reason"].split(",") if c and c not in ("reply_unsupported", "mention_unsupported")]
    if proof["quote"] == "quoted":
        actual["reply_to"] = plan["reply"]["handle"]
    elif proof["quote"] != "none":
        reasons.append("reply_" + proof["quote"])
    prefix = []
    for target in targets:
        handle = target["handle"]
        mode = proof["members"][handle]
        if mode == "entity":
            actual["mention_user_ids"].append(handle)
        else:
            reasons.append("mention_" + mode.removeprefix("plain_"))
        if mode in PLAIN:
            actual.setdefault("plain_mentions", []).append(handle)
            actual["text_prefix"] = True
        if mode not in OMITTED:
            prefix.append("@" + target["name"] + ("\u2005" if mode == "entity" else " "))
    rendered = "".join(prefix) + body
    if len(rendered) > 2000:
        raise Rejected("invalid_receipt")
    fallback = ",".join(dict.fromkeys(reasons))
    db.execute("UPDATE outbox SET text=?,actual=?,fallback_reason=? WHERE s=? AND id=?",
               (rendered, encode(actual), fallback, s, row["id"]))
    return fallback
