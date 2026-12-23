"""Only an inbound event can grant a registered share its original, signed request parameters."""
from __future__ import annotations

from urllib.parse import urlsplit

from wechat_agent.core.links import ShareCard, extract_urls

from ..context.excerpts import clean
from ..contracts import Rejected, digest
from ..persistence.runtime import check_lease
from ..persistence.storage import capabilities, invalidate, policy, trace
from ..policy import features
from ..policy.egress import redact
from ..sites.commands import standalone
from ..workspace import artifacts, assets
from .http import Unsafe, public_url
from .http import redact as citation
from .reader import Page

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


def settings(db, s, *, search=False):
    sql = "SELECT * FROM share_settings WHERE s=? AND enabled"
    return db.execute(sql + (" AND search" if search else ""), (s,)).fetchone()


def register(db, s, msg, *, ports=None):
    extra = ""
    if not msg.link and "://" not in msg.text and (
        msg.kind != "text" or not (extra := standalone(msg.text, amagi=getattr(ports, "amagi", None)))
    ):
        return False
    cfg = settings(db, s)
    if not cfg or not features.allowed(db, s, "shares"):
        return False
    card = ShareCard.from_fields(msg.link, msg.text[:256], msg.description) if msg.link else None
    if msg.kind == "card":
        urls = [card.url] if card else []
    else:
        urls = [extra] if extra else extract_urls(msg.text)[:2]
    for ordinal, url in enumerate(urls, 1):
        if len(url) <= 2048:
            db.execute("INSERT INTO share_sources VALUES(?,?,?,?,?,?)",
                       (s, msg.key, ordinal, url, card.title if card else "", card.description if card else ""))
    if not cfg["auto"] or len(urls) != 1 or "links.read" not in capabilities(db, s, msg.actor):
        return False
    if extra:
        return True
    try:
        public_url(urls[0])
    except Unsafe:
        return False
    return True


def automatic(run):
    return run["request_key"].startswith("auto-share:")


def candidates(db, run, events, grants, *, combine=False):
    if run["job"]:
        # A scheduled objective has no inbound share envelope or recent chat authority.
        return "direct", [{"url": url, "title": ""} for url in extract_urls(events[-1]["body"])]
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
                and not automatic(run) and policy(db, run["s"])["kind"] == "group")


def access(db, run, *, search=False):
    cfg = settings(db, run["s"])
    grants = capabilities(db, run["s"], run["actor"])
    if isinstance(run, dict) and (bound := run.get("bound_task")):
        grants &= bound["grants"]
        if cfg:
            cfg = dict(cfg, search=cfg["search"] and "search" in bound["skills"])
    auto = automatic(run)
    permit = cfg and ((cfg["search"] and "web.search" in grants and not auto) if search else
                      ("links.read" in grants and (not auto or cfg["auto"])))
    if not permit:
        raise Rejected("access_changed")
    if cfg["browser"] and not can_render(db, run, grants, cfg):
        cfg = dict(cfg, browser=0)
    return cfg, grants


def require_render(app, run):
    """Recheck the live lease and both grants before each browser request and result."""
    from ..persistence.runtime import check_lease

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


def cache_key(public, row, args, wire, route, browser, *, fetch_media=None):
    """Only registered public inputs. A signed or unresolved link never authorizes another event."""
    if not row.get("event") or args.keys() != {"ref"} or public.hosted:
        return ""
    isolated = route and route.profile.share_parameters and (
        route.private_fields(wire) or not route.profile.resource(urlsplit(wire)))
    media = public.fetch_media if fetch_media is None else fetch_media
    return digest("public-3", public.run["policy"],
                  route.binding if isolated else wire, getattr(public.turn.web, "cache_identity", ()),
                  media, public.access.clip, public.inspect_clip)


def cached(db, run, key, now):
    return db.execute(
        "SELECT c.* FROM share_cache c JOIN events e ON c.s=e.s AND c.event=e.key "
        "WHERE c.s=? AND c.cache_key=? AND c.expires>? AND c.created<=? AND NOT e.excluded "
        "AND e.seq>coalesce((SELECT through_seq FROM conversation_resets WHERE s=e.s AND actor=?),0) "
        "AND (e.actor=? OR ?) LIMIT 1",
        (run["s"], key, now, now, run["actor"], run["actor"], int("history.read" in capabilities(db, run["s"], run["actor"]))),
    ).fetchone()


