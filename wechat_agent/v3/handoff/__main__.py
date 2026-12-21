"""Offline handoff rehearsal. Read only selected scopes and never enable a sender."""

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

from .. import backup
from ..contracts import Rejected, Scope, encode, identifier
from . import prepare, rollback


def _unique(fields):
    data = dict(fields)
    if len(data) != len(fields):
        raise Rejected("invalid_binding")
    return data


def bindings(path):
    if not 0 < backup._regular(path).st_size <= 1024 * 1024:
        raise Rejected("invalid_binding")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if (
        type(data) is not dict
        or data.keys() - {"scopes", "personas"}
        or type(data.get("scopes")) is not list
        or not data["scopes"]
    ):
        raise Rejected("invalid_binding")
    scopes, quotes, roots = [], {}, {}
    for entry in data["scopes"]:
        required = {"account", "kind", "peer"}
        if (
            type(entry) is not dict
            or not required <= entry.keys() <= required | {"quotes", "media_root"}
            or type(entry.get("quotes", [])) is not list
        ):
            raise Rejected("invalid_binding")
        scope = Scope(entry["account"], entry["kind"], entry["peer"])
        scopes.append(scope)
        if "media_root" in entry:
            roots[scope] = Path(entry["media_root"])
        for quote in entry.get("quotes", []):
            if (
                type(quote) is not dict
                or quote.keys() != {"number", "source"}
                or type(quote["number"]) is not int
                or quote["number"] <= 0
            ):
                raise Rejected("invalid_binding")
            key = (scope.kind + ":" + scope.peer, quote["number"])
            if key in quotes:
                raise Rejected("invalid_binding")
            quotes[key] = identifier(quote["source"])
    roles = data.get("personas", {})
    if type(roles) is not dict or any(
        not key
        or type(role) is not dict
        or role.keys() != {"name", "style", "voice"}
        or not all(isinstance(x, str) for x in role.values())
        for key, role in roles.items()
    ):
        raise Rejected("invalid_binding")
    return {"scopes": scopes, "personas": roles, "quotes": quotes, "media_roots": roots}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    forward = sub.add_parser("prepare")
    forward.add_argument("source", type=Path)
    forward.add_argument("target", type=Path)
    forward.add_argument("--bindings", type=Path, required=True)
    reverse = sub.add_parser("reconcile")
    reverse.add_argument("source", type=Path)
    reverse.add_argument("snapshot", type=Path)
    reverse.add_argument("target", type=Path)
    inspect = sub.add_parser("verify-return")
    inspect.add_argument("target", type=Path)
    for item in (reverse, inspect):
        item.add_argument("--expected", required=True)
    args = parser.parse_args(argv)
    try:
        if args.operation == "prepare":
            try:
                opts = bindings(args.bindings)
            except (ValueError, TypeError, RecursionError):
                raise Rejected("invalid_binding") from None
            result = prepare(args.source, args.target, now=time.time_ns() // 1_000_000, **opts)
        elif args.operation == "reconcile":
            result = rollback.reconcile(args.source, args.snapshot, args.target, expected=args.expected)
        else:
            with rollback.inspect(args.target, expected=args.expected) as db:
                result = {
                    "scopes": db.execute("SELECT count(*) FROM scopes").fetchone()[0],
                    "parent": db.execute("SELECT seal FROM handoff_parent").fetchone()[0],
                    "seal": args.expected,
                }
    except (OSError, ValueError, sqlite3.Error, OverflowError) as exc:
        print(encode({"error": str(exc) if isinstance(exc, Rejected) else "handoff_failed"}), file=sys.stderr)
        return 1
    print(encode(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
