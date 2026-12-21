"""Bind registered shares to visible events. Never accept URLs from the model or a forwarded caption."""
from __future__ import annotations

from wechat_agent.core.links import ShareCard, extract_urls

from . import features
from .contracts import Rejected, digest
from .sites.content import commercial_card
from .storage import capabilities, invalidate, policy

RECENT_MS = 30 * 60_000
TTL = 15 * 60_000
MAX_PAGES = 64


def llm_review_enabled(db, s):
    return bool(db.execute("SELECT 1 FROM share_text_review WHERE s=? AND enabled", (s,)).fetchone())


def configure(db, s, *, enabled, browser=False, search=False, auto=False, llm_review=None):
    group = policy(db, s)["kind"] == "group"
    if (any(type(v) is not bool for v in (enabled, browser, search, auto))
            or (llm_review is not None and type(llm_review) is not bool)
            or (not enabled and (browser or search or auto)) or (auto and not group)):
        raise Rejected("invalid_share_settings")
    changed = llm_review is not None and llm_review_enabled(db, s) != llm_review
    if changed:
        db.execute("INSERT OR REPLACE INTO share_text_review VALUES(?,?)", (s, llm_review))
    if db.execute(
        "INSERT INTO share_settings VALUES(?,?,?,?,?) ON CONFLICT(s) DO UPDATE SET enabled=excluded.enabled,"
        "auto=excluded.auto,browser=excluded.browser,search=excluded.search "
        "WHERE (enabled,auto,browser,search)!=(excluded.enabled,excluded.auto,excluded.browser,excluded.search)",
        (s, enabled, auto, browser, search),
    ).rowcount or changed:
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
    # Auto-reading is an opt-in for standalone shares. A URL inside someone's conversation is still
    # registered so an explicit question can refer to it without a second unsolicited summary.
    return bool(cfg["auto"] and len(urls) == 1 and len(urls[0]) <= 2048 and msg.actor != policy(db, s)["account"]
                and (not commercial_card(card) if card else msg.text.strip().rstrip(".,;:!?，。；：！？") == urls[0]))


def automatic(run):
    return run["request_key"].startswith("auto-share:")


def candidates(db, run, events, grants, *, combine=False):
    s = run["s"]
    ref = next((e["reply_to"] for e in reversed(events) if e["reply_to"]), "")
    base = ("SELECT c.* FROM share_sources c JOIN events e ON c.s=e.s AND c.event=e.key "
            "WHERE e.s=? AND NOT e.excluded AND (e.actor=? OR ?) "
            "AND e.seq>coalesce((SELECT through_seq FROM conversation_resets WHERE s=e.s AND actor=?),0) ")
    bind = (s, run["actor"], int("history.read" in grants), run["actor"])
    # through_seq ends just before the current user input. Only historical dependencies use it.
    history = base + "AND e.seq<=? AND e.at<=? "
    horizon = (*bind, run["through_seq"], run["anchor"])
    if ref:
        quoted = db.execute(history + "AND c.event=? ORDER BY c.ordinal LIMIT 2", (*horizon, ref)).fetchall()
        if combine:
            direct = db.execute(base + "AND c.event=? ORDER BY c.ordinal", (*bind, events[-1]["key"])).fetchall()
            if direct:
                if not quoted:
                    return "direct", direct
                if len(quoted) + len(direct) > 2:
                    raise Rejected("share_ambiguous")
                return "pair", quoted + direct
        return "quote", quoted
    for event in reversed(events):
        direct = db.execute(base + "AND c.event=? ORDER BY c.ordinal", (*bind, event["key"])).fetchall()
        if direct:
            return "direct", direct
    recent = db.execute(
        history + "AND NOT e.request AND e.category='shares' AND e.at>=? "
        "ORDER BY e.at DESC,e.seq DESC LIMIT 2",
        (*horizon, run["anchor"]-RECENT_MS),
    ).fetchall()
    return "recent", recent


def can_render(db, run, grants, cfg):
    return bool(cfg and cfg["browser"] and {"links.read", "links.render"} <= grants
                and not automatic(run) and not run["job"] and policy(db, run["s"])["kind"] == "group")


def access(db, run, *, search=False):
    cfg = settings(db, run["s"])
    grants = capabilities(db, run["s"], run["actor"])
    if isinstance(run, dict) and (bound := run.get("bound_task")):
        grants &= bound["grants"]
        if cfg:
            cfg = dict(cfg, browser=0, search=int("search" in bound["skills"]))
    auto = automatic(run)
    permit = cfg and ((cfg["search"] and "web.search" in grants and not auto) if search else
                      (cfg["auto"] if auto else "links.read" in grants))
    if not permit:
        raise Rejected("access_changed")
    if cfg["browser"] and not can_render(db, run, grants, cfg):
        cfg = dict(cfg, browser=0)
    return cfg, grants


def require_render(app, run):
    """Recheck the live lease and both grants before each browser request and result."""
    from .runtime import check_lease

    with app.store.read() as db:
        check_lease(db, run, app.clock())
        cfg, _ = access(db, run)
        if not cfg["browser"]:
            raise Rejected("permission_denied")


def shared_request(reader, run, row):
    """Only the host calls this with an authorized row from candidates(), never tool arguments."""
    sites = getattr(reader, "sites", None)
    if not sites or not {"s", "event", "ordinal"}.issubset(row.keys()) or row["s"] != run["s"]:
        return None
    return sites.request(row["url"], event=(row["s"], row["event"], row["ordinal"]))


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
    # Text-only cache rows have no share_payloads.coverage. Preserve partial coverage on replay.
    channel = "partial:" + page.channel if page.status == "partial" else page.channel
    db.execute("DELETE FROM share_cache WHERE s=? AND expires<=?", (s, now))
    db.execute(
        "INSERT OR REPLACE INTO share_cache VALUES(?,?,?,?,?,?,?,?,?,?)",
        (s, key, source["event"], source["ordinal"], page.url, page.title, page.text, channel, now, now+TTL),
    )
    db.execute(
        "DELETE FROM share_cache WHERE s=? AND cache_key IN "
        "(SELECT cache_key FROM share_cache WHERE s=? ORDER BY created DESC,rowid DESC LIMIT -1 OFFSET ?)",
        (s, s, MAX_PAGES),
    )
