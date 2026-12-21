"""Legacy authorization has no implicit owner or administrator grant in V3."""

from collections import defaultdict

from ..context import conversation
from ..contracts import Rejected, encode, identifier
from ..policy import access

GRANTS = {
    "repeat_reminder": {"schedule.repeat"},
    "manage_quotes": {"quotes.manage"},
    "manage_memory": {"memory.manage"},
}
GRANTS["group_mod"] = set.union(*GRANTS.values())


def transfer(t, row, personas):
    access.configure(t.db, t.scope, enabled=True)
    t.db.execute("INSERT INTO migration_header VALUES(?,?,?)", (t.s, t.old, t.now))
    role = row["persona"]
    if role and role in personas:
        conversation.configure(t.db, t.s, **personas[role])
    outcome = "held:missing_persona" if role and role not in personas else "imported"
    t.note("scopes", t.old, row, t.s, outcome)
    for member in t.records("known_members"):
        actor = member["user_id"]
        try:
            identifier(actor)
        except Rejected:
            t.note("known_members", actor, member, outcome="held:invalid_member")
            continue
        t.db.execute("INSERT INTO members VALUES(?,?,0)", (t.s, actor))
        t.note("known_members", actor, member, actor)
    grants = defaultdict(set)
    for grant in t.records("member_grants"):
        actor, cap = grant["user_id"], grant["capability"]
        key = encode([actor, cap])
        try:
            identifier(actor)
            identifier(grant["granted_by"])
            if cap not in GRANTS or t.scope.kind == "dm" and actor != t.scope.peer:
                raise Rejected("unknown_grant")
        except Rejected:
            t.note("member_grants", key, grant, outcome="held:unverified_grant")
            continue
        grants[actor].update(GRANTS[cap])
        t.note("member_grants", key, grant, actor)
    for actor, caps in grants.items():
        access.grant(t.db, t.scope, actor, caps)
