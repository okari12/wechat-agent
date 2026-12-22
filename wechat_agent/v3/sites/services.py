"""Credentialed reads have fixed origins. Article links, raw search results and CDNs never receive these keys."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import ClassVar
from urllib.parse import urlsplit

import httpx

from ..activity import diagnostics
from ..context.excerpts import article as article_text
from ..contracts import MAX_SHARE_IMAGES, Rejected
from ..web.external import Result
from ..web.http import Unsafe, public_url, trace_event_only
from ..web.reader import Page
from . import twitterapi
from .local import Amagi, SearXNG


def _wait(raw):
    try:
        seconds = int(raw) if raw.isdecimal() else parsedate_to_datetime(raw).timestamp() - time.time()
        return min(86400000, max(0, int(seconds * 1000)))
    except (ValueError, TypeError, OSError, OverflowError):
        return 0


class Service:
    def _headers(self):
        return {"Authorization": "Bearer " + self._token}

    def __init__(self, token, *, daily, per_scope, transport=None):
        if (
            not isinstance(token, str)
            or not token.strip()
            or not token.isascii()
            or not token.isprintable()
            or type(daily) is not int
            or type(per_scope) is not int
            or not 1 <= per_scope <= daily <= 100_000
        ):
            raise ValueError("invalid_public_service")
        self._token = token
        self._transport = transport
        self.daily = daily
        self.per_scope = per_scope

    def _read(self, path, timeout, parse, *, params=None, payload=None):
        url = self.origin + path
        headers = self._headers()
        end = time.monotonic() + timeout
        try:
            with (
                httpx.Client(
                    transport=self._transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=httpx.Timeout(timeout, connect=min(4, timeout)),
                ) as client,
                client.stream(
                    "POST" if payload is not None else "GET",
                    url,
                    params=params,
                    json=payload,
                    headers=headers,
                    extensions={"trace": trace_event_only},
                ) as r,
            ):
                if r.status_code in (401, 403):
                    return Result("permission_denied")
                if r.status_code != 200:
                    return Result(
                        diagnostics.transport(r.status_code), retry_ms=_wait(r.headers.get("retry-after", ""))
                    )
                raw = bytearray()
                for chunk in r.iter_bytes(chunk_size=65536):
                    if len(raw) + len(chunk) > 2 << 20 or time.monotonic() >= end:
                        return Result("result_unknown")
                    raw.extend(chunk)
            body = json.loads(raw)
            if not isinstance(body, dict) or self._token in json.dumps(body, ensure_ascii=False):
                return Result("result_unknown")
            return parse(body)
        except (httpx.ConnectTimeout, httpx.ConnectError):
            return Result("connection_error")
        except (httpx.HTTPError, OSError, TypeError, ValueError, AttributeError, KeyError, RecursionError):
            return Result("result_unknown")


class Tavily(Service):
    name = "tavily"
    origin = "https://api.tavily.com"

    def search_key(self, query, *, media):
        return ("images:" if media else "web:") + query

    def search(self, query, token, timeout, *, media=False):
        if token:
            return Result("invalid_arguments")

        def parse(data):
            pages = []
            for hit in (data.get("results") or [])[:5]:
                if not isinstance(hit, dict):
                    continue
                title, text = hit.get("title"), hit.get("content")
                if not isinstance(title, str) or not isinstance(text, str) or not text.strip():
                    continue
                try:
                    pages.append(Page("ok", public_url(hit.get("url")), title[:160], text[:500], self.name))
                except Unsafe:
                    continue
            # Images are an independent result set, never illustrations attributed to hit 1.
            images = []
            if media and isinstance(data.get("images"), list):
                for image in data["images"][:MAX_SHARE_IMAGES * 2]:
                    try:
                        url = public_url(image.get("url") if isinstance(image, dict) else image)
                    except Unsafe:
                        continue
                    if url not in images:
                        images.append(url)
                    if len(images) == MAX_SHARE_IMAGES:
                        break
            return Result("ok" if pages or images else "empty_result", tuple(pages), images=tuple(images))

        return self._read(
            "/search",
            min(10, timeout),
            parse,
            payload={
                "query": query,
                "search_depth": "basic",
                "max_results": 5,
                "include_answer": False,
                "include_raw_content": False,
                "include_images": media,
                "auto_parameters": False,
            },
        )


@dataclass(frozen=True)
class Route:
    operation: str
    value: str


def route(url):
    host = urlsplit(url)
    if host.hostname not in (
        "x.com",
        "twitter.com",
        "www.x.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "mobile.x.com",
    ):
        return None
    path = host.path.rstrip("/")
    post = re.fullmatch(
        r"/(?:[A-Za-z0-9_]{1,15}|i/web)/status/([0-9]{1,20})(?:/(?:photo|video)/[1-4])?", path
    )
    if post:
        return Route("post", post[1])
    user = re.fullmatch(r"/([A-Za-z0-9_]{1,15})(?:/media)?", path)
    if user and user[1].lower() not in (
        "i",
        "search",
        "explore",
        "home",
        "settings",
        "login",
        "intent",
        "messages",
    ):
        return Route("timeline", user[1].lower())
    return None


def account_url(handle):
    if not isinstance(handle, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
        raise ValueError("invalid_account")
    return "https://x.com/" + handle


def _photo(url):
    u = urlsplit(public_url(url))
    if (
        u.scheme == "https"
        and u.hostname == "pbs.twimg.com"
        and re.fullmatch(r"/media/[A-Za-z0-9_-]{4,95}\.(?:jpe?g|png|webp)", u.path, re.IGNORECASE)
    ):
        return "https://pbs.twimg.com" + u.path + "?name=orig"
    return ""


def _status(row, users, media, *, owner):
    post = row["id"]
    author = row["author_id"]
    user = users.get(author)
    if (
        not user
        or not isinstance(post, str)
        or not re.fullmatch(r"\d{1,20}", post)
        or (owner and owner != author)
        or user.get("protected") is not False
    ):
        return None
    author_url = account_url(user["username"])
    url = author_url + "/status/" + post
    article, note = row.get("article") or {}, row.get("note_tweet") or {}
    title = article.get("title") or row.get("article_title") or user["username"]
    long_text = article.get("plain_text") or note.get("text")
    text = long_text or row.get("text", "")
    images, positions = [], []
    slots = (row.get("attachments") or {}).get("media_keys", [])[:4]
    for position, key in enumerate(slots, 1):
        item = media.get(key)
        if item and item.get("type") == "photo":
            try:
                if image := _photo(item.get("url", "")):
                    images.append(image)
                    positions.append(position)
            except (ValueError, TypeError):
                continue
    if not (text or images):
        return None
    text, shortened = article_text(text)
    status = "partial" if shortened or (article and not long_text) else "ok"
    return Page(
        status,
        url,
        title[:180],
        text,
        "x_api",
        images=tuple(images),
        image_ordinals=tuple(positions),
        image_slots=len(slots),
    )


def _posts(data, owner="", post=""):
    included = data.get("includes", {})
    users = {r["id"]: r for r in included.get("users", [])}
    media = {r["media_key"]: r for r in included.get("media", [])}
    rows = data.get("data") or []
    if isinstance(rows, dict):
        rows = [rows]
    seen, pages = set(), []
    for row in rows[:10]:
        if post and row.get("id") != post:
            continue
        try:
            item = _status(row, users, media, owner=owner)
        except (TypeError, KeyError, AttributeError, ValueError):
            continue
        if item and item.url not in seen:
            pages.append(item)
            seen.add(item.url)
    token = (data.get("meta") or {}).get("next_token", "")
    error = "access_wall" if rows or data.get("errors") else "empty_result"
    return Result("ok" if pages else error, tuple(pages), token if pages else "", owner, primary=True)


class XPublic(Service):
    name = "x_api"
    origin = "https://api.x.com"

    def search_key(self, query, *, media):
        return query + (" has:images" if media else "") + " -is:retweet"

    fields: ClassVar[dict[str, str]] = {
        "tweet.fields": "author_id,created_at,attachments,note_tweet,article,possibly_sensitive",
        "expansions": "author_id,attachments.media_keys",
        "user.fields": "username,protected",
        "media.fields": "type,url,width,height",
    }

    def post(self, post, timeout):
        if not re.fullmatch(r"\d{1,20}", post):
            return Result("invalid_arguments")
        return self._read(
            "/2/tweets/" + post, timeout, lambda data: _posts(data, post=post), params=self.fields
        )

    def lookup(self, handle, timeout):
        account_url(handle)

        def parse(data):
            user = data["data"]
            if (
                user["username"].casefold() != handle.casefold()
                or user.get("protected") is not False
                or not re.fullmatch(r"\d{1,20}", user["id"])
            ):
                return Result("access_wall")
            return Result("ok", target=user["id"])

        return self._read(
            "/2/users/by/username/" + handle, timeout, parse, params={"user.fields": "username,protected"}
        )

    def timeline(self, owner, token, timeout):
        if not re.fullmatch(r"\d{1,20}", owner):
            return Result("invalid_arguments")
        params = dict(self.fields, max_results=10, exclude="retweets,replies")
        if token:
            params["pagination_token"] = token
        return self._read(
            "/2/users/" + owner + "/tweets", timeout, lambda data: _posts(data, owner=owner), params=params
        )

    def search(self, query, token, timeout, *, media=False):
        params = dict(self.fields, max_results=10, query=self.search_key(query, media=media))
        if token:
            params["next_token"] = token
        return self._read("/2/tweets/search/recent", timeout, _posts, params=params)


class TwitterApiIO(Service):
    """Opt-in legacy protocol. The provider is never selected as an automatic fallback."""

    name = "twitterapi_io"
    origin = "https://api.twitterapi.io"

    def _headers(self):
        return {"X-API-Key": self._token}

    def post(self, post, timeout):
        if not twitterapi.valid_id(post):
            return Result("invalid_arguments")
        return self._read("/twitter/tweets", timeout, lambda obj: twitterapi.posts(obj, _photo, post=post),
                          params={"tweet_ids": post})

    def article(self, post, timeout):
        if not twitterapi.valid_id(post):
            return Result("invalid_arguments")
        return self._read("/twitter/article", timeout, lambda obj: twitterapi.article(obj, post),
                          params={"tweet_id": post})

    def lookup(self, handle, timeout):
        account_url(handle)
        return self._read("/twitter/user/info", timeout, lambda obj: twitterapi.lookup(obj, handle),
                          params={"userName": handle})

    def timeline(self, owner, token, timeout):
        if not twitterapi.valid_id(owner):
            return Result("invalid_arguments")
        params = {"userId": owner, "includeReplies": "false"}
        if token:
            params["cursor"] = token
        return self._read("/twitter/user/last_tweets", timeout,
                          lambda obj: twitterapi.posts(obj, _photo, owner=owner), params=params)

    def search_key(self, query, *, media):
        return query + (" filter:media" if media else "")

    def search(self, query, token, timeout, *, media=False):
        params = {"query": self.search_key(query, media=media), "queryType": "Latest"}
        if token:
            params["cursor"] = token
        return self._read("/twitter/tweet/advanced_search", timeout,
                          lambda obj: twitterapi.posts(obj, _photo), params=params)


@dataclass(frozen=True)
class Sources:
    x: XPublic | TwitterApiIO | None = None
    tavily: Tavily | None = None
    recognizer: object | None = None
    searxng: SearXNG | None = None
    amagi: Amagi | None = None

    @classmethod
    def configured(cls, names, daily, per_scope, *, recognizer=None):
        searxng = os.environ.get("WECHAT_V3_SEARXNG_URL")
        amagi = os.environ.get("WECHAT_V3_AMAGI_URL")
        if ("searxng" in names and not searxng or not set(names) <= {"x", "tavily", "twitterapi_io", "searxng"} or len(set(names)) != len(names)
                or {"x", "twitterapi_io"} <= set(names)):
            raise ValueError("invalid_public_service")
        options = {"daily": daily, "per_scope": per_scope}
        x = XPublic(os.environ.get("WECHAT_V3_X_BEARER", ""), **options) if "x" in names else None
        if "twitterapi_io" in names:
            x = TwitterApiIO(os.environ.get("TWITTERAPI_IO_KEY", ""), **options)
        return cls(
            x,
            Tavily(os.environ.get("TAVILY_API_KEY", ""), **options) if "tavily" in names else None,
            recognizer,
            SearXNG(searxng, **options) if searxng else None,
            Amagi(amagi, **options) if amagi else None,
        )

    def plan(self, text):
        """Default channel when the model omits scope. Public terms are chosen by the model."""
        if excludes_x(text):
            return "web"
        explicit = re.search(r"(?<![a-z0-9_])(?:X|Twitter|推特)(?![a-z0-9_])", text, re.IGNORECASE)
        if explicit:
            return "x"
        return "web"

    def channels(self, scope):
        if scope == "x":
            return self.x
        return self.searxng or self.tavily

    def web_access(self, text):
        """Only explicit channel exclusions and user-ordered fallback constrain the second source."""
        if re.search(
            r"(?:只|仅)(?:用|限|搜|查|在)?\s*(?:X\b|Twitter|推特)|(?:不要|不许|禁止|别用).{0,5}(?:网页|全网|web)",
            text,
            re.IGNORECASE | re.ASCII,
        ):
            return "denied"
        if re.search(
            r"(?:失败|不行|没结果|搜不到|查不到|超时|限流|报错).{0,12}(?:网页|全网|网络|web)",
            text,
            re.IGNORECASE,
        ):
            return "fallback"
        return "allowed"

    def identify(self, url, request):
        if excludes_x(request) and is_x(url):
            raise Rejected("missing_authorization")
        action = route(url) if self.x else None
        if isinstance(self.x, TwitterApiIO) and (ident := twitterapi.article_id(url)):
            return Route("article", ident)
        return action

    def read_port(self, action):
        return self.x

    @property
    def identity(self):
        paid = tuple((p.name, p.daily, p.per_scope) for p in (self.x, self.tavily) if p)
        return paid + tuple((p.name, p.daily, p.per_scope, p.identity) for p in (self.searxng, self.amagi) if p)


def is_x(url):
    host = (urlsplit(url).hostname or "").rstrip(".").lower()
    return any(host == h or host.endswith("." + h) for h in ("x.com", "twitter.com", "twimg.com", "t.co"))


def excludes_x(text):
    return bool(
        re.search(
            r"(?:别|勿|不|禁止|无需|排除|避开|除了?|不要|不可|不用|不能|不许|不需要|不能用|"
            r"(?:do not|don't|never|except|exclude|without|no)\b)[^，,。；;！!？?\n]{0,16}?"
            r"(?<![a-z0-9_])(?:X|Twitter|推特)(?![a-z0-9_])|"
            r"(?<![a-z0-9_])(?:X|Twitter|推特)(?![a-z0-9_])\s*(?:不要|除外|禁用|不允许|不准|别用|不可用)",
            text,
            re.IGNORECASE,
        )
    )
