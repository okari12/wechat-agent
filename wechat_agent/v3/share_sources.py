"""At most one in-scope share can be selected. No URLs from a model or forwarded caption."""
from __future__ import annotations

from wechat_agent.core.links import ShareCard, extract_urls
from . import features
from .contracts import Rejected, digest
from .storage import capabilities, invalidate, policy

RECENT_MS = 30 * 60_000
TTL = 15 * 60_000
MAX_PAGES = 64


def configure(db, s, *, enabled, browser=False, search=False, auto=False):
    group = policy(db, s)["kind"] == "group"
    if (any(type(v) is not bool for v in (enabled, browser, search, auto))
            or (not enabled and (browser or search or auto)) or (auto and not group)):
        raise Rejected("invalid_share_settings")
    if db.execute(
        "INSERT INTO share_settings VALUES(?,?,?,?,?) ON CONFLICT(s) DO UPDATE SET enabled=excluded.enabled,"
        "auto=excluded.auto,browser=excluded.browser,search=excluded.search "
        "WHERE (enabled,auto,browser,search)!=(excluded.enabled,excluded.auto,excluded.browser,excluded.search)",
        (s, enabled, auto, browser, search),
    ).rowcount:
        db.execute("DELETE FROM share_cache WHERE s=?", (s,))
        invalidate(db, s)


def settings(db, s):
    return db.execute("SELECT * FROM share_settings WHERE s=? AND enabled", (s,)).fetchone()


def register(db, s, msg):
    if not msg.link and (msg.kind != "text" or "://" not in msg.text):
        return False
    cfg = settings(db, s)
    if not cfg or not features.allowed(db, s, "shares"):
        return False
    card = ShareCard.from_fields(msg.link, msg.text[:256], msg.description) if msg.link else None
    urls = ([card.url] if card else []) if msg.kind == "card" else extract_urls(msg.text)[:2]
    for ordinal, url in enumerate(urls, 1):
        if len(url) <= 2048:
            db.execute("INSERT INTO share_sources VALUES(?,?,?,?,?,?)",
                       (s, msg.key, ordinal, url, card.title if card else "", card.description if card else ""))
    return bool(cfg["auto"] and len(urls) == 1 and len(urls[0]) <= 2048 and msg.actor != policy(db, s)["account"]
                and (card or not msg.text.lstrip().startswith(("@", "＠", "/"))))


def automatic(run):
    return run["request_key"].startswith("auto-share:")


def candidates(db, run, events, grants):
    s = run["s"]
    ref = next((e["reply_to"] for e in reversed(events) if e["reply_to"]), "")
    base = ("SELECT c.* FROM share_sources c JOIN events e ON c.s=e.s AND c.event=e.key "
            "WHERE e.s=? AND NOT e.excluded AND (e.actor=? OR ?) ")
    bind = (s, run["actor"], int("history.read" in grants))
    if ref:
        return "quote", db.execute(base + "AND c.event=? AND e.seq<=? LIMIT 2",
                                   (*bind, ref, run["through_seq"])).fetchall()
    for event in reversed(events):
        direct = db.execute(base + "AND c.event=?", (*bind, event["key"])).fetchall()
        if direct:
            return "direct", direct
    recent = db.execute(
        base + "AND NOT e.request AND e.category='shares' AND e.seq<=? AND e.at BETWEEN ? AND ? "
        "ORDER BY e.at DESC,e.seq DESC LIMIT 2",
        (*bind, run["through_seq"], run["anchor"]-RECENT_MS, run["anchor"]),
    ).fetchall()
    return "recent", recent


def access(db, run, *, search=False):
    cfg = settings(db, run["s"])
    grants = capabilities(db, run["s"], run["actor"])
    auto = automatic(run)
    permit = cfg and ((cfg["search"] and "web.search" in grants and not auto) if search else
                      (cfg["auto"] if auto else "links.read" in grants))
    if not permit:
        raise Rejected("access_changed")
    return cfg, grants


def cache_key(url, config, reader_identity):
    return digest("public-text-2", url, config["browser"], reader_identity)


def cached(db, run, key, now):
    return db.execute(
        "SELECT c.* FROM share_cache c JOIN events e ON c.s=e.s AND c.event=e.key "
        "WHERE c.s=? AND c.cache_key=? AND c.expires>? AND c.created<=? AND NOT e.excluded "
        "AND (e.actor=? OR ?) LIMIT 1",
        (run["s"], key, now, now, run["actor"], int("history.read" in capabilities(db, run["s"], run["actor"]))),
    ).fetchone()


def save(db, s, key, source, page, now):
    db.execute("DELETE FROM share_cache WHERE s=? AND expires<=?", (s, now))
    db.execute(
        "INSERT OR REPLACE INTO share_cache VALUES(?,?,?,?,?,?,?,?,?,?)",
        (s, key, source["event"], source["ordinal"], page.url, page.title, page.text, page.channel, now, now+TTL),
    )
    db.execute(
        "DELETE FROM share_cache WHERE s=? AND cache_key IN "
        "(SELECT cache_key FROM share_cache WHERE s=? ORDER BY created DESC,rowid DESC LIMIT -1 OFFSET ?)",
        (s, s, MAX_PAGES),
    )
