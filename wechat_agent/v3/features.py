"""Per-scope skill switches. Re-enabling never reactivates a paused commitment."""
from __future__ import annotations

from .contracts import Rejected
from .storage import policy

OPTIONAL = frozenset({"files", "fortune", "sandbox", "illustrations", "hosted_search", "hosted_image", "grounded_memory"})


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
