"""Bounded, process-local source snapshots and single-flight reads of public links.

A transfer needs an exact media policy. An analysis can use the frames prepared
by a transfer, never the other way round. Caller questions, vision answers and
card-only fallbacks never enter this store.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from urllib.parse import urlsplit

from wechat_agent.observability import span
from wechat_agent.tools import share_policy
from wechat_agent.tools.share_source import Target, host_matches
from wechat_agent.types import OutboundItem

_MAX_ENTRIES = 256
_MAX_BYTES = 160 * 1024 * 1024


@dataclass(frozen=True)
class Attachment:
    kind: str
    path: Path


@dataclass(frozen=True)
class Entry:
    created: float
    ttl: float
    policy: tuple | None
    text: str
    record: dict | None
    media: tuple[Attachment, ...]

    def copy_record(self):
        return deepcopy(self.record)


def _link(src: Path, dest: Path):
    if src.is_symlink() or not src.is_file():
        raise FileNotFoundError
    try:
        os.link(src, dest)
    except OSError:
        with src.open("rb") as source, dest.open("xb") as target:
            try:
                shutil.copyfileobj(source, target)
            except OSError:
                dest.unlink(missing_ok=True)
                raise


def materialize(media_dir, media):
    """Each delivery owns its paths. A failed copy rolls back the whole batch."""
    if not media:
        return ()
    files = []
    try:
        media_dir.mkdir(parents=True, exist_ok=True)
        for item in media:
            name = f"share_{uuid.uuid4().hex}{item.path.suffix}"
            _link(item.path, media_dir / name)
            files.append(OutboundItem(kind=item.kind, media_url=f"/wechat/agent/media/{name}", media_file=name))
        return tuple(files)
    except OSError:
        for item in files:
            (media_dir / item.media_file).unlink(missing_ok=True)
        return None


def publish_files(work, root, media, share, published):
    """Only promote files created by this job. Never overwrite an earlier delivery."""
    mapping = {}
    paths = (share or {}).get("image_paths") or []
    names = {i.media_file for i in media if i.media_file}
    names.update(Path(p).name for p in paths if Path(p).parent == work)
    for name in names:
        if Path(name).name != name:
            raise ValueError("invalid attachment")
        src = work / name
        if src.is_symlink():
            raise ValueError("symlink attachment")
        if not src.is_file():
            if (root / name).exists():
                raise ValueError("foreign attachment")
            continue
        dest = root / name
        try:
            os.link(src, dest)
        except FileExistsError:
            dest = root / f"share_{uuid.uuid4().hex}{src.suffix}"
            os.link(src, dest)
        published.append(dest)
        mapping[name] = dest
    items = tuple(OutboundItem(kind=item.kind, text=item.text, media_file=mapping[item.media_file].name,
                               media_url="/wechat/agent/media/" + mapping[item.media_file].name)
                  if item.media_file in mapping else item for item in media)
    if share and paths:
        share = dict(share)

        def relocated(value):
            p = Path(value)
            return str(mapping[p.name]) if p.parent == work and p.name in mapping else value

        share["image_paths"] = [relocated(p) for p in paths]
        if share.get("keyframe_sheet"):
            share["keyframe_sheet"] = relocated(share["keyframe_sheet"])
    return items, share


def _prune(directory, protected):
    candidates = []
    total = 0
    cutoff = time.time() - 3600
    for item in directory.iterdir():
        if not item.name.startswith("c_") or item.is_symlink() or not item.is_file():
            continue
        try:
            st = item.stat()
            if item not in protected and st.st_mtime < cutoff:
                item.unlink(missing_ok=True)
                continue
            total += st.st_size
            if item not in protected:
                candidates.append((st.st_mtime, st.st_size, item))
        except OSError:
            continue
    for _, size, item in sorted(candidates):
        if total <= _MAX_BYTES:
            return
        item.unlink(missing_ok=True)
        total -= size
    if total > _MAX_BYTES:
        raise ValueError("snapshots exceed cache capacity")


def _snapshot(record, items, media_dir, root):
    """Make an independent preview set before the temporary job directory is removed."""
    rec = deepcopy(record)
    previews = (rec or {}).get("image_paths") or []
    sheet = (rec or {}).get("keyframe_sheet")
    if not items and not previews and not sheet:
        return rec, ()
    directory = (root or media_dir) / "url_cache"
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("unexpected cache link")
    mapping = {}

    def keep(path):
        src = Path(path)
        if src.parent != media_dir or not src.name:
            raise ValueError("unexpected media path")
        if src not in mapping:
            dst = directory / f"c_{uuid.uuid4().hex}{src.suffix}"
            _link(src, dst)
            mapping[src] = dst
        return mapping[src]

    try:
        files = tuple(Attachment(i.kind, keep(media_dir / i.media_file)) for i in items)
        if previews:
            rec["image_paths"] = [str(keep(p)) for p in previews]
        if sheet:
            rec["keyframe_sheet"] = str(keep(sheet))
        _prune(directory, set(mapping.values()))
        return rec, files
    except Exception:
        for path in mapping.values():
            path.unlink(missing_ok=True)
        raise


_LOCK = threading.Lock()
_ENTRIES: OrderedDict[str, Entry] = OrderedDict()
_FLIGHTS: dict[str, threading.Event] = {}


def clear():
    with _LOCK:
        _ENTRIES.clear()
        for ready in _FLIGHTS.values():
            ready.set()
        _FLIGHTS.clear()


def _fresh(target, ttl):
    key = share_policy.key(target.cache_key)
    entry = _ENTRIES.get(key)
    if entry and 0 <= time.time() - entry.created < min(entry.ttl, ttl):
        _ENTRIES.move_to_end(key)
        return entry
    return None


def previews_available(record):
    if not record:
        return True
    paths = record.get("image_paths") or []
    if record.get("keyframe_sheet"):
        paths = [*paths, record["keyframe_sheet"]]
    return all(not Path(path).is_symlink() and Path(path).is_file() for path in paths)


def lookup(url, ttl):
    address = Target.parse(url)
    if not address or not address.cache_key or ttl <= 0:
        return None
    with _LOCK:
        entry = _fresh(address, address.ttl(ttl))
    return entry.copy_record() if entry and previews_available(entry.record) else None


@dataclass
class Lease:
    address: Target
    ttl: float
    policy: tuple | None
    owner: threading.Event | None = None
    hit: Entry | None = None
    files: tuple = ()

    def save(self, text, record=None, *, media=(), media_dir=None, cache_root=None):
        if self.owner is None or not (text or media) or (record or {}).get("nsfw_blocked"):
            return
        address = self.address
        resolved = Target.parse(str((record or {}).get("url") or ""))
        if resolved and not resolved.cache_key:
            return
        try:
            copy, files = _snapshot(record, media, media_dir, cache_root)
        except (ValueError, OSError):
            return  # An optional cache failure must not cancel the original delivery.
        entry = Entry(time.time(), self.ttl, self.policy, text, copy, files)
        primary = share_policy.key(address.cache_key)
        keys = [primary]
        if (resolved and resolved.platform == address.platform
                and host_matches(urlsplit(address.url).hostname or "", "b23.tv", "xhslink.com")
                and resolved.identity.startswith(("xhs:", "bili:"))):
            keys.append(share_policy.key(resolved.cache_key))
        with _LOCK:
            if _FLIGHTS.get(primary) is not self.owner:
                return
            for key in keys:
                if key != primary and (key in _FLIGHTS or _fresh(resolved, self.ttl)):
                    continue
                _ENTRIES[key] = entry
                _ENTRIES.move_to_end(key)
            while len(_ENTRIES) > _MAX_ENTRIES:
                _ENTRIES.popitem(last=False)


@contextmanager
def acquire(address, ttl, *, policy=None, media_dir=None, max_wait=120.0):
    """Only lookup and reservation hold the mutex. Files and waiting are outside."""
    ttl = address.ttl(ttl)
    key = share_policy.key(address.cache_key)
    lease = Lease(address, ttl, policy)
    until = time.monotonic() + max_wait
    try:
        while key and ttl > 0:
            with _LOCK:
                entry = _fresh(address, ttl)
                if entry is None or (policy is not None and entry.policy != policy):
                    ready = _FLIGHTS.get(key)
                    if ready is None:
                        _FLIGHTS[key] = lease.owner = threading.Event()
                        break
                else:
                    ready = None
            if ready is not None:
                with span("wait", name="transfer" if media_dir else "interpret"):
                    if not ready.wait(max(0, until - time.monotonic())):
                        raise TimeoutError("link_wait")
                continue
            files = None
            if previews_available(entry.record):
                files = materialize(media_dir, entry.media) if media_dir is not None else ()
            if files is not None:
                lease.hit, lease.files = entry, files
                break
            with _LOCK:
                if _ENTRIES.get(key) is entry:
                    _ENTRIES.pop(key)
        yield lease
    finally:
        if lease.owner is not None:
            with _LOCK:
                if _FLIGHTS.get(key) is lease.owner:
                    _FLIGHTS.pop(key)
                lease.owner.set()
