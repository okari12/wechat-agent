"""Per-scope skill switches. Re-enabling never reactivates a paused commitment."""
from __future__ import annotations

from ..contracts import Rejected
from ..persistence.storage import policy

OPTIONAL = frozenset({"files", "fortune", "sandbox", "illustrations", "hosted_search", "hosted_image", "grounded_memory"})


# The first three operations already belonged to each conversation. The remaining
# defaults apply to verified group members only, never to a DM or a console login.
PERSONAL = frozenset({"chat.reply", "memory.personal", "schedule.personal"})
INHERITED = frozenset({"history.read", "files.read", "media.read", "links.read",
                       "links.media", "web.search", "schedule.repeat"})
_CAP_SKILLS = {
    "chat.reply": ("dialogue",), "chat.mention": ("dialogue",),
    "memory.personal": ("memory",), "memory.manage": ("group_notes",),
    "history.read": ("archive",), "quotes.manage": ("quote_management",),
    "schedule.personal": ("schedules",), "schedule.repeat": ("schedules",),
    "schedule.report": ("schedules", "group_insights"), "schedule.agent": ("schedules",),
    "schedule.watch": ("schedules",), "media.read": ("vision",), "voice.transcribe": ("voice_input",),
    "files.read": ("files",), "files.send": ("files",), "sandbox.run": ("sandbox",),
    "charts.draw": ("charts",), "images.create": ("illustrations",), "hosted.image": ("hosted_image",),
    "links.read": ("shares",), "links.media": ("shares", "share_media"),
    "links.render": ("shares",), "web.search": ("search",), "mcp.write": ("external_proposal",),
}
CAPABILITIES = frozenset(_CAP_SKILLS)


def room_capabilities(db, room):
    """Combine skill switches with actual per-room service settings, without granting a service."""
    s = room["s"]
    switches = dict(db.execute("SELECT name,enabled FROM features WHERE s=?", (s,)))
    enabled = {cap for cap, names in _CAP_SKILLS.items()
               if all(switches.get(k, k not in OPTIONAL) for k in names)}
    # Local and provider-backed image generation share a base grant. Billing
    # still requires hosted.image, the provider switch and the cost ledger.
    if "hosted.image" in enabled:
        enabled.add("images.create")
    media, web, render, search, video, voice, repeat = db.execute(
        "SELECT m.enabled,w.enabled,w.browser,w.search,json_extract(v.value,'$.enabled'),"
        "a.input_enabled,coalesce(g.member_repeat,1) FROM scopes c "
        "LEFT JOIN media_policy m USING(s) LEFT JOIN share_settings w USING(s) "
        "LEFT JOIN video_settings v USING(s) LEFT JOIN voice_settings a USING(s) "
        "LEFT JOIN group_options g USING(s) WHERE c.s=?", (s,),
    ).fetchone()
    for cap, on in (("media.read", media), ("voice.transcribe", voice), ("links.read", web),
                    ("links.render", web and render), ("web.search", web and search),
                    ("links.media", web and video)):
        if not on:
            enabled.discard(cap)
    defaults = set(PERSONAL)
    if room["kind"] == "group":
        defaults.update(INHERITED)
        if not repeat:
            defaults.discard("schedule.repeat")
    return defaults, enabled


def flags(db, s):
    policy(db, s)
    return {r[0]: bool(r[1]) for r in db.execute("SELECT name,enabled FROM features WHERE s=?", (s,))}


def allowed(db, s, name):
    row = db.execute("SELECT enabled FROM features WHERE s=? AND name=?", (s, name)).fetchone()
    return bool(row[0]) if row else name not in OPTIONAL


def require(db, s, name):
    if not allowed(db, s, name):
        raise Rejected("skill_disabled")


def configure(db, s, catalog, name, enabled):
    policy(db, s)
    if not isinstance(name, str) or name not in catalog or type(enabled) is not bool:
        raise Rejected("invalid_skill")
    if allowed(db, s, name) == enabled:
        return
    db.execute("INSERT OR REPLACE INTO features VALUES(?,?,?)", (s, name, enabled))
    db.execute("UPDATE scopes SET policy=policy+1 WHERE s=?", (s,))
    if name == "grounded_memory":
        # A legacy profile can depend on this scope even if its target did not change settings.
        db.execute("UPDATE scopes SET policy=policy+1 WHERE s IN "
                   "(SELECT s FROM profile_fields WHERE origin=? AND active)", (s,))
    if not enabled and name in ("schedules", "group_insights"):
        db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND state='active' "
                   "AND (? OR period!='')", (s, int(name == "schedules")))
    if not enabled and name == "files":
        db.execute("DELETE FROM group_files WHERE s=?", (s,))
    if not enabled and name == "archive":
        db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND state='active' "
                   "AND format='wordcloud'", (s,))
    if not enabled and name == "voice_input":
        db.execute("DELETE FROM voice_sources WHERE s=?", (s,))
        db.execute("UPDATE voice_settings SET transcribe_all=0 WHERE s=?", (s,))
    if not enabled and name == "vision":
        pause_image_watches(db, s)
    if not enabled and name in ("shares", "share_media"):
        db.execute("DELETE FROM share_cache WHERE s=?", (s,))


def pause_image_watches(db, s):
    db.execute("UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND state='active' AND next_at=-1 "
               "AND json_extract(rule,'$.images')=1", (s,))
