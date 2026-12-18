"""Offline V2 → V3 handoff. The only public result is a sealed inspection copy."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import access, backup
from ..contracts import Rejected, Scope
from ..storage import Store
from . import attachments, evidence, history, permissions
from .source import Transfer, binding, initialize, snapshot


def _load(source, store, *, scopes, now, personas, quotes, media_roots=None):
    scopes = tuple(scopes)
    if (
        not scopes
        or not all(isinstance(scope, Scope) for scope in scopes)
        or len({scope.peer for scope in scopes}) != len(scopes)
        or type(now) is not int
        or not 0 < now < 4_102_444_800_000
    ):
        raise Rejected("invalid_binding")
    roots = attachments.roots(scopes, media_roots or {})
    with snapshot(source) as old, store.write() as db:
        initialize(db)
        for scope in scopes:
            row = binding(old, scope)
            t = Transfer(old, db, scope, now)
            permissions.transfer(t, row, personas)
            history.transfer(t)
            attachments.transfer(t, roots.get(scope), store.root)
            evidence.transfer(t, quotes)
            if not row["enabled"]:
                access.configure(db, scope, enabled=False)
        return db.execute("SELECT COUNT(*) FROM migration_sources WHERE outcome LIKE 'held:%'").fetchone()[0]


def prepare(source, target, *, scopes, now, personas=None, quotes=None, media_roots=None):
    with TemporaryDirectory(prefix=".handoff-", dir=Path(target).parent) as folder:
        with closing(Store(Path(folder))) as store:
            held = _load(
                source,
                store,
                scopes=scopes,
                now=now,
                personas=personas or {},
                quotes=quotes or {},
                media_roots=media_roots,
            )
        return {**backup.capture(folder, target), "held": held}
