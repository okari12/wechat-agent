"""Trusted scope commands. This catalog is never part of the chat tool registry."""
from __future__ import annotations

from dataclasses import asdict

from ..context import conversation
from ..contracts import Rejected, Scope, digest, identifier
from ..delivery import directory
from ..intake import participation
from ..knowledge import sharing
from ..media import library as media
from ..media import video, voice
from ..persistence.storage import capabilities, grant_version, member_scope, overrides
from ..policy import access, features, quota
from ..recollection import clues, indexing
from ..scheduling import job_tasks, jobs, triggers, watches
from ..scheduling import policy as schedule_policy
from ..web import sources as share_sources

_RIGHTS = {
    "scope": "scope", "persona": "persona", "voice": "voice", "grants": "grants",
    "participation": "settings", "web": "settings", "media": "settings", "skills": "settings",
    "schedule_policy": "settings", "watch_policy": "settings", "video": "settings",
    "limits": "settings", "recall": "settings", "profile": "settings", "history_index": "settings",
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


def track_changes(db):
    """Track settings that do not advance scope.policy, including direct service commands."""
    db.execute("CREATE TABLE IF NOT EXISTS console_revisions(s TEXT PRIMARY KEY,version INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS console_grants(member TEXT PRIMARY KEY, revision INTEGER NOT NULL)")
    for table in ("participation", "watch_policy", "schedule_settings", "profile_policy", "members",
                  "media_policy", "share_settings", "recall_policy", "stickers", "usage_policy", "directory_rooms"):
        for op in ("INSERT", "UPDATE", "DELETE"):
            side = "OLD" if op == "DELETE" else "NEW"
            db.execute(
                f"CREATE TRIGGER IF NOT EXISTS console_{table}_{op} AFTER {op} ON {table} BEGIN "
                f"INSERT INTO console_revisions SELECT {side}.s,0 "
                f"WHERE NOT EXISTS (SELECT 1 FROM console_revisions WHERE s={side}.s); "
                f"UPDATE console_revisions SET version=version+1 WHERE s={side}.s; END"
            )


def revision(db, row):
    """Ignore new messages, evidence and usage counters."""
    state = db.execute("SELECT version FROM console_revisions WHERE s=?", (row["s"],)).fetchone()
    return digest(row["s"], row["enabled"], row["policy"], state[0] if state else 0)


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
            limits=quota.limits(db, s, app.budget),
            skills={k: flags.get(k, k not in features.OPTIONAL) for k in app.runner.actions.handlers},
            web=_values(db, s, "share_settings", {"enabled": False, "auto": False, "browser": False, "search": False}),
            media=_values(db, s, "media_policy", {"enabled": False, "indexing": "off"}),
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
            index = _values(db, s, "text_index_policy", {"mode": "off"})
            if app.history_encoder is not None or index["mode"] != "off":
                data["history_index"] = index
    return data


def members(db, row, args):
    if set(args) - {"after"}:
        raise Rejected("invalid_arguments")
    after = identifier(args["after"]) if "after" in args else ""
    limit = 100
    s = row["s"]
    rows = db.execute(
        "SELECT actor,(SELECT author FROM events e WHERE e.s=? AND e.actor=x.actor AND author!='' "
        "AND NOT excluded ORDER BY seq DESC LIMIT 1) AS name FROM ("
        "SELECT actor FROM members WHERE s=? UNION SELECT actor FROM events WHERE s=? AND NOT excluded "
        "AND origin='live' AND kind NOT IN ('bot','system')) AS x "
        "WHERE actor>? AND actor!=? AND actor!='notify@all' ORDER BY actor LIMIT ?", (s, s, s, after, row["account"], limit+1)).fetchall()
    items = []
    for member in rows[:limit]:
        actor = member["actor"]
        caps = sorted(capabilities(db, s, actor))
        changed = db.execute("SELECT 1 FROM console_grants WHERE member=? AND revision=?",
                             (digest(s, actor), grant_version(db, s, actor))).fetchone()
        grants, denied = overrides(db, s, actor)
        source = ("console" if changed else "service") if grants or denied else "room"
        items.append(dict(member, capabilities=caps, source=source,
                          explicit_grants=sorted(grants), explicit_denials=sorted(denied)))
    return {"members": items, "after": items[-1]["actor"] if len(rows) > limit else None}


def _member(db, row, identity):
    actor = identifier(identity)
    if not member_scope(db, row["s"], actor):
        raise Rejected("invalid_grants")
    return actor


def _grant(db, row, values):
    if not {"actor", "capabilities"} <= values.keys() <= {"actor", "capabilities", "denied"}:
        raise Rejected("invalid_grants")
    actor, s = _member(db, row, values["actor"]), row["s"]
    rights, denials = values["capabilities"], values.get("denied", [])
    for items in (rights, denials):
        if (not isinstance(items, list) or not all(isinstance(k, str) for k in items)
                or len(set(items)) != len(items)):
            raise Rejected("invalid_grants")
    grants, denied = set(rights), set(denials)
    if "denied" not in values:
        # Old panels submit a complete checkbox snapshot. Never materialize inherited
        # checks as personal grants or erase a denial hidden by a disabled switch.
        old, blocked = overrides(db, s, actor)
        current = capabilities(db, s, actor)
        denied = blocked | (current - features.PERSONAL - grants)
        grants -= current - old
    if access.grant(db, target(row), actor, grants, denied=denied):
        db.execute("INSERT OR REPLACE INTO console_grants VALUES(?,?)", (digest(s, actor), grant_version(db, s, actor)))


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
    if section == "video" and "site_duration_s" in values:
        profiles = values["site_duration_s"]
        active = getattr(app.web, "durations", {})
        if not isinstance(profiles, dict) or not profiles.keys() <= active.keys():
            raise Rejected("invalid_video_settings")
        other = {k: v for k, v in current["site_duration_s"].items() if k not in active}
        merged["site_duration_s"] = {**other, **profiles}
    if section == "scope":
        if merged["enabled"] and not directory.describe(db, s, app.clock()).get("available", True):
            raise Rejected("group_unavailable")
        access.configure(db, target(row), **merged)
    elif section == "profile":
        sharing.allow(db, target(row), **merged)
    elif section == "history_index":
        indexing.configure(db, s, available=app.history_encoder is not None, **merged)
    elif section == "skills":
        for key, enabled in values.items():
            features.configure(db, s, app.runner.actions.handlers, key, enabled)
    elif section == "limits":
        quota.configure(db, s, app.budget, **merged)
    elif section == "participation":
        participation.configure(db, s, app.clock(), **merged)
    else:
        services = {"web": share_sources, "video": video, "media": media, "schedule_policy": schedule_policy,
                    "watch_policy": watches, "voice": voice, "persona": conversation, "recall": clues}
        services[section].configure(db, s, **merged)


def stop(db, row, run, now):
    from ..persistence.runtime import cancel

    current = db.execute("SELECT actor FROM runs WHERE s=? AND id=?", (row["s"], run)).fetchone()
    if not current or not cancel(db, target(row), current["actor"], run, now):
        raise Rejected("no_pending_work")


def plans(db, operator, s, *, connection):
    operator.require(s, "schedule")
    rows = db.execute(
        "SELECT j.*,coalesce(m.focus,'') AS focus FROM open_jobs j "
        "LEFT JOIN job_modes m ON m.s=j.s AND m.job=j.id WHERE j.s=? AND (? OR j.owner=?) "
        "ORDER BY j.next_at,j.id", (s, operator.owner, operator.actor))
    items = []
    mismatched = job_tasks.mismatches(db, s, connection)
    for row in rows:
        job = jobs.from_row(row)
        rule = {k: v for k, v in job.rule.items() if k != "topic"}
        label = "主题监听" if rule["kind"] == "event" else triggers.stored(rule).label()
        if job.id in mismatched:
            label += " · " + job_tasks.BINDING_HINT
        items.append({"id": job.id, "ref": job.ref, "rule": rule, "label": label, "revision": job.revision,
                      "state": job.state, "owner": row["owner"], "period": job.period, "focus": job.focus,
                      "format": job.format, "next_at": job.next_at})
    return {"items": items, "actor": operator.actor}


def schedule(db, operator, row, args, now, *, connection):
    s = row["s"]
    operator.require(s, "schedule")
    if set(args) != {"actor", "change", "revision", "request_id"}:
        raise Rejected("invalid_request")
    if not operator.owner and args["actor"] != operator.actor:
        raise Rejected("unavailable")
    actor = _member(db, row, args["actor"])
    change = args["change"]
    if not isinstance(change, dict) or change.get("action") == "list":
        raise Rejected("invalid_request")
    key = "console:" + digest(operator.device, args["request_id"])
    jobs.command(db, s, actor, key, change, now, connection=connection)


def services(app, db, operator, row):
    s, now = row["s"], app.clock()
    result = {}
    if operator.permits(s, "voice"):
        usage = voice.usage(db, s, now)
        result["voice"] = {"input": voice.available(app.speech, "input"), "output": voice.available(app.speech, "output"),
                           "used_asr": usage["used_asr"], "used_tts": usage["used_tts"]}
    if operator.permits(s, "settings"):
        result["model"] = {"vision": bool(getattr(app.provider, "supports_vision", False)), "max_calls": quota.MODEL_LIMIT,
                           "per_turn": app.budget.per_turn, "reserve": app.budget.reserve}
        if app.native_read and app.native_read.hosted_image:
            result["image_service"] = app.native_read.hosted_image.status(db, s, now)
        if row["kind"] == "group":
            encoder = app.history_encoder
            count = db.execute("SELECT count(*) FROM text_vectors WHERE s=? AND version=?",
                               (s, encoder.version)).fetchone()[0] if encoder else 0
            result["history_index"] = {"available": encoder is not None, "count": count}
            if getattr(encoder, "reranker", None) is not None:
                result["history_index"]["reranker"] = True
        result["web"] = {"available": app.web is not None, "durations": getattr(app.web, "durations", {}),
                         "media": bool(getattr(app.web, "allow_media", False)),
                         "browser": bool(getattr(app.web, "allow_browser", False)),
                         "search": bool(getattr(app.web, "allow_search", False))}
        used = {"schedules": schedule_policy.status(db, s)["used"], "calls": quota.calls(db, s, now)}
        if row["kind"] == "group":
            watch = watches.status(db, s, now)
            joined = participation.usage(db, s, now)
            used.update(checks=watch["checks"], notices=watch["notices"], participation=joined["used"],
                        last_joined=joined["latest"])
        result["used"] = used
    return result
