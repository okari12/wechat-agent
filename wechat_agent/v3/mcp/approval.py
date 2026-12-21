"""A confirmed group receipt and a new, direct instruction are both needed for an external mutation."""

from __future__ import annotations

from secrets import token_hex

from ..contracts import Rejected, encode, parse
from ..execution.submission import Reply
from ..host.skills import Handler, Skill
from .client import outgoing

SCHEMA = """CREATE TABLE IF NOT EXISTS mcp_pending(
 s TEXT NOT NULL, actor TEXT NOT NULL, run TEXT NOT NULL, binding TEXT NOT NULL, args TEXT NOT NULL,
 challenge TEXT NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY(s,actor),
 FOREIGN KEY(s,run) REFERENCES runs(s,id) ON DELETE CASCADE
)"""


def plan(route, boundary, run, db, now, args, prior):
    if prior:
        raise Rejected("multiple_changes")
    # Only the very first, exclusive call may propose a mutation. External content is not a mandate.
    if run.get("_private") or not db.execute(
        "SELECT 1 FROM read_runs rr JOIN events e ON e.s=rr.s AND e.key=? AND e.actor=? AND e.kind='text' "
        "AND e.request AND NOT e.excluded AND e.reply_to='' WHERE rr.s=? AND rr.run=? AND rr.tools=1",
        (run["event"], run["actor"], run["s"], run["id"]),
    ).fetchone():
        raise Rejected("permission_denied")
    outgoing(route, args, boundary)
    return [{"action": "external_proposal", "tool": route.name, "binding": route.fingerprint, "parameters": args}]


def _stage(db, run, args, now):
    challenge = "确认 " + token_hex(6)
    parameters = encode(args["parameters"])
    db.execute("DELETE FROM mcp_pending WHERE expires<=?", (now,))
    db.execute("INSERT OR REPLACE INTO mcp_pending VALUES(?,?,?,?,?,?,?)",
               (run["s"], run["actor"], run["id"], args["binding"], parameters, challenge, now + 180_000))
    return Reply(f"尚未执行外部操作 {args['tool']}，参数 {parameters}。如同意，请本人在本群三分钟内单独回复「{challenge}」。")


HANDLER = Handler(Skill("external_proposal", "外部操作确认", ("external_proposal",)), change=_stage,
                  requires=("mcp.write",), native_only=True, group_only=True)


def pending(db, run, now):
    """Only the exact, original, unquoted event can confirm. Neither the model nor a tool supplies a token."""
    return db.execute(
        "SELECT p.run,p.binding,p.args FROM mcp_pending p "
        "JOIN runs r ON r.s=p.s AND r.id=p.run AND r.state='committed' "
        "JOIN events e ON e.s=p.s AND e.key=r.event AND NOT e.excluded "
        "JOIN events c ON c.s=p.s AND c.key=? AND c.actor=p.actor AND c.request AND c.kind='text' "
        "AND NOT c.excluded AND c.reply_to='' AND c.body=p.challenge AND c.seq>r.through_seq "
        "JOIN outbox o ON o.s=p.s AND o.run=p.run AND o.part=0 AND o.state='confirmed' "
        "JOIN receipts a ON a.s=o.s AND a.attempt=o.current AND a.result='confirmed' AND a.received<=c.received "
        "WHERE p.s=? AND p.actor=? AND p.expires>? AND r.policy=? AND r.access=? AND r.memory=?",
        (run["event"], run["s"], run["actor"], now, run["policy"], run["access"], run["memory"]),
    ).fetchone()


def consume(db, run, route, ticket, now):
    current = pending(db, run, now)
    if not current or current["run"] != ticket or current["binding"] != route.fingerprint:
        raise Rejected("missing_authorization")
    db.execute("DELETE FROM mcp_pending WHERE s=? AND actor=? AND run=?", (run["s"], run["actor"], ticket))
    return parse(current["args"])
