"""Own single-use generated files until the enclosing event's outbound write commits."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable

from wechat_agent.types import OutboundItem

_files: ContextVar[dict | None] = ContextVar("generated_media", default=None)


@contextmanager
def pending(db):
    paths = {}
    token = _files.set(paths)

    def discard():
        for path, _ in paths.values():
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        paths.clear()

    try:
        yield
    finally:
        _files.reset(token)
        if paths:
            db.after_rollback(discard)
            db.after_commit(discard)


def track(path: Path, allowed: Callable[[], bool]):
    """Only for a unique file freshly rendered locally. Never track inputs or shared cache files."""
    paths = _files.get()
    if paths is not None:
        paths[path.name] = (path, allowed)


def before_queue(db, items):
    """Recheck access before packing. Transfer ownership only on successful commit."""
    paths = _files.get()
    if not paths:
        return items
    names = {item.media_file for item in items if item.kind == "image" and item.media_file in paths}
    if not names:
        return items
    if not all(paths[name][1]() for name in names):
        return (OutboundItem(text="本群已关闭该功能，本次图片未发送。"),)

    def keep():
        for name in names:
            paths.pop(name, None)

    db.after_commit(keep)
    return items
