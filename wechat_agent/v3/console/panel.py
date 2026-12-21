"""Authenticated console facade. State changes call application services in one transaction."""
from __future__ import annotations

import re

from ..contracts import Rejected, digest, identity
from ..delivery import directory
from ..policy import access
from . import library, management, records


class Stale(Rejected):
    def __init__(self, revision):
        super().__init__("stale_revision")
        self.revision = revision


def _scope(row):
    return {"id": row["s"], "kind": row["kind"], "peer": row["peer"], "enabled": bool(row["enabled"])}


def _reply(data, revision=None, key=None):
    result = {"request_id": key or identity(), "code": "ok", "data": data}
    if revision is not None:
        result["revision"] = revision
    return result


def _request_key(args):
    key = args.get("request_id")
    if not isinstance(key, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,96}", key):
        raise Rejected("invalid_request")
    return key


class Panel:
    def __init__(self, app, sessions):
        self.app, self.sessions = app, sessions
        with app.store.write() as db:
            management.track_changes(db)
            db.execute(
                "CREATE TABLE IF NOT EXISTS console_operations("
                "device TEXT NOT NULL, request TEXT NOT NULL, s TEXT NOT NULL, operation TEXT NOT NULL,"
                "digest TEXT NOT NULL, revision TEXT NOT NULL, at INTEGER NOT NULL,"
                "PRIMARY KEY(device,request))"
            )

    def request(self, method, path, args, *, token, audience):
        if not isinstance(args, dict) or not isinstance(path, str) or not path.startswith("/v3/"):
            raise Rejected("invalid_request")
        try:
            if method == "GET":
                with self.app.store.read() as db:
                    operator = self.sessions.authority(db, token, audience)
                    return self._view(db, operator, path, args)
            if method not in ("PATCH", "POST"):
                raise Rejected("unavailable")
            if method == "POST" and path == "/v3/preview":
                from .preview import run
                key = _request_key(args)
                return _reply(run(self, args, token, audience), args["revision"], key)
            prepared = None
            if method == "POST" and (match := re.fullmatch("/v3/stickers/([0-9a-f]{64})/thumbnail", path)):
                _request_key(args)
                prepared = library.thumbnail(self.app.store, self.sessions, token, audience, match[1], args)
            with self.app.store.write() as db:
                operator = self.sessions.authority(db, token, audience)
                return self._mutate(db, operator, method, path, args, prepared)
        except Rejected:
            raise
        except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
            raise Rejected("invalid_arguments") from None

    def _view(self, db, operator, path, args):
        if match := re.fullmatch("/v3/runs/([0-9a-f]{64})", path):
            s = match[1]
            operator.require(s, "observe")
            management.get_scope(db, operator, s)
            return _reply(records.runs(db, s, args))
        if match := re.fullmatch("/v3/members/([0-9a-f]{64})", path):
            operator.require(match[1], "grants")
            row = management.get_scope(db, operator, match[1])
            return _reply(management.members(db, row, args), management.revision(db, row))
        if args:
            raise Rejected("invalid_arguments")
        if match := re.fullmatch("/v3/live/([0-9a-f]{64})", path):
            row = management.get_scope(db, operator, match[1])
            now = self.app.clock()
            data = {"now": now, "enabled": bool(row["enabled"])}
            if operator.permits(row["s"], "observe"):
                data["monitor"] = records.overview(db, row["s"], now)
            return _reply(data, management.revision(db, row))
        if match := re.fullmatch("/v3/traces/([0-9a-f]{64})/([0-9a-f]{32})", path):
            operator.require(match[1], "observe")
            management.get_scope(db, operator, match[1])
            return _reply(records.trace(db, *match.groups()))
        if match := re.fullmatch("/v3/jobs/([0-9a-f]{64})", path):
            row = management.get_scope(db, operator, match[1])
            if not row["enabled"]:
                raise Rejected("unavailable")
            return _reply(management.plans(db, operator, row["s"], connection=self.app.schedule_connection), management.revision(db, row))
        if path == "/v3/devices":
            items = self.sessions.devices(db, operator)
            return _reply(items, digest(sorted(item["id"] for item in items)))
        if path == "/v3/scopes":
            rows = db.execute(
                "SELECT c.*,d.name,d.present,h.seen FROM scopes c "
                "LEFT JOIN directory_rooms d ON d.s=c.s LEFT JOIN directory_host h ON h.account=c.account "
                "WHERE (? OR c.s=?) ORDER BY c.enabled DESC,c.kind,c.peer,c.s", (operator.owner, operator.scope))
            now = self.app.clock()
            return _reply({"owner": operator.owner, "rights": sorted(operator.rights),
                           "scopes": [{**_scope(r), **(directory.fields(r, now) if operator.owner else {})}
                                      for r in rows]})
        if match := re.fullmatch("/v3/scopes/([0-9a-f]{64})", path):
            row = management.get_scope(db, operator, match[1])
            data = _scope(row)
            data["now"] = self.app.clock()
            data["settings"] = management.settings(self.app, db, operator, row)
            if row["enabled"] and (services := management.services(self.app, db, operator, row)):
                data["services"] = services
            if operator.permits(row["s"], "observe"):
                data["monitor"] = records.overview(db, row["s"], self.app.clock())
            if row["enabled"] and operator.permits(row["s"], "stickers"):
                data["stickers"] = library.listing(db, operator, row["s"])
            if operator.owner:
                data.update(account=row["account"], **directory.describe(db, row["s"], data["now"]),
                            **management.members(db, row, {}),
                            capabilities=sorted(access.CAPABILITIES))
            return _reply(data, management.revision(db, row))
        raise Rejected("unavailable")

    def _device_revision(self, db, operator):
        return digest(sorted(r["id"] for r in self.sessions.devices(db, operator)))

    def _mutate(self, db, operator, method, path, args, prepared):
        s, row = "", None
        if method == "PATCH" and (match := re.fullmatch("/v3/scopes/([0-9a-f]{64})", path)):
            if set(args) != {"request_id", "revision", "section", "values"}:
                raise Rejected("invalid_request")
            s, operation = match[1], args["section"]
            management.require_section(operator, s, operation)
        elif method != "POST":
            raise Rejected("unavailable")
        elif match := re.fullmatch("/v3/devices/([0-9a-f]{32})/revoke", path):
            operation = "revoke"
            operator.require("", "devices")
        elif match := re.fullmatch("/v3/stickers/([0-9a-f]{64})/(changes|thumbnail)", path):
            s, operation = match[1], "stickers" if match[2] == "changes" else "thumbnail"
            operator.require(s, "stickers")
        elif match := re.fullmatch("/v3/jobs/([0-9a-f]{64})/changes", path):
            s, operation = match[1], "schedule"
            operator.require(s, operation)
        elif match := re.fullmatch("/v3/history/([0-9a-f]{64})", path):
            s, operation = match[1], "history"
            operator.require(s, operation)
        elif match := re.fullmatch("/v3/runs/([0-9a-f]{64})/([0-9a-f]{32})/cancel", path):
            s, operation = match[1], "cancel"
            operator.require(s, "cancel")
        else:
            raise Rejected("unavailable")
        key = _request_key(args)
        if s:
            row = management.get_scope(db, operator, s)
        if operation in ("revoke", "cancel") and set(args) != {"request_id", "revision"}:
            raise Rejected("invalid_request")
        fingerprint = digest(method, path, args)
        old = db.execute("SELECT * FROM console_operations WHERE device=? AND request=?",
                         (operator.device, digest(key))).fetchone()
        if old:
            if old["digest"] != fingerprint:
                raise Rejected("request_conflict")
            if operation not in ("history", "thumbnail"):
                return _reply({"saved": True}, old["revision"], key)

        def version():
            if s:
                return management.revision(db, management.get_scope(db, operator, s))
            return self._device_revision(db, operator)

        data = {"saved": True}
        if operation == "history":
            if not row["enabled"]:
                raise Rejected("unavailable")
            data = records.history(db, s, {k: v for k, v in args.items() if k != "request_id"},
                                   images=library.can_add(db, operator, s))
        elif operation == "thumbnail":
            data = library.confirm(db, operator, s, args, prepared)
        elif args.get("revision") != (current := version()):
            raise Stale(current)
        elif operation == "revoke":
            self.sessions.revoke_device(db, operator, match[1])
        elif operation == "stickers":
            library.change(db, operator, row, args)
        elif operation == "schedule":
            management.schedule(db, operator, row, args, self.app.clock(), connection=self.app.schedule_connection)
        elif operation == "cancel":
            management.stop(db, row, match[2], self.app.clock())
        else:
            management.change(self.app, db, operator, row, operation, args["values"])
        revision = version()
        if not old:
            db.execute("INSERT INTO console_operations VALUES(?,?,?,?,?,?,?)",
                       (operator.device, digest(key), s, operation, fingerprint, revision, self.app.clock()))
        return _reply(data, revision, key)
