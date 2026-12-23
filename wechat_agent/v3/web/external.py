"""Quota and pagination for operator-selected, potentially billable read ports."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial

from ..activity import diagnostics
from ..contracts import Rejected, digest, identity
from ..execution.tools import REMOTE_READ, Tool, schema
from ..persistence.runtime import check_lease, read_deadline
from ..persistence.storage import trace
from ..scheduling.calendar import window
from .media import offered_read


@dataclass(frozen=True)
class Result:
    code: str
    pages: tuple = ()
    cursor: str = ""
    target: str = ""
    retry_ms: int = 0
    primary: bool = False
    images: tuple[str, ...] = field(default=(), repr=False)


def execute(turn, run, source, op, request, *, alternate=None):
    """Reserve every request, including user-ID lookups and HTTP retries, before crossing the boundary."""
    provider = source.name
    if provider not in diagnostics.PROVIDERS:
        raise Rejected("service_unavailable")
    s, rid, revision = run["s"], run["id"], run["revision"]
    key = (s, rid, revision, digest(provider, op))
    with turn.store.write() as db:
        now = turn.clock()
        check_lease(db, run, now)
        if now + 2000 >= read_deadline(run):
            return Result("budget_exhausted")
        day = window("today", now)[0]
        last = db.execute(
            "SELECT code,attempt FROM external_attempts WHERE s=? AND run=? AND op=? "
            "ORDER BY attempt DESC LIMIT 1",
            (s, rid, key[-1]),
        ).fetchone()
        if last and (last["attempt"] >= 2 or last["code"] not in diagnostics.TRANSIENT):
            return Result(
                "result_unknown" if last["code"] in ("pending", "result_unknown") else "repeated_request"
            )
        # A confirmed text search and a new image search have different payloads.
        # Changing that flag must never replay a charge with an unknown outcome.
        if alternate and alternate != op and db.execute(
            "SELECT 1 FROM external_attempts WHERE s=? AND run=? AND op=? AND code IN ('pending','result_unknown')",
            (s, rid, digest(provider, alternate)),
        ).fetchone():
            return Result("result_unknown")
        total, local = db.execute(
            "SELECT count(*),count(*) FILTER(WHERE s=?) FROM external_attempts WHERE provider=? AND day=?",
            (s, provider, day),
        ).fetchone()
        if total >= source.daily or local >= source.per_scope:
            return Result("budget_exhausted")
        resume = db.execute(
            "SELECT max(resume) FROM external_attempts WHERE provider=? AND resume>0", (provider,)
        ).fetchone()[0]
        if resume and now < resume:
            return Result("rate_limited", retry_ms=resume - now)
        used = db.execute("SELECT count(*) FROM external_attempts WHERE s=? AND run=?", (s, rid)).fetchone()[
            0
        ]
        if used >= 10:
            return Result("budget_exhausted")
        attempt = 2 if last else 1
        db.execute(
            "INSERT INTO external_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",
            (*key, attempt, provider, day, now, "pending", 0),
        )
    started = turn.clock()
    result = request()
    with turn.store.write() as db:
        now = turn.clock()
        trace(db, s, rid, "web", "provider_result", now,
              detail={"provider": provider, "safe_code": diagnostics.code(result.code), "ms": max(0, now - started)})
        resume = now + max(5200, result.retry_ms) if result.code == "rate_limited" else 0
        db.execute(
            "UPDATE external_attempts SET code=?,resume=? WHERE s=? AND run=? AND revision=? "
            "AND op=? AND attempt=?",
            (diagnostics.code(result.code), resume, *key, attempt),
        )
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
    return result


def resolve(turn, run, source, query_key, cursor):
    if cursor is None:
        return 1, "", ""
    if not isinstance(cursor, str) or len(cursor) != 32:
        raise Rejected("invalid_arguments", field="cursor")
    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        row = db.execute(
            "SELECT page,token,target FROM read_cursors WHERE s=? AND run=? AND revision=? AND ref=? "
            "AND provider=? AND query_key=?",
            (run["s"], run["id"], run["revision"], cursor, source.name, query_key),
        ).fetchone()
        if not row or row["page"] > 3:
            raise Rejected("invalid_arguments", field="cursor")
        return tuple(row)


def issue(turn, run, source, query_key, page, result):
    if (
        not result.cursor
        or page >= 3
        or not isinstance(result.cursor, str)
        or len(result.cursor) > 1024
        or not result.cursor.isprintable()
    ):
        return ""
    with turn.store.write() as db:
        check_lease(db, run, turn.clock())
        ref = identity()
        saved = db.execute(
            "INSERT OR IGNORE INTO read_cursors VALUES(?,?,?,?,?,?,?,?,?)",
            (
                run["s"],
                run["id"],
                run["revision"],
                ref,
                source.name,
                result.target,
                query_key,
                page + 1,
                result.cursor,
            ),
        )
        return ref if saved.rowcount else ""


class Routes:
    """Cursor state is bound to one connection and one operation. No API credentials leave a source."""

    def __init__(self, turn, run, request):
        self.turn, self.run = turn, run
        from ..sites.services import Sources

        self.ports = getattr(turn.web, "ports", None) or Sources()
        self.request = request
        self.scope = self.ports.plan(request)
        self.web_access = self.ports.web_access(request) if self.scope == "x" else "allowed"
        self.offered = ""
        self.accounts = {}

    def parallel_key(self, url):
        from urllib.parse import urlsplit

        from .http import Unsafe, target

        try:
            url = target(url)
        except Unsafe:
            return ""
        host = urlsplit(url).hostname
        sites = getattr(self.turn.web, "sites", None)
        if sites and sites.find(host) or self.ports.identify(url, self.request):
            return ""
        # Conservatively serialize subdomains and shared multi-label suffixes.
        return digest("anonymous", *host.split(".")[-2:])

    def query_key(self, args):
        key = {"scope": self.scope, "include_media": False, **args}
        if isinstance(q := key.get("query"), str):
            key["query"] = " ".join(q.casefold().split())
        return key

    def after_search(self, egress, args, reply):
        if reply["safe_code"] in diagnostics.TRANSIENT | {"ok", "empty_result"}:
            # Only an authorized query may be paired with its opaque page cursor after recovery.
            reply["request"] = {
                "query": egress.release(args["query"]),
                "scope": args.get("scope", self.scope),
                **({"include_media": args["include_media"]} if "include_media" in args else {}),
            }
        if (
            self.web_access != "fallback"
            or args.get("scope", self.scope) != self.scope
            or "cursor" in args
            or not isinstance(args.get("query"), str)
        ):
            return
        if reply["safe_code"] in diagnostics.TRANSIENT | {"empty_result"}:
            self.offered = egress.release(args["query"])
            reply["alternate_search"] = {"scope": "web", "query": self.offered}

    def _execute(self, service, op, call):
        return execute(self.turn, self.run, service, op, call)

    def resolve_work(self, site, value, timeout, *, command=False, route=None):
        port = self.ports.amagi
        if not port:
            return Result("service_unavailable")
        return self._execute(port, ("command" if command else "work", site, value),
                             lambda: port.resolve(site, value, timeout, command=command, route=route))

    def read(self, url, args, timeout, *, direct):
        action = self.ports.identify(url, self.request) if self.ports else None
        if not action:
            if "cursor" in args:
                raise Rejected("invalid_arguments", field="cursor")
            return None
        service = self.ports.read_port(action)
        if action.operation in ("post", "article"):
            if "cursor" in args:
                raise Rejected("invalid_arguments", field="cursor")
            read = service.article if action.operation == "article" else service.post
            value = self._execute(service, (action.operation, action.value), lambda: read(action.value, timeout))
            return service.name, value, ""
        if not direct:
            raise Rejected("invalid_arguments", field="target")
        key = digest("timeline", action.value, args["ref"], self.ports.identity)
        page, token, owner = resolve(self.turn, self.run, service, key, args.get("cursor"))
        owner = owner or self.accounts.get(key)
        if not owner:
            found = self._execute(
                service, ("account", action.value), lambda: service.lookup(action.value, timeout / 2)
            )
            if not found.target:
                return service.name, found, ""
            owner = self.accounts[key] = found.target
            timeout /= 2
        value = self._execute(
            service, ("timeline", owner, token), lambda: service.timeline(owner, token, timeout)
        )
        return service.name, value, issue(self.turn, self.run, service, key, page, value)

    def options(self):
        from ..sites.services import excludes_x

        options = [self.scope]
        if self.scope == "web" and self.ports.x and not excludes_x(self.request):
            options.append("x")
        if self.scope == "x" and (self.web_access == "allowed" or self.offered):
            options.append("web")
        return options

    def search(self, query, args, timeout, *, media=False):
        scope = args.get("scope", self.scope)
        if scope not in self.options():
            raise Rejected("invalid_arguments", field="scope")
        service = self.ports.channels(scope) if self.ports else None
        if not service:
            if scope != "web":
                return "search", Result("service_unavailable"), ""
            if "cursor" in args:
                raise Rejected("invalid_arguments", field="cursor")
            return None
        return self.search_port(service, query, args, timeout, media=media)

    def search_port(self, service, query, args, timeout, *, media):
        scope = args.get("scope", self.scope)
        canonical = service.search_key(query, media=media).casefold()
        key = digest("search", scope, canonical, self.ports.identity)
        page, token, _ = resolve(self.turn, self.run, service, key, args.get("cursor"))
        value = execute(
            self.turn, self.run, service, ("search", canonical, token),
            lambda: service.search(query, token, timeout, media=media),
            alternate=("search", service.search_key(query, media=not media).casefold(), token),
        )
        return service.name, value, issue(self.turn, self.run, service, key, page, value)

    def offer(self, invoke, egress, access, *, media=True):
        fields = {"query": {"type": "string", "description": "公开搜索词，可改写、翻译并使用 site:、双引号等检索操作符。", "minLength": 1, "maxLength": 160},
                  "scope": {"type": "string", "enum": self.options(), "description": "检索渠道。"},
                  "cursor": {"type": "string", "maxLength": 32, "description": "仅续页用上次游标，首次省略。"}}
        fields["include_media"] = {"type": "boolean", "description": "同时搜图，返回预览和可选的图片句柄。图片不足可补查结果网页或换词。"}
        spec = schema("web_search", "搜索公开资料，返回摘要和来源。",
                      fields, optional=fields.keys() - {"query"})
        tool = Tool(spec, invoke, REMOTE_READ, partial(self.after_search, egress),
                    bind_choices=True, canonical=self.query_key, lookup="public")
        return offered_read(tool, access, images_only=True, enabled=media)

    def index(self, query, timeout):
        service = self.turn.web
        if hasattr(service, "search_with_attempts"):
            pages, attempts = service.search_with_attempts(query, timeout_s=timeout)
            attempts = [diagnostics.attempt(a.get("provider"), a.get("detail")) for a in attempts[:6]]
        else:
            pages = service.search(query, timeout_s=timeout)
            attempts = [diagnostics.attempt("search", "ok" if pages else "empty_result")]
        return pages, attempts
