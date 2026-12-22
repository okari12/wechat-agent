"""Revision-local public addresses. A copied URL never inherits a registered share's authority."""

from urllib.parse import parse_qsl, urlsplit

from ..context.excerpts import clean
from ..contracts import Rejected
from ..policy.egress import redact
from ..sites import profiles
from ..sites.content import challenge_url
from .http import Unsafe, login_url

MAX_LINKS = 24
MAX_SOURCES = 128


def register(public, url, title):
    for ref, row in public.sources.items():
        if ref.startswith("hit") and row["url"] == url:
            return ref
    if len(public.sources) >= MAX_SOURCES:
        raise Rejected("budget_exhausted")
    ref = f"hit{1 + sum(k.startswith('hit') for k in public.sources)}"
    public.sources[ref] = {"url": url, "title": title}
    return ref


def _auto_hosts(public):
    hosts = set()
    for row in public.sources.values():
        if row.get("origin") == "direct":
            host = urlsplit(row["url"]).hostname
            if host:
                hosts.add(host.lower())
    return hosts


def followable(public):
    # Navigation needs reading authority and a request permitting new public sources.
    return bool(public.can_fetch and public.egress.search and not public.site.unresolved and not public.hosted)


def checked(public, value):
    if not followable(public):
        raise Unsafe("egress_denied")
    url = public.egress.open(value)
    if public.auto:
        host = (urlsplit(url).hostname or "").lower()
        if not host or host not in _auto_hosts(public):
            raise Unsafe("outside_requested_site")
    if public.photo and profiles.candidate(url):
        raise Unsafe("egress_denied")
    if public.site.host and not public.site.accepts(url):
        raise Unsafe("outside_requested_site")
    return url


def resolve_target(public, value):
    if public.can_fetch and isinstance(value, str):
        if value in public.sources:
            return value
        if any(r.get("origin") == "quote" for r in public.sources.values()):
            raise Rejected("invalid_arguments", field="target")
        try:
            return register(public, checked(public, value), "")
        except Unsafe:
            pass
    raise Rejected("invalid_arguments", field="target")


def link_target(public, value):
    try:
        url = checked(public, value)
    except Unsafe:
        return ""
    if challenge_url(url) or login_url(url) or len(url) > 768 or len(public.sources) >= MAX_SOURCES:
        return ""
    if any(k.casefold() in {"sig", "sign", "signature", "ticket", "code", "sessionid"}
           for k, _ in parse_qsl(urlsplit(url).query)):
        return ""
    return url


def page_links(public, page):
    if public.auto:
        return []
    items = []
    for name, raw in page.links:
        if not (url := link_target(public, raw)):
            continue
        label = clean(redact(name), 72)
        if not label:
            continue
        items.append({"label": label, "ref": register(public, url, label), "host": urlsplit(url).hostname})
        if len(items) >= MAX_LINKS:
            break
    return items
