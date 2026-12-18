"""Resolve identity before reading, caching or selecting the parser for a shared URL."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from wechat_agent.core.links import ShareCard, extract_urls, message_urls
from wechat_agent.core.preprocess import preprocess_inbound
from wechat_agent.tools.public_share import public_target


_X_RESERVED_PATHS = frozenset({
    "home", "explore", "notifications", "messages", "i", "search", "settings",
    "compose", "login", "signup", "tos", "privacy", "intent", "hashtag", "share",
})


def host_matches(host: str, *roots: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == root or host.endswith("." + root) for root in roots)


def _platform(host):
    if host_matches(host, "x.com", "twitter.com"):
        return "x"
    if host_matches(host, "xiaohongshu.com", "xhslink.com", "rednote.com"):
        return "xiaohongshu"
    if host_matches(host, "bilibili.com", "b23.tv"):
        return "bilibili"
    return "web"


@dataclass(frozen=True)
class Target:
    url: str
    identity: str
    platform: str
    public_page: str
    cache_key: str
    volatile: bool
    episode: int = 1

    def ttl(self, seconds: float):
        return min(300.0, seconds) if self.volatile else seconds

    @classmethod
    def parse(cls, raw: str) -> Target | None:
        url = (raw or "").strip()
        if not url or re.search(r"[\s\\\x00-\x1f]", url):
            return None
        try:
            parts = urlsplit(url)
            port = parts.port
            host = parts.hostname or ""
        except ValueError:
            return None
        if not host or parts.scheme not in ("http", "https") or parts.username is not None or port == 0:
            return None
        public = public_target(url)
        platform = _platform(host) if port is None else "web"
        authority = f"[{host}]" if ":" in host else host
        if port:
            authority += f":{port}"
        # Unknown sites may use short parameter names, blank values, order and even
        # repeated keys as part of the content address. Keep their full query intact.
        identity = public or urlunsplit((parts.scheme, authority, parts.path, parts.query, ""))
        query = parse_qsl(parts.query, keep_blank_values=True)
        episode = 1
        if platform == "x":
            m = re.search(r"/status/(\d+)(?:/|$)", parts.path)
            if m:
                identity = f"x:{m[1]}"
            else:
                ma = re.search(r"/i/article/(\d+)(?:/|$)", parts.path)
                if ma:
                    identity = f"x_article:{ma[1]}"
                elif parts.path.rstrip("/") == "/search":
                    q_val = next((v.strip() for k, v in query if k == "q" and v.strip()), "")
                    f_val = next((v.strip().lower() for k, v in query if k == "f" and v.strip()), "")
                    if q_val:
                        digest = hashlib.sha256(f"{q_val}\0{f_val}".encode("utf-8")).hexdigest()[:12]
                        identity = f"x_search:{digest}"
                else:
                    mu = re.fullmatch(r"/([A-Za-z0-9_]{1,30})(?:/(?:media|with_replies|highlights))?/?", parts.path or "")
                    if mu and mu[1].lower() not in _X_RESERVED_PATHS:
                        identity = f"x_user:{mu[1].lower()}"
        elif platform == "bilibili" and host_matches(host, "bilibili.com"):
            m = re.fullmatch(r"/(?:video/)?(BV[0-9A-Za-z]{10})/?", parts.path)
            if m:
                pages = [v for k, v in query if k == "p"]
                if pages:
                    if len(pages) != 1 or not re.fullmatch(r"[1-9][0-9]{0,4}", pages[0]):
                        return None
                    episode = int(pages[0])
                identity = f"bili:{m[1]}" + (f":p{episode}" if episode != 1 else "")
        elif platform == "xiaohongshu" and host_matches(host, "xiaohongshu.com", "rednote.com"):
            m = re.search(r"/(?:item|explore)/([0-9a-fA-F]{16,32})(?:/|$)", parts.path)
            if m:
                identity = f"xhs:{m[1].lower()}"
        # The public renderer receives only the recognized ID. For regular fetches
        # signed/share-specific URLs stay local to the request.
        shared = public or (not parts.fragment and all(
            k.lower().startswith("utm_") or k.lower() in ("spm", "vd_source")
            or (platform == "x" and k.lower() in ("s", "t", "a", "ref_src", "ref_url", "mx"))
            or (identity.startswith("x_search:") and k.lower() in ("q", "f", "src"))
            or (platform == "bilibili" and k == "p" and v.isdigit()) for k, v in query
        ))
        volatile = bool(
            public or host_matches(host, "t.cn", "xhslink.com") or identity.startswith(("x_user:", "x_search:"))
        )
        return cls(url, identity, platform, public, identity if shared else "", volatile, episode)


def canonicalize_social_url(url: str) -> str:
    target = Target.parse(url)
    return target.identity if target else ""


@dataclass(frozen=True)
class Source:
    url: str
    card: ShareCard | None = None


def _sources(conn, row, scope_id, account_id):
    if row["msg_type"] == "card":
        raw = conn.execute(
            "SELECT raw_msg_type,raw_payload FROM inbound_events WHERE scope_id=? AND account_id=? AND event_id=?",
            (scope_id, account_id, row["event_id"]),
        ).fetchone()
        if raw and raw["raw_payload"]:
            parsed = preprocess_inbound(raw_msg_type=raw["raw_msg_type"], raw_payload=raw["raw_payload"],
                                        fallback_text="", has_media=False)
            return [Source(url, parsed.card) for url in message_urls("", "card", parsed.card)]
        # Only old normalized rows without a raw event may fall back to their one plain URL.
        if raw or conn.execute("SELECT 1 FROM inbound_events WHERE event_id=?", (row["event_id"],)).fetchone():
            return []
    return [Source(url) for url in extract_urls(row["content"])]


def _one(items):
    distinct = {}
    for item in items:
        if not (key := canonicalize_social_url(item.url)):
            return None
        distinct.setdefault(key, item)
    return next(iter(distinct.values())) if len(distinct) == 1 else None


def resolve_source(ctx) -> Source | None:
    """Current message, its explicit quote, or one unambiguous recent post in this account."""
    return source_for_event(ctx.db, ctx.scope.scope_id, getattr(ctx, "event_id", ""))


def source_for_event(db, scope_id: str, event_id: str) -> Source | None:
    if not event_id:
        return None
    with db.read() as conn:
        row = conn.execute(
            "SELECT id,event_id,account_id,content,msg_type,refer_event_id,refer_svrid,refer_summary,created_at "
            "FROM normalized_messages WHERE event_id=? AND scope_id=?", (event_id, scope_id)
        ).fetchone()
        if not row:
            return None
        account = row["account_id"]
        direct = _sources(conn, row, scope_id, account)
        if direct or row["msg_type"] == "card":
            return _one(direct)

        bounds = (scope_id, account, row["id"])
        before = "FROM normalized_messages WHERE scope_id=? AND account_id=? AND id<? "
        ref = row["refer_event_id"]
        if ref or row["refer_svrid"] or row["refer_summary"] or row["msg_type"] == "quote":
            if not ref:
                quoted = "".join(row["refer_summary"].split())
                replies = conn.execute("SELECT event_id,substr(content,1,300) AS excerpt " + before +
                                       "AND (is_bot=1 OR msg_type='card') ORDER BY id DESC LIMIT 80", bounds)
                matches = []
                for reply in replies:
                    body = "".join(reply["excerpt"].split())
                    if body and (quoted == body or quoted.endswith("：" + body)):
                        matches.append(reply["event_id"])
                if len(matches) != 1:
                    return None
                ref = matches[0]
            source = conn.execute("SELECT id,event_id,is_bot,content,msg_type " + before +
                                  "AND event_id=?", (*bounds, ref)).fetchone()
            if source and source["is_bot"] and ref.startswith("bot:"):
                source = conn.execute("SELECT event_id,is_bot,content,msg_type " + before +
                                      "AND event_id=? AND is_bot=0",
                                      (scope_id, account, source["id"], ref[4:])).fetchone()
            if not source or source["is_bot"]:
                return None
            return _one(_sources(conn, source, scope_id, account))

        first_time = None
        recent = conn.execute("SELECT event_id,msg_type,created_at,content " + before +
                              "AND is_bot=0 AND msg_type IN ('text','card') ORDER BY id DESC LIMIT 30", bounds)
        candidates = []
        for message in recent:
            created = message["created_at"]
            if row["created_at"] - created > 1800 or (first_time is not None and first_time - created > 30):
                break
            links = _sources(conn, message, scope_id, account)
            if links:
                first_time = created if first_time is None else first_time
                candidates.extend(links)
        return _one(candidates)


def account_for(ctx) -> str | None:
    if not getattr(ctx, "event_id", ""):
        return ""
    with ctx.db.read() as conn:
        row = conn.execute("SELECT account_id FROM normalized_messages WHERE event_id=? AND scope_id=?",
                           (ctx.event_id, ctx.scope.scope_id)).fetchone()
        return row[0] if row else None


def share_target(ctx) -> str:
    source = resolve_source(ctx)
    return source.url if source else ""
