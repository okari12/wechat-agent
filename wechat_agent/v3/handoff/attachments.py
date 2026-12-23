"""Import pre-staged images from distinct conversation roots. No original is moved."""

import json
import os
import stat
from hashlib import sha256
from pathlib import Path

from .. import backup
from ..contracts import Rejected, digest
from ..media import library as media


def _directory(path):
    attrs = path.lstat()
    return stat.S_ISDIR(attrs.st_mode) and not getattr(attrs, "st_file_attributes", 0) & 0x400


def roots(scopes, configured):
    found = {}
    for scope, value in configured.items():
        path = Path(value)
        if scope not in scopes or not path.is_absolute() or path.parent == path or not _directory(path):
            raise Rejected("invalid_media_root")
        path = path.resolve(strict=True)
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in found.values()):
            raise Rejected("overlapping_media_roots")
        found[scope] = path
    return found


def _read(root, value, left):
    if not root or not isinstance(value, str) or not value or len(value) > 4096:
        raise Rejected("missing_image")
    relative = (root / value).relative_to(root)
    if not relative.parts or ".." in relative.parts:
        raise Rejected("invalid_image")
    path = root
    for part in relative.parts[:-1]:
        path = path / part
        if not _directory(path):
            raise Rejected("unsafe_directory")
    path = path / relative.name
    info = backup._regular(path)
    if not 0 < info.st_size <= min(left, media.MAX_BYTES):
        raise Rejected("invalid_size")
    with path.open("rb") as stream:
        if not os.path.samestat(os.fstat(stream.fileno()), info):
            raise Rejected("changed_file")
        raw = stream.read(info.st_size + 1)
        if len(raw) != info.st_size or os.fstat(stream.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise Rejected("changed_file")
    mime, _ = media.inspect_bytes(raw)
    return raw, mime


def _slots(row):
    if row["msg_type"] == "image":
        return [row["media_path"]], False
    raw, expected = row["handles"], row["expected"]
    if not raw or len(raw) > 131072 or type(expected) is not int or expected < 1:
        return [], True
    try:
        entries = json.loads(raw)
    except (ValueError, RecursionError):
        return [], True
    if not isinstance(entries, list) or len(entries) > expected:
        return [], True
    paths = [entry[1] if type(entry) is list and len(entry) == 2 else "" for entry in entries[:24]]
    return paths + [""] * (min(expected, 24) - len(paths)), expected > 24


def _copy(t, root, destination, event, paths, truncated):
    left = media.MAX_BATCH
    held = truncated
    for ordinal, path in enumerate(paths, 1):
        try:
            raw, mime = _read(root, path, left)
        except (OSError, ValueError, OverflowError):
            sha, state, held = "", "missing", True
        else:
            left -= len(raw)
            sha, state = sha256(raw).hexdigest(), "ready"
            if t.db.execute(
                "INSERT OR IGNORE INTO media_files VALUES(?,?,?,?,?)", (t.s, sha, len(raw), mime, t.now)
            ).rowcount:
                with media._path(destination, t.s, sha).open("xb") as stream:
                    stream.write(raw)
        t.db.execute(
            "INSERT INTO media(s,event,ordinal,part,ticket,expires,state,sha,generation,incomplete) "
            "VALUES(?,?,?,?,?,0,?,?,0,?)",
            (t.s, event, ordinal, str(ordinal), digest(t.s, event, ordinal), state, sha, truncated),
        )
    return "held:incomplete_media" if held else "imported"


def transfer(t, root, destination):
    records = t.source.execute(
        "SELECT n.event_id,n.msg_type,n.media_path,f.expected,f.handles FROM normalized_messages n "
        "LEFT JOIN forward_media f USING(event_id) WHERE n.scope_id=? "
        "AND (n.msg_type='image' OR f.expected IS NOT NULL) ORDER BY n.id",
        (t.old,),
    )
    for row in records:
        eid = row["event_id"]
        event = t.event(eid)
        key = event["key"] if event else ""
        table = "forward_media" if row["expected"] is not None else "media_path"
        if not event or event["kind"] not in ("image", "card"):
            outcome = "held:missing_event"
        elif event["excluded"]:
            outcome = "excluded"
        elif t.db.execute("SELECT 1 FROM media WHERE s=? AND event=?", (t.s, key)).fetchone():
            outcome = "held:duplicate_media"
        else:
            paths, truncated = _slots(row)
            outcome = _copy(t, root, destination, key, paths, truncated)
        t.note(table, eid, row, key, outcome)
