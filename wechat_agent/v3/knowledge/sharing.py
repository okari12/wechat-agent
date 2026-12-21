"""Opt-in self-service profile fields. No scope discovery or model-selected target."""
from __future__ import annotations

import re

from ..contracts import Rejected, identifier
from ..persistence.storage import invalidate, policy
from ..policy import features

_FIELD = {
    "nickname": r"[\w·-]{1,12}",
    "language": r"(?:简体中文|繁体中文|中文|英语|英文|日语|日文|粤语|法语|德语|西班牙语)",
    "length": r"(?:简短|精简|详细|简洁|展开|只说结论|先说结论)",
    "detail": r"(?:入门|基础|进阶|专业|通俗|深入)",
    "expertise": r"[\w.+#-]{2,18}",
}


def _enabled(db, s):
    if features.allowed(db, s, "grounded_memory"):
        return False
    return bool(db.execute("SELECT 1 FROM profile_policy WHERE s=? AND enabled", (s,)).fetchone())


def _clear(db, condition, params):
    targets = db.execute("SELECT DISTINCT s FROM profile_fields WHERE active AND " + condition, params).fetchall()
    if not targets:
        return
    db.execute("UPDATE profile_fields SET active=0,value='',revision=revision+1 WHERE active AND " + condition, params)
    for target in targets:
        invalidate(db, target[0])


def revoke_fact(db, origin, fact):
    _clear(db, "origin=? AND fact=?", (origin, fact))


def disable(db, s):
    db.execute("UPDATE profile_policy SET enabled=0 WHERE s=?", (s,))
    _clear(db, "(origin=? OR s=?)", (s, s))


def allow(db, scope, enabled):
    if type(enabled) is not bool or policy(db, scope.key)["kind"] != "group":
        raise Rejected("invalid_profile_policy")
    if not enabled:
        disable(db, scope.key)
    else:
        db.execute("INSERT OR REPLACE INTO profile_policy VALUES(?,1)", (scope.key,))


def _check_revision(db, target, actor, field, revision):
    if type(revision) is not int or not isinstance(field, str) or field not in _FIELD:
        raise Rejected("invalid_field")
    row = db.execute("SELECT revision,active FROM profile_fields WHERE s=? AND actor=? AND field=?",
                     (target, actor, field)).fetchone()
    if revision != (row["revision"] if row else 0):
        raise Rejected("stale_field")
    return row and row["active"]


def publish(db, source, target, actor, ref, *, field, value, revision):
    origin, s = source.key, target.key
    if source.account != target.account or origin == s:
        raise Rejected("invalid_target")
    for key in (origin, s):
        if policy(db, key)["kind"] != "group" or not _enabled(db, key) or not db.execute(
            "SELECT 1 FROM events WHERE s=? AND actor=? AND origin='live' AND NOT excluded "
            "AND kind='text' LIMIT 1", (key, identifier(actor)),
        ).fetchone():
            raise Rejected("profile_forbidden")
    _check_revision(db, s, actor, field, revision)
    fact = db.execute(
        "SELECT * FROM facts WHERE s=? AND ref=? AND subject=? AND NOT shared AND active AND NOT forgotten",
        (origin, identifier(ref), actor),
    ).fetchone()
    if (not fact or not isinstance(value, str) or not re.fullmatch(_FIELD[field], value)
            or value not in fact["text"] or value == fact["text"]):
        raise Rejected("invalid_field")
    db.execute("INSERT OR REPLACE INTO profile_fields VALUES(?,?,?,?,?,?,?,?,1)",
               (s, actor, field, value, origin, fact["id"], fact["revision"], revision + 1))
    invalidate(db, s)
    return revision + 1


def withdraw(db, target, actor, field, revision):
    s = target.key
    policy(db, s)
    if not _check_revision(db, s, identifier(actor), field, revision):
        raise Rejected("stale_field")
    _clear(db, "s=? AND actor=? AND field=?", (s, actor, field))
    return revision + 1


def profile(db, s, actor):
    policy(db, s)
    if not _enabled(db, s):
        return {}
    return dict(db.execute(
        "SELECT p.field,p.value FROM profile_fields p JOIN facts f "
        "ON p.origin=f.s AND f.id=p.fact AND f.revision=p.version AND p.actor=f.subject "
        "JOIN scopes c ON c.s=f.s JOIN profile_policy pp ON pp.s=c.s "
        "WHERE p.s=? AND p.actor=? AND p.active AND c.enabled AND pp.enabled AND f.active AND NOT f.shared "
        "AND NOT EXISTS (SELECT 1 FROM features z WHERE z.s=f.s AND z.name='grounded_memory' AND z.enabled) "
        "AND EXISTS (SELECT 1 FROM fact_evidence v JOIN events e ON v.s=e.s AND v.source=e.key "
        "WHERE v.s=f.s AND v.fact=f.id AND v.revision=f.revision AND NOT e.excluded)",
        (s, identifier(actor)),
    ))
