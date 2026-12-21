"""Host-created, single-resource HTTP permissions. No tool argument can select a trust level."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from string import hexdigits
from urllib.parse import unquote, unquote_plus, urlsplit

from ..public_http import Unsafe, public_url, target

MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)


def matches(host, allowed):
    return any(
        host.endswith(h[1:]) if h.startswith("*.") else host == h for h in allowed
    )


@dataclass(frozen=True)
class RequestProfile:
    user_agent: str = ""
    share_parameters: tuple[str, ...] = ()
    # A recognized resource has a canonical path and a DLP projection for its public identifier.
    resource: Callable | None = None
    redirect: Callable | None = None

    def __post_init__(self):
        if self.user_agent not in ("", MOBILE) or not isinstance(
            self.share_parameters, tuple
        ):
            raise ValueError("invalid_request_profile")
        if self.share_parameters and not self.resource:
            raise ValueError("missing_resource_check")


def _media_path(path):
    """Mask only a verified media object stem on a page-selected CDN, never a directory or query."""
    directory, _, name = path.rpartition("/")
    base, _, ext = name.rpartition(".")
    stem, sep, suffix = base.partition("_")
    if (
        ext.lower() in ("mp4", "jpg", "jpeg", "webp", "png")
        and 32 <= len(stem) <= 34
        and not stem.isdecimal()
        and all(c in hexdigits for c in stem)
        and (not sep or suffix.isascii() and suffix.isdecimal() and len(suffix) <= 5)
    ):
        return f"{directory}/object{sep}{suffix}.{ext}"
    parts = base.split("-")
    if (
        ext.lower() == "mp4"
        and len(parts) == 3
        and all(p.isascii() and p.isdecimal() for p in parts)
        and 6 <= len(parts[0]) <= 15
        and 1 <= len(parts[1]) <= 4
        and 1 <= len(parts[2]) <= 4
    ):
        return f"{directory}/object-{parts[1]}-{parts[2]}.{ext}"
    return path


def _parts(url, profile):
    """Keep signed fields byte-for-byte on the wire. Reject duplicates, composite and nested values."""
    parsed = urlsplit(url)
    path = profile.resource(parsed) if profile.resource else ""
    seen, rest, secrets = set(), [], []
    for pair in parsed.query.split("&"):
        key, _, value = pair.partition("=")
        name = unquote_plus(key).casefold()
        if name not in profile.share_parameters:
            rest.append(pair)
            continue
        token = unquote(value)
        if (
            name in seen
            or key != name
            or not path
            or parsed.scheme != "https"
            or not 1 <= len(token) <= 768
            or not token.isascii()
            or not all(c.isalnum() or c in "_-.~+=" for c in token)
        ):
            raise Unsafe("egress_denied")
        seen.add(name)
        secrets.extend((token, value))
        if token.rstrip("="):
            secrets.append(token.rstrip("="))
        # Retain the actual value for the normal credential and private-data checks.
        rest.append("share-field=" + value)
    return parsed._replace(
        path=path or parsed.path, query="&".join(rest)
    ).geturl(), secrets


@dataclass(frozen=True, repr=False)
class Request:
    origin: str
    initial: str
    hosts: tuple[str, ...]
    profile: RequestProfile = RequestProfile()
    binding: tuple = ()

    def screen(self, url):
        if target(url) != self.initial:
            raise Unsafe("egress_denied")
        parsed = urlsplit(url)
        if not matches(parsed.hostname, self.hosts):
            raise Unsafe("egress_denied")
        if self.origin == "site_media":
            path = self.profile.resource(parsed) if self.profile.resource else ""
            query = "&".join(
                (k + "=cdn" if k in {"oi", "b", "sign", "csig", "upsig", "trid", "deadline", "V", "l", "feature_id", "x-expires", "ts"}
                 and v.isascii() and all(c.isalnum() or c in "._-~" for c in v) else item)
                for item in parsed.query.split("&")
                for k, _, v in (item.partition("="),)
            ) if parsed.query else ""
            return parsed._replace(path=path or _media_path(parsed.path), query=query).geturl()
        if self.origin == "user_shared":
            return _parts(url, self.profile)[0]
        return url

    def follow(self, url):
        src, dst = urlsplit(self.initial), urlsplit(url)
        hosts = self.hosts
        if not matches(dst.hostname, hosts):
            if self.origin == "site_media" and dst.path and dst.path == src.path:
                hosts = (dst.hostname,)
            else:
                raise Unsafe("egress_denied")
        # A short link may resolve once. A resolved post must retain its original identity.
        if (
            self.origin == "user_shared"
            and self.profile.resource
            and self.profile.resource(src)
            and (
                not self.profile.resource(dst)
                or src.path.rstrip("/").split("/")[-1]
                != dst.path.rstrip("/").split("/")[-1]
                or self.private_fields(self.initial)
                and src.hostname != dst.hostname
            )
        ):
            raise Unsafe("egress_denied")
        if self.profile.redirect:
            url = self.profile.redirect(self.initial, url)
        return replace(self, initial=target(url), hosts=hosts)

    def private_fields(self, url):
        return (
            set(_parts(url, self.profile)[1]) if self.origin == "user_shared" else set()
        )


@dataclass(frozen=True, repr=False)
class MediaScope:
    """An extractor may delegate only its own, exact set of observed links."""

    page: str
    hosts: tuple[str, ...]
    resources: tuple[str, ...] = field(repr=False)
    profile: RequestProfile = RequestProfile()

    def request(self, page, url):
        if self.page != page or not url or url not in self.resources:
            raise Unsafe("egress_denied")
        return Request(
            "site_media", target(public_url(url)), self.hosts, self.profile, (page,)
        )
