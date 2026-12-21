"""Scoped public I/O. A web_fetch of a local handle never enters this transport."""

from __future__ import annotations

from dataclasses import replace
from functools import partial

from wechat_agent.core.links import extract_urls
from wechat_agent.types import ToolCall

from . import (
    diagnostics,
    external,
    public_evidence,
    public_passages,
    share_review,
    share_sources,
)
from .contracts import Rejected, digest
from .egress import Site, public_text, unquoted
from .excerpts import excerpt
from .execution.tools import State
from .hosted.contract import hosted_requested, mandate
from .hosted.search import Search as HostedSearch
from .public_browser import Rendered
from .public_http import Unsafe
from .public_media import Collector
from .public_reader import Page
from .runtime import check_lease, read_deadline
from .sites import profiles
from .sites.content import index_query, public_permalink
from .sites.services import account_url, excludes_x, is_x


class PublicTools:
    def __init__(self, db, turn, run, event, grants, visible, workspace, actions, egress):
        if egress.network and (bind := getattr(turn.web, "for_task", None)):
            turn = replace(turn, web=bind(egress))
        self.turn, self.run, self.egress = turn, run, egress
        self.workspace, self.sources, self.access = workspace, workspace.sources, workspace.access
        self.media = Collector(turn, run, self.access, workspace, egress)
        self.auto = share_sources.automatic(run)
        self.hosted, self.account = None, ""
        self.can_fetch = self.must_fetch = self.can_search = self.can_render = False
        self.blocked = self.profile = self.quote_missing = False
        self.permalinks, self.retry, self.offsets, self.passages = {}, {}, {}, {}
        self.seen_items, self.passage_seq = set(), 0
        text = unquoted(public_text(request := event["body"]))
        self.routes = external.Routes(turn, run, text)
        self.site = Site()
        if not self.auto and not run["job"] and event.get("binding") != "files" and hosted_requested(request):
            if not egress.network:
                mandate(request)
            self.hosted = HostedSearch(self, event)
            self.hosted.require(db, actions)
            return
        if not egress.network or not self.auto and any(t in text for t in ("内置搜索", "自带搜索", "自带的搜索", "原生搜索")):
            return
        origin, sources = share_sources.candidates(db, run, [event], grants, combine=True)
        if self.auto and (origin != "direct" or len(sources) != 1 or sources[0]["event"] != run["event"]):
            raise Rejected("missing_authorization")
        direct = set(extract_urls(event.get("link_authority",request)))
        if any(event.get(k) for k in ("projected", "binding", "record")):
            sources = [row for row in sources if origin == "direct" and row["url"] in direct]
        if origin == "recent" and len(sources) != 1:
            sources = ()
        if len(direct) > 2:
            raise Rejected("share_ambiguous")
        self.can_fetch = "shares" in visible and bool(turn.web)
        self.can_search = egress.search and "search" in visible and getattr(turn.web, "allow_search", False)
        self.profile = not (run["job"] or sources or direct) and profiles.requested(text)
        self.must_fetch = bool(direct or self.profile or sources and origin != "recent")
        if self.must_fetch:
            actions.require(db, run, "web_fetch")
            if self.profile:
                actions.require(db, run, "inspect")
                actions.require(db, run, "search")
            if not self.can_fetch or self.profile and not (self.can_search and self.routes.ports.x):
                raise Rejected("service_unavailable")
        if direct and not sources:
            raise Rejected("share_ambiguous")
        self.quote_missing = bool(event["reply_to"] and origin == "direct" and sources)
        recover = self.can_search and text.strip() and origin == "direct" and getattr(turn.web, "allow_recovery", False)
        for i, row in enumerate(sources if self.can_fetch else (), 1):
            kind = origin if origin != "pair" else "direct" if row["event"] == event["key"] else "quote"
            ref = f"link{i}"
            self.sources[ref] = dict(row, origin=kind)
            if recover and (link := public_permalink(row["url"])) and not (is_x(link) and excludes_x(text)):
                self.permalinks[ref] = link
        self.site = Site.bind(text, self.sources)
        if self.can_fetch and not (self.site.host or self.site.unresolved or self.profile) and getattr(turn.web, "allow_browser", False):
            self.can_render = share_sources.can_render(db, run, grants, share_sources.settings(db, run["s"]))

    def initial(self):
        """The registered input may seed one ordinary, budgeted read on the share lane."""
        if share_review.screen(self.turn, self.run, text=self.routes.request):
            raise Rejected("policy_denied")
        if not self.can_fetch or "link1" not in self.sources:
            return ()
        media = self.access.may_read and not (self.access.denial and self.access.clip_denial)
        return (ToolCall("share", "web_fetch", {"target": "link1", "include_media": media}),)

    def hints(self):
        if self.hosted:
            return self.hosted.hints()
        if self.profile:
            return {"profile_request": "首次独立读图，把唯一公开账号名填入 target，不能用引用代号。续页用原 ref 和返回的 cursor。不可上传截图。"}
        links = [{"ref": k, "title": excerpt(v["title"], 100) if v.get("origin") != "recent" else "", "origin": v.get("origin", "direct")} for k, v in self.sources.items()]
        return {k: v for k, v in (("links", links), ("same_site_only", self.site.host)) if v}

    def bind_profile(self, images, info):
        if not self.profile:
            return
        if info.get("missing_images") or info.get("image_gap"):
            raise Rejected("media_unavailable")
        timeout = (read_deadline(self.run) - self.turn.clock()) / 1000 - 3
        self.account, url = profiles.resolve(self.routes.ports.recognizer, images, timeout)
        self.sources["link1"] = {"title": "", "url": url}

    def _check(self, actions, search):
        with self.turn.store.read() as db:
            check_lease(db, self.run, self.turn.clock())
            actions.require(db, self.run, "search" if search else "web_fetch")
            cfg, _ = share_sources.access(db, self.run, search=search)
            if self.profile:
                actions.require(db, self.run, "inspect")
                actions.require(db, self.run, "search")
                share_sources.access(db, self.run, search=True)
            return self.can_render and bool(cfg["browser"])

    def _render(self, args, url, timeout, guard):
        ref, scroll, shot = args["ref"], args.get("scroll", 0), args.get("screenshot", False)
        if self.include_media:
            raise Rejected("invalid_arguments", field="include_media")
        key = digest(ref, url)
        number, token, _ = external.resolve(self.turn, self.run, Rendered, key, args.get("cursor"))
        if token:
            url = self.egress.open(token)
            if share_review.screen(self.turn, self.run, url=url):
                return self.deny()

        if shot:
            ordinal = self.offsets.get(ref, 0) + 1
            jobs = self.media.reserve_screen(ref, ordinal, url, scroll)
        view = self.turn.web.browse(url, screenshot=shot, scroll=scroll, timeout_s=timeout,
                                    guard=guard, continuation=bool(token))
        if view.status != "ok":
            code = "access_wall" if view.status in ("login_required", "blocked") else view.status
            return {"safe_code": code, "status": view.status, "attempts": [diagnostics.attempt("browser", code)]}
        page = Page("ok", view.url, view.title, view.text, "browser")
        reply = public_evidence.collect(self, [(ref, page)], [], search=False, visual=shot)
        if reply["safe_code"] != "ok":
            return reply
        if view.next_url:
            next_page = external.Result("ok", cursor=view.next_url)
            if cursor := external.issue(self.turn, self.run, Rendered, key, number, next_page):
                reply["cursor"] = cursor
        if shot:
            self.offsets[ref] = ordinal
            self.media.capture(jobs, view.png, reply)
        return reply

    def _read(self, args, browser, timeout):
        ref = args["ref"]  # run_one validates targets and the complete argument set before I/O.
        row = self.sources[ref]
        route = share_sources.shared_request(self.turn.web, self.run, row)
        wire = self.egress.open(route.initial, route=route) if route else self.egress.open(row["url"])
        url = self.turn.web.redact(wire) if route else wire
        if share_review.screen(self.turn, self.run, url=url, title=row["title"], text=row.get("description", "")):
            return self.deny()
        guard = partial(share_sources.require_render, self.turn, self.run)
        if any(args.get(k) for k in ("render", "scroll", "screenshot")):
            if not browser or not self.can_render:
                raise Rejected("permission_denied")
            return self._render(args, url, timeout, guard)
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
            if route:
                options["route"] = route
            key = share_sources.cache_key(self, row, args, wire, route, browser)
            if key and (hit := share_sources.lookup(self, key, ref)):
                page, media = hit
                return public_evidence.collect(self, [(ref, page)], [], search=False, cached=media, visual=bool(media))
            page = self.turn.web.read(wire, browser=browser, media=self.fetch_media, timeout_s=timeout, **options)
            reply = public_evidence.article(self, ref, url, row, page)
            if key and not page.truncated and reply["safe_code"] == "ok" and not (reply.get("gaps") or reply.get("preview")):
                share_sources.remember(self, key, row, page, reply)
            return reply
        return public_evidence.article(self, ref, url, row, page)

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
        routed = self.routes.search(query, args, timeout, media=self.fetch_media)
        if routed:
            return public_evidence.routed(self, *routed)
        return self._index(query, timeout)

    def _index(self, query, timeout, *, original=""):
        pages, attempts = self.routes.index(query, timeout)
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
            reply["hint"] = "原页受限。请用公开标题或关键词换获准来源核对，注明原页未读到，勿尝试绕过限制。"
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
        self.access.clip = False
        search, focus = name == "web_search", args.get("focus", "")
        deliver = args.get("purpose") == "deliver"
        self.include_media = deliver or focus == "video" or args.get("include_media", focus == "images")
        if self.include_media and (not self.access.may_read or self.hosted):
            raise Rejected("invalid_arguments", field="include_media")
        purpose = args.get("purpose")
        if not search:
            ref = self.identify(args)["target"]
            limits = public_passages.bounds(args.get("range"))
            if not self.can_fetch or ref not in self.sources:
                raise Rejected("invalid_arguments", field="target")
            args = {"ref": ref, **{k: args[k] for k in ("cursor", "render", "scroll", "screenshot") if args.get(k)}}
            if ref in self.retry and focus == self.retry[ref]:
                args["via"] = focus
            if focus == "video":
                self.access.choose_clip()
        self.inspect_clip = not search and not self.auto and purpose == "inspect"
        self.album = self.auto or deliver and not focus
        self.auto_clip = not search and self.include_media and focus != "images"
        self.fetch_media = self.include_media and not self.access.denial or self.auto_clip and not self.access.clip_denial
        self.timeout = timeout
        browser = self._check(actions, search)
        if self.blocked:
            return self.deny()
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
            yield self.routes.offer(partial(self.run_one, actions, "web_search"), self.egress)
        yield from public_passages.offer(self, actions, observations)

    def identify(self, args):
        value = args.get("target")
        if self.profile and isinstance(value, str):
            supplied = value.lower().removeprefix("https://x.com/").removeprefix("@")
            matched = supplied == self.account or value == "link1" and args.get("cursor")
            if not matched or not self.account or self.sources.get("link1", {}).get("url") != account_url(self.account):
                raise Rejected("ambiguous_account")
            return dict(args, target="link1")
        return dict(args, target=next((k for k, v in self.sources.items() if v["url"] == value), value))

    def tracking(self):
        key = digest(self.routes.ports.identity, self.account, self.permalinks, self.sources, vars(self.site),
                     self.hosted.identity if self.hosted else "", self.auto, self.can_render)
        fields = ("offsets", "passages", "passage_seq", "blocked", "retry")
        def dump():
            hits = {k: r for k, r in self.sources.items() if k.startswith("hit")}
            return {"key": key, "hits": hits, "accounts": self.routes.accounts, "alternate": self.routes.offered,
                    "seen": sorted(self.seen_items), "clip": self.access.clip,
                    **{k: getattr(self, k) for k in fields}}

        def restore(data):
            if data["key"] != key:
                raise Rejected("service_unavailable")
            self.sources.update(data["hits"])
            self.routes.accounts.update(data["accounts"])
            self.routes.offered = data["alternate"]
            self.seen_items = set(data["seen"])
            for k in fields:
                setattr(self, k, data[k])
            if data["clip"]:
                self.access.choose_clip()
        return State("public", dump, restore)
