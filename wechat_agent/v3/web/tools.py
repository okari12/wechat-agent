"""Scoped public I/O. A web_fetch of a local handle never enters this transport."""

from __future__ import annotations

import time
from dataclasses import replace
from functools import partial

from wechat_agent.core.links import extract_urls
from wechat_agent.types import ToolCall

from ..activity import diagnostics
from ..context.excerpts import excerpt
from ..contracts import Rejected, digest
from ..execution.tools import State
from ..hosted.contract import hosted_requested, mandate
from ..hosted.search import Search as HostedSearch
from ..persistence.runtime import check_lease
from ..policy.egress import Site, public_text, unquoted
from ..policy.egress import query as public_query
from ..sites import profiles
from ..sites.content import index_query, public_permalink
from ..sites.services import excludes_x, is_x
from . import evidence as public_evidence
from . import external, interactive
from . import passages as public_passages
from . import screening as share_review
from . import sources as share_sources
from .http import Unsafe
from .media import Collector
from .navigation import resolve_target


class PublicTools:
    def __init__(self, db, turn, run, event, grants, visible, workspace, actions, egress):
        if egress.network and (bind := getattr(turn.web, "for_task", None)):
            turn = replace(turn, web=bind(egress, observe=partial(public_evidence.record_request, turn, run)))
        self.turn, self.run, self.egress = turn, run, egress
        self.workspace, self.sources, self.access = workspace, workspace.sources, workspace.access
        self.media = Collector(turn, run, self.access, workspace, egress)
        self.auto = share_sources.automatic(run)
        self.hosted, self.photo = None, ()
        self.can_fetch = self.must_fetch = self.can_search = self.can_render = self.blocked = False
        self.permalinks, self.retry, self.offsets, self.passages = {}, {}, {}, {}
        self.seen_items, self.passage_seq, self.viewport = set(), 0, {}
        text = unquoted(public_text(request := event["body"]))
        self.routes = external.Routes(turn, run, text)
        self.site = Site()
        if not self.auto and hosted_requested(request):
            if run["job"] or event.get("binding") == "files":
                return
            if not egress.network:
                mandate(request)
            self.hosted = HostedSearch(self, event)
            self.hosted.require(db, actions)
            return
        if not egress.network:
            return
        origin, sources = share_sources.candidates(db, run, [event], grants, combine=True)
        if self.auto and ("shares" not in visible or not turn.web or origin != "direct" or len(sources) != 1 or sources[0]["event"] != run["event"]):
            raise Rejected("missing_authorization")
        direct = set(extract_urls(event.get("link_authority",request)))
        if any(event.get(k) for k in ("projected", "binding", "record")):
            sources = [row for row in sources if origin == "direct" and row["url"] in direct]
        if origin == "recent" and len(sources) != 1:
            sources = ()
        if len(direct) > 2 or direct and not sources:
            raise Rejected("share_ambiguous")
        self.can_fetch = "shares" in visible and bool(turn.web)
        self.can_search = egress.search and "search" in visible and getattr(turn.web, "allow_search", False)
        self.must_fetch = bool(direct or sources and origin != "recent")
        if self.must_fetch:
            actions.require(db, run, "web_fetch")
            if not self.can_fetch:
                raise Rejected("service_unavailable")
        recover = self.can_search and text.strip() and origin == "direct" and getattr(turn.web, "allow_recovery", False)
        for i, row in enumerate(sources if self.can_fetch else (), 1):
            kind = origin if origin != "pair" else "direct" if row["event"] == event["key"] else "quote"
            ref = f"link{i}"
            self.sources[ref] = dict(row, origin=kind)
            if recover and (link := public_permalink(row["url"])) and not (is_x(link) and excludes_x(text)):
                self.permalinks[ref] = link
        self.site = Site.bind(text, self.sources)
        if self.can_fetch and not (self.site.host or self.site.unresolved) and getattr(turn.web, "allow_browser", False):
            self.can_render = share_sources.can_render(db, run, grants, share_sources.settings(db, run["s"]))

    def initial(self):
        """The registered input may seed one ordinary, budgeted read on the share lane."""
        if share_review.screen(self.turn, self.run, text=self.routes.request):
            raise Rejected("policy_denied")
        media = self.access.may_read and not (self.access.denial and self.access.clip_denial)
        return (ToolCall("share", "web_fetch", {"target": "link1", **({"include_media": True} if media else {})}),)

    def hints(self):
        if self.hosted:
            return self.hosted.hints()
        if self.photo and self.can_search and self.routes.ports.recognizer and self.routes.ports.x:
            return {"profile_request": "如需查图中 X 账号，target 填独立读到的唯一账号名。续页用原 ref 与 cursor。不可上传截图。"}
        links = [{"ref": k, "title": excerpt(v["title"], 100) if v.get("origin") != "recent" else "", "origin": v.get("origin", "direct")} for k, v in self.sources.items()]
        return {k: v for k, v in (("links", links), ("same_site_only", self.site.host)) if v}

    def bind_profile(self, images, info):
        # No OCR or network work just because someone mentioned a screenshot.
        if self.can_fetch and not (self.run["job"] or self.sources or self.hosted) and (
                images and info.get("image_count") or info.get("image_gap")):
            self.photo = (images, bool(info.get("missing_images") or info.get("image_gap")))

    def _corroborate(self, target, timeout):
        if not self.photo or target in self.sources or not (handle := profiles.candidate(target)):
            return target, timeout
        if "://" in target:
            try:
                self.egress.open(target)
            except Unsafe:
                raise Rejected("invalid_arguments", field="target") from None
        if not self.can_search or excludes_x(self.routes.request):
            raise Rejected("permission_denied")
        if not self.routes.ports.x:
            raise Rejected("service_unavailable")
        images, missing = self.photo
        if missing:
            raise Rejected("media_unavailable")
        row = self.sources.get("link1")
        if not row:
            end = time.monotonic() + timeout
            account, url = profiles.resolve(self.routes.ports.recognizer, images, timeout)
            if (timeout := end - time.monotonic()) <= 0:
                raise Rejected("budget_exhausted")
            if handle != account:
                raise Rejected("ambiguous_account")
            self.sources["link1"] = {"title": "", "url": url}
        elif handle != profiles.candidate(row["url"]):
            raise Rejected("ambiguous_account")
        return "link1", timeout

    def _check(self, actions, search, profile=False):
        with self.turn.store.read() as db:
            check_lease(db, self.run, self.turn.clock())
            actions.require(db, self.run, "search" if search else "web_fetch")
            cfg, _ = share_sources.access(db, self.run, search=search)
            if profile:
                actions.require(db, self.run, "inspect")
                actions.require(db, self.run, "search")
                share_sources.access(db, self.run, search=True)
            return self.can_render and bool(cfg["browser"])

    def _read(self, args, browser, timeout):
        ref = args["ref"]  # run_one validates targets and the complete argument set before I/O.
        row = self.sources[ref]
        if row["url"].startswith("amagi:"):
            if not row.get("event") or row.get("s") != self.run["s"] or "cursor" in args:
                raise Rejected("invalid_arguments")
            _, site, code = row["url"].split(":", 2)
            public_query(code, withheld=self.egress.withheld)
            end = time.monotonic() + timeout
            result = self.routes.resolve_work(site, code, timeout, command=True)
            timeout = self.timeout = max(0, end - time.monotonic())
            if not result.target or timeout < 1:
                return public_evidence.routed(self, "amagi", result, "", ref=ref)
            row = dict(row, url=result.target)
        route = share_sources.shared_request(self.turn.web, self.run, row)
        wire = self.egress.open(route.initial, route=route) if route else self.egress.open(row["url"])
        url = self.turn.web.redact(wire) if route else wire
        if share_review.screen(self.turn, self.run, url=url, title=row["title"], text=row.get("description", "")):
            return self.deny()
        guard = partial(share_sources.require_render, self.turn, self.run)
        if self.hosted:
            page = self.hosted.read(url, args, timeout)
            if not page.safe_code and page.status == "partial":
                return {
                    "safe_code": "title_only",
                    "attempts": [diagnostics.attempt(page.channel, "title_only")],
                }
        elif ref.startswith("hit") and self.site.host:
            scoped = getattr(self.turn.web, "read_scoped", None)
            if not scoped or not self.site.accepts(url) or self.fetch_media or "cursor" in args:
                return {"safe_code": "search_scope_unavailable"}
            page = scoped(url, host=self.site.host, timeout_s=timeout)
            if not self.site.accepts(page.url):
                return {"safe_code": "search_scope_unavailable"}
        else:
            routed = self.routes.read(url, args, timeout, direct=ref.startswith("link"))
            if routed:
                return public_evidence.routed(self, *routed, ref=ref)
            options = {"guard": guard} if browser else {}
            if self.auto_clip and not self.access.clip_denial and hasattr(self.turn.web, "with_videos"):
                options["video"] = True
            if route:
                options["route"] = route
            key = share_sources.cache_key(self, row, args, wire, route, browser)
            alt = "" if self.fetch_media else share_sources.cache_key(self, row, args, wire, route, browser, fetch_media=True)
            if key and (hit := share_sources.lookup(self, key, ref, fallback_key=alt)):
                page, media = hit
                return public_evidence.collect(self, [(ref, page)], [], search=False, cached=media, visual=bool(media))
            end = time.monotonic() + timeout
            page = self.turn.web.read(wire, browser=browser, media=self.fetch_media, timeout_s=timeout, **options)
            page = self._supplement(page, end, route)
            self.timeout = max(0, end - time.monotonic())
            reply = public_evidence.article(self, ref, url, row, page)
            if key and not page.links and not page.video_gap and not page.truncated and reply["safe_code"] == "ok" and not (reply.get("gaps") or reply.get("preview")):
                share_sources.remember(self, key, row, page, reply)
            return reply
        return public_evidence.article(self, ref, url, row, page)

    def _supplement(self, page, end, route):
        port = self.routes.ports.amagi
        if not port or (left := end - time.monotonic()) < 1:
            return page
        if not (work := port.supplement(page, self.fetch_media, route)):
            return page
        self.egress.open(page.url, route=page.provenance)
        value = self.routes.resolve_work(*work, left, route=route)
        return value.pages[0] if value.pages else page

    def deny(self):
        self.blocked = True
        if self.auto:
            raise Rejected("policy_denied")
        return {"safe_code": "policy_denied"}

    def _search(self, args, timeout):
        if not self.can_search:
            raise Rejected("missing_authorization")
        if self.site.unresolved:
            return {"safe_code": "search_scope_unavailable"}
        if "query" not in args or set(args) - {"query", "cursor", "scope", "include_media"}:
            raise Rejected("invalid_arguments")
        query = self.egress.release(args["query"])
        if self.site.host:
            if self.fetch_media or args.get("scope", "web") != "web":
                return {"safe_code": "search_scope_unavailable"}
            query = "site:" + self.site.host + " " + query
        if share_review.screen(self.turn, self.run, text=query):
            return self.deny()
        end = time.monotonic() + timeout
        routed = self.routes.search(query, args, timeout, media=self.fetch_media)
        self.timeout = max(0, end - time.monotonic())
        if routed:
            return public_evidence.search_results(self, routed, query, args, end)
        return self._index(query, self.timeout)

    def _index(self, query, timeout, *, original=""):
        end = time.monotonic() + timeout
        pages, attempts = self.routes.index(query, timeout)
        self.timeout = max(0, end - time.monotonic())
        if not pages:
            return {"safe_code": attempts[-1]["detail"] if attempts else "empty_result", "attempts": attempts}
        if original:
            pages = [
                replace(p, url=original, images=(), video="")
                for p in pages[:5]
                if public_permalink(p.url) == original
            ]
        return public_evidence.collect(self, [("", page) for page in pages[:5]], attempts, search=True)

    def next_source(self, args, reply):
        """Issue a constrained capability after an actual wall, never for a search hit or a card."""
        ref = args.get("ref")
        wall = reply["safe_code"] in ("access_wall", "login_required")
        if not reply.get("items") and wall and self.can_search:
            reply["hint"] = "原页受限。可以用标题或关键词换其他来源查，说明原页打不开即可。"
        if not isinstance(ref, str) or ref not in self.permalinks or reply.get("items"):
            return
        if wall and "via" not in args:
            self.retry[ref] = "public_permalink"
        elif args.get("via") == "public_permalink" and reply["safe_code"] == "empty_result":
            self.retry[ref] = "public_index"
        elif "via" in args:
            self.retry.pop(ref, None)
        if ref in self.retry:
            reply["same_article"] = {"target": ref, "focus": self.retry[ref]}

    def _same_article(self, actions, args, timeout):
        ref, via = args.get("ref"), args.get("via")
        if (
            not isinstance(ref, str)
            or set(args) != {"ref", "via"}
            or not via
            or self.retry.get(ref) != via
            or ref not in self.permalinks
        ):
            raise Rejected("invalid_arguments")
        self._check(actions, True)
        original = self.egress.open(self.permalinks[ref])
        query = index_query(original, via)
        if not query or share_review.screen(self.turn, self.run, url=original, text=query):
            return self.deny()
        # This route never switches to a paid search provider or passes arbitrary words.
        return self._index(query, timeout, original=original)

    def run_one(self, actions, name, args, timeout):
        search, focus = name == "web_search", args.get("focus", "")
        deliver = (purpose := args.get("purpose")) == "deliver"
        self.include_media = deliver or focus == "video" or args.get("include_media", focus == "images")
        if self.include_media and (not self.access.may_read or self.hosted):
            raise Rejected("invalid_arguments", field="include_media")
        if not search:
            target, timeout = self._corroborate(self.identify(args)["target"], timeout)
            ref = resolve_target(self, target)
            limits = public_passages.bounds(args.get("range"))
            args = {"ref": ref, **({"cursor": args["cursor"]} if args.get("cursor") else {})}
            if ref in self.retry and focus == self.retry[ref]:
                args["via"] = focus
        self.access.clip = focus == "video"
        self.inspect_clip = not search and not self.auto and purpose == "inspect"
        self.album = self.auto or deliver and not focus
        self.auto_clip = not search and self.include_media and focus != "images"
        self.fetch_media = self.include_media and not self.access.denial or self.auto_clip and not self.access.clip_denial
        self.timeout = timeout
        browser = self._check(actions, search, not search and self.photo and ref == "link1")
        try:
            if search:
                return public_evidence.explain(self._search(args, timeout))
            reply = self._same_article(actions, args, timeout) if "via" in args else self._read(args, browser, timeout)
            reply["ref"] = ref
            self.next_source(args, reply)
            if self.access.denial and reply.get("gaps"):
                reply["purpose"] = "deliver" if deliver else "inspect"
            return public_evidence.explain(public_passages.slice_reply(reply, limits, focus))
        except Unsafe as exc:
            code = "egress_denied" if str(exc) in ("egress_denied", "nonpublic") else "invalid_arguments"
            return {"safe_code": code, **({} if search else {"ref": ref})}
        except (TimeoutError, OSError) as exc:
            detail = "read_timeout" if isinstance(exc, TimeoutError) else "connection_error"
            return public_evidence.explain({"safe_code": detail, **({} if search else {"ref": ref}), "attempts": [diagnostics.attempt("search" if search else "http", detail)]})

    def offer(self, actions, observations):
        if self.blocked or any(o["result"].get("source") == "memory" for o in observations):
            return
        if self.hosted:
            yield from self.hosted.offer(actions, observations)
        elif self.can_search and not self.site.unresolved:
            yield self.routes.offer(partial(self.run_one, actions, "web_search"), self.egress, self.access, media=not self.site.host)
        yield from public_passages.offer(self, actions, observations)
        if self.can_render:
            yield from interactive.offer(self, actions)

    def identify(self, args):
        value = args.get("target")
        return dict(args, target=next((k for k, v in self.sources.items() if v["url"] == value), value))

    def tracking(self):
        key = digest(self.routes.ports.identity, digest(self.photo), self.permalinks, self.sources, vars(self.site),
                     self.hosted.identity if self.hosted else "", self.auto, self.can_render)
        fields = ("offsets", "passages", "passage_seq", "blocked", "retry", "viewport")
        def dump():
            hits = {k: r for k, r in self.sources.items() if k.startswith("hit") or self.photo and k == "link1"}
            return {"key": key, "hits": hits, "accounts": self.routes.accounts, "alternate": self.routes.offered,
                    "seen": sorted(self.seen_items), "clip": self.access.clip, "tried": sorted(self.media.tried),
                    **{k: getattr(self, k) for k in fields}}

        def restore(data):
            if data["key"] != key:
                raise Rejected("service_unavailable")
            self.sources.update(data["hits"])
            self.routes.accounts.update(data["accounts"])
            self.routes.offered = data["alternate"]
            self.seen_items = set(data["seen"])
            self.media.tried.update(data.get("tried", ()))
            vars(self).update({k: data[k] for k in fields if k in data})
            self.access.clip = data["clip"]
        return State("public", dump, restore)
