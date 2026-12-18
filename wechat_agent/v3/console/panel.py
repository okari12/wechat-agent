"""Authenticated console facade. State changes call application services in one transaction."""
from __future__ import annotations

import re

from .. import access, management
from ..contracts import Rejected, digest, identity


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
            db.execute(
                "CREATE TABLE IF NOT EXISTS console_operations("
                "device TEXT NOT NULL, request TEXT NOT NULL, s TEXT NOT NULL, operation TEXT NOT NULL,"
                "digest TEXT NOT NULL, revision TEXT NOT NULL, at INTEGER NOT NULL,"
                "PRIMARY KEY(device,request))"
            )

    def request(self, method, path, args, *, token, audience):
        if not isinstance(args, dict) or not path.startswith("/v3/"):
            raise Rejected("invalid_request")
        try:
            if method == "GET":
                with self.app.store.read() as db:
                    operator = self.sessions.authority(db, token, audience)
                    return self._view(db, operator, path, args)
            if method == "PATCH" and (match := re.fullmatch("/v3/scopes/([0-9a-f]{64})", path)):
                if set(args) != {"request_id", "revision", "section", "values"}:
                    raise Rejected("invalid_request")
                with self.app.store.write() as db:
                    operator = self.sessions.authority(db, token, audience)
                    return self._patch(db, operator, match[1], args)
            raise Rejected("unavailable")
        except Rejected:
            raise
        except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
            raise Rejected("invalid_arguments") from None

    def _view(self, db, operator, path, args):
        if args:
            raise Rejected("invalid_arguments")
        if path == "/v3/devices":
            items = self.sessions.devices(db, operator)
            return _reply(items, digest(sorted(item["id"] for item in items)))
        if path == "/v3/scopes":
            rows = db.execute("SELECT * FROM scopes WHERE (? OR s=?) ORDER BY enabled DESC,kind,peer,s",
                              (operator.owner, operator.scope))
            return _reply({"owner": operator.owner, "rights": sorted(operator.rights),
                           "scopes": [_scope(row) for row in rows]})
        if match := re.fullmatch("/v3/scopes/([0-9a-f]{64})", path):
            row = management.get_scope(db, operator, match[1])
            data = _scope(row)
            data["settings"] = management.settings(self.app, db, operator, row)
            if operator.owner:
                data.update(account=row["account"], members=management.members(db, row),
                            capabilities=sorted(access.CAPABILITIES))
            return _reply(data, management.revision(db, row))
        raise Rejected("unavailable")

    def _patch(self, db, operator, s, args):
        key = _request_key(args)
        section = args["section"]
        row = management.get_scope(db, operator, s)
        management.require_section(operator, s, section)
        fingerprint = digest(s, args)
        old = db.execute("SELECT * FROM console_operations WHERE device=? AND request=?",
                         (operator.device, key)).fetchone()
        if old:
            if old["digest"] != fingerprint:
                raise Rejected("request_conflict")
            return _reply({"saved": True}, old["revision"], key)
        if args["revision"] != management.revision(db, row):
            raise Rejected("stale_revision")
        management.change(self.app, db, operator, row, section, args["values"])
        revision = management.revision(db, management.get_scope(db, operator, s))
        db.execute("INSERT INTO console_operations VALUES(?,?,?,?,?,?,?)",
                   (operator.device, key, s, section, fingerprint, revision, self.app.clock()))
        return _reply({"saved": True}, revision, key)
