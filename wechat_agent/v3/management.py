"""Trusted scope commands. This catalog is never part of the chat tool registry."""
from __future__ import annotations

from dataclasses import asdict

from . import (access, clues, conversation, features, media, participation, schedule_policy,
               share_sources, sharing, video, voice, watches)
from .contracts import Rejected, Scope, digest, identifier
from .storage import capabilities

_RIGHTS = {
    "scope": "scope", "persona": "persona", "voice": "voice", "grants": "grants",
    "participation": "settings", "web": "settings", "media": "settings", "skills": "settings",
    "schedule_policy": "settings", "watch_policy": "settings", "video": "settings",
    "recall": "settings", "profile": "settings",
}


def get_scope(db, operator, s):
    if not operator.owner and operator.scope != s:
        raise Rejected("unavailable")
    row = db.execute("SELECT * FROM scopes WHERE s=?", (s,)).fetchone()
    if not row:
        raise Rejected("unavailable")
    return row


def target(row):
    return Scope(row["account"], row["kind"], row["peer"])


def require_section(operator, s, section):
    if not isinstance(section, str) or section not in _RIGHTS:
        raise Rejected("invalid_section")
    operator.require(s, _RIGHTS[section])


def revision(db, row):
    """Ignore new messages and usage counters. Include changes from other trusted entry points."""
    s = row["s"]
    controls = [tuple(r) for r in db.execute(
        "SELECT free,echo,bubble,cooldown_s,max_daily,quiet_s FROM participation WHERE s=?", (s,))]
    limits = db.execute("SELECT daily_checks,max_daily,cooldown_s FROM watch_policy WHERE s=?", (s,)).fetchone()
    members = db.execute("SELECT COALESCE(SUM(revision),0) FROM members WHERE s=?", (s,)).fetchone()[0]
    return digest(s, row["enabled"], row["policy"], row["memory"], controls, tuple(limits or ()),
                  schedule_policy.limits(db, s), members, sharing._enabled(db, s))


def _values(db, s, table, defaults):
    row = db.execute("SELECT * FROM " + table + " WHERE s=?", (s,)).fetchone()
    return {k: (bool(row[k]) if isinstance(v, bool) else row[k]) for k, v in defaults.items()} if row else defaults


def settings(app, db, operator, row):
    s = row["s"]
    data = {}
    if operator.permits(s, "scope"):
        data["scope"] = {"enabled": bool(row["enabled"])}
    if not row["enabled"]:
        return data
    if operator.permits(s, "voice"):
        data["voice"] = _values(db, s, "voice_settings", dict(voice.DEFAULTS))
    if operator.permits(s, "persona"):
        data["persona"] = conversation.persona(db, s)
    if operator.permits(s, "settings"):
        flags = features.flags(db, s)
        data.update(
            skills={k: flags.get(k, k not in features.OPTIONAL) for k in app.runner.kernel.skills},
            web=_values(db, s, "share_settings", dict(enabled=False, auto=False, browser=False, search=False)),
            media=_values(db, s, "media_policy", dict(enabled=False, indexing="off")),
            video=asdict(video.settings(db, s)), schedule_policy=schedule_policy.limits(db, s),
        )
        if row["kind"] == "group":
            joined = participation.status(db, s, app.clock())
            watch = watches.status(db, s, app.clock())
            keys = ("cooldown_s", "max_daily", "quiet_s")
            data["participation"] = {**{k: bool(joined[k]) for k in ("free", "echo", "bubble")},
                                     **{k: joined[k] for k in keys}}
            data["watch_policy"] = {k: watch[k] for k in ("daily_checks", "max_daily", "cooldown_s")}
            data["profile"] = {"enabled": sharing._enabled(db, s)}
            data["recall"] = _values(db, s, "recall_policy", dict(zip(("mode","max_daily","timeout_ms"), clues.DEFAULT)))
    return data


def members(db, row, *, after="", limit=100):
    s = row["s"]
    rows = db.execute(
        "SELECT actor,(SELECT author FROM events e WHERE e.s=? AND e.actor=x.actor AND author!='' "
        "AND NOT excluded ORDER BY seq DESC LIMIT 1) AS name FROM ("
        "SELECT actor FROM members WHERE s=? UNION SELECT actor FROM events WHERE s=? AND NOT excluded"
        ") AS x WHERE actor>? AND actor!=? ORDER BY actor LIMIT ?", (s, s, s, after, row["account"], limit))
    return [dict(r, capabilities=sorted(capabilities(db, s, r["actor"]))) for r in rows]


def _grant(db, row, values):
    if set(values) != {"actor", "capabilities"}:
        raise Rejected("invalid_grants")
    actor, rights = identifier(values["actor"]), values["capabilities"]
    if (actor == row["account"] or not isinstance(rights, list) or any(not isinstance(k, str) for k in rights)
            or len(set(rights)) != len(rights) or not db.execute(
                "SELECT 1 FROM members WHERE s=? AND actor=? UNION ALL "
                "SELECT 1 FROM events WHERE s=? AND actor=? AND NOT excluded LIMIT 1",
                (row["s"], actor, row["s"], actor)).fetchone()):
        raise Rejected("invalid_grants")
    access.grant(db, target(row), actor, set(rights))


def change(app, db, operator, row, section, values):
    s = row["s"]
    require_section(operator, s, section)
    if not isinstance(values, dict) or not values:
        raise Rejected("invalid_arguments")
    if section == "grants":
        _grant(db, row, values)
        return
    current = settings(app, db, operator, row).get(section)
    if current is None or not values.keys() <= current.keys():
        raise Rejected("invalid_arguments")
    merged = {**current, **values}
    if section == "scope":
        access.configure(db, target(row), **merged)
    elif section == "profile":
        sharing.allow(db, target(row), **merged)
    elif section == "skills":
        for key, enabled in values.items():
            features.configure(db, s, app.runner.kernel.skills, key, enabled)
    elif section == "participation":
        participation.configure(db, s, app.clock(), **merged)
    else:
        services = {"web": share_sources, "video": video, "media": media, "schedule_policy": schedule_policy,
                    "watch_policy": watches, "voice": voice, "persona": conversation, "recall": clues}
        services[section].configure(db, s, **merged)


def stop(db, row, run, now):
    from .runtime import cancel

    current = db.execute("SELECT actor FROM runs WHERE s=? AND id=?", (row["s"], run)).fetchone()
    if not current or not cancel(db, target(row), current["actor"], run, now):
        raise Rejected("no_pending_work")
