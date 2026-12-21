"""Host-created, single-resource HTTP permissions. No tool argument can select a trust level."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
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
        # The wire value belongs to this event alone. Check credentials separately;
        # arbitrary opaque digits are neither user prose nor a search term.
        rest.append("share-field=opaque")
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
        if self.origin == "user_shared" and self.binding:
            return _parts(url, self.profile)[0]
        if self.origin != "model_generated":
            raise Unsafe("egress_denied")
        return url

    def follow(self, url):
        src, dst = urlsplit(self.initial), urlsplit(url)
        if not matches(dst.hostname, self.hosts):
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
        return replace(self, initial=target(url))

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
    private: frozenset[str] = frozenset()

    def request(self, page, url):
        if self.page != page or not url or url not in self.resources:
            raise Unsafe("egress_denied")
        address = public_url(url)
        if not matches(urlsplit(address).hostname, self.hosts):
            raise Unsafe("egress_denied")
        return MediaRequest(self, (address,))


@dataclass(frozen=True, repr=False)
class MediaRequest:
    """Only a page parser can supply a media scope. Never reuse the page's headers or credentials."""
    scope: MediaScope
    hops: tuple[str, ...] = field(repr=False)
    origin = "site_media"
    profile = RequestProfile()

    @property
    def initial(self):
        return self.hops[-1]

    def screen(self, url):
        if not self.hops or url != self.initial or self.hops[0] not in self.scope.resources:
            raise Unsafe("egress_denied")
        previous = None
        for hop in self.hops:
            dst = urlsplit(public_url(hop))
            # An ISP edge may serve the same object, never authorize a different one.
            if not matches(dst.hostname, self.scope.hosts) and (
                not previous or previous.path == "/" or previous.path != dst.path
            ):
                raise Unsafe("egress_denied")
            previous = dst
        return url

    def follow(self, url):
        nxt = replace(self, hops=self.hops + (public_url(url),))
        nxt.screen(nxt.initial)
        return nxt