def lookup(public, key, ref, *, fallback_key=""):
    """Rebind authorized bytes, never a previous answer, token or delivery decision."""
    turn, run, space = public.turn, public.run, public.workspace
    with turn.store.read() as db:
        check_lease(db, run, now := turn.clock())
        used_key, hit = key, cached(db, run, key, now)
        if not hit and fallback_key and not public.fetch_media:
            used_key, hit = fallback_key, cached(db, run, fallback_key, now)
        if not hit:
            return None
        rows = db.execute(
            "SELECT a.*,p.kind FROM share_payloads p LEFT JOIN artifacts a "
            "ON a.s=p.s AND a.original=p.asset AND a.preview=p.preview "
            "WHERE p.s=? AND p.cache_key=? ORDER BY p.part", (run["s"], used_key)).fetchall() if public.fetch_media else []
    if rows and not space.access.matches(rows):
        return None
    try:
        for row in rows:
            if not row["id"] or row["expires"] <= now:
                return None
            artifacts.verified(turn.store.root, row)
            assets.load_image(turn.store.root, row["preview"])
    except (Rejected, OSError, ValueError):
        return None
    issued = []
    with turn.store.write() as db:
        check_lease(db, run, now := turn.clock())
        current = cached(db, run, used_key, now)
        if not current or tuple(hit) != tuple(current):
            return None
        try:
            verified = [artifacts.lookup(db, run, now, asset=row["id"]) for row in rows]
        except Rejected:
            return None
        if rows and db.execute("SELECT 1 FROM media_reads WHERE s=? AND run=?", space.key[:2]).fetchone():
            return None
        for row in verified:
            video = row["mime"] == "video/mp4"
            space.access.authorize(db, video)
            db.execute("INSERT INTO media_reads VALUES(?,?,?,?)",
                       (*space.key[:2], "video:" + row["id"] if video else row["id"], row["size"]))
            handle = row["handle"] or artifacts.issue(db, run, row["id"])
            item = {"ref": ref, "ordinal": row["ordinal"], "asset_id": handle}
            if video:
                item.update(kind="video", mime=row["mime"], coverage="sampled_frames")
            elif row["source"].startswith("static:"):
                item.update(converted=True, coverage="static_frame", mime=row["mime"])
            issued.append(item)
        trace(db, *space.key[:2], "share", "media_cache_hit" if rows else "cache_hit", now)
    channel = hit["channel"]
    page = Page("partial" if channel.startswith("partial:") else "ok", hit["url"], hit["title"],
                hit["body"], channel.removeprefix("partial:"))
    return page, issued


def remember(public, key, source, page, reply):
    turn, run = public.turn, public.run
    with turn.store.write() as db:
        check_lease(db, run, now := turn.clock())
        s = run["s"]
        url = getattr(turn.web, "redact", citation)(page.url)
        if redact(url) != url:
            return
        save(db, s, key, source, page, now, url)
        for i, h in enumerate(reply.get("asset_ids", ())):
            row = public.workspace.checked(db, now, h)
            kind = "video" if row["mime"] == "video/mp4" else "image"
            db.execute("INSERT INTO share_payloads VALUES(?,?,?,?,?,?,?)",
                       (s, key, i, kind, row["original"], row["preview"], page.status))


def save(db, s, key, source, page, now, url):
    channel = "partial:" + page.channel if page.status == "partial" else page.channel
    db.execute("DELETE FROM share_cache WHERE s=? AND expires<=?", (s, now))
    db.execute(
        "INSERT OR REPLACE INTO share_cache VALUES(?,?,?,?,?,?,?,?,?,?)",
        (s, key, source["event"], source["ordinal"], url, clean(redact(page.title)), clean(redact(page.text), None), channel, now, now+TTL),
    )
    db.execute(
        "DELETE FROM share_cache WHERE s=? AND cache_key IN "
        "(SELECT cache_key FROM share_cache WHERE s=? ORDER BY created DESC,rowid DESC LIMIT -1 OFFSET ?)",
        (s, s, MAX_PAGES),
    )
