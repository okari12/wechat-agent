"""Give local revisions a reproducible fingerprint without publishing paths or diffs."""

from hashlib import sha256


def fingerprint(root, entries):
    stamp = sha256(b"golden-source-v1")
    for entry in sorted(set(filter(None, entries))):
        path = root / entry
        stamp.update(entry.encode("utf-8") + b"\0")
        if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
            raise ValueError("unsupported_source_link")
        if not path.is_file():
            stamp.update(b"removed\0")
            continue
        stamp.update(sha256(path.read_bytes()).digest())
    return stamp.hexdigest()
