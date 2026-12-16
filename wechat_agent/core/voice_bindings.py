"""Private voice bindings outside the release tree, with a reversible legacy migration."""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from threading import RLock

_lock = RLock()


def binding_dir(config) -> Path:
    return config.voice_bindings_dir or config.data_dir / ".voices"


def _roots(config):
    roots = (binding_dir(config), config.personas_dir / ".voices")
    if any(d.is_symlink() or (d.exists() and not d.is_dir()) for d in roots):
        raise ValueError("音色目录必须是本机目录")
    return roots


def _paths(config, persona):
    if not isinstance(persona, str) or not re.fullmatch(r"[\w-]+", persona):
        raise ValueError("无效的人设名称")
    paths = tuple(d / (persona + ".txt") for d in _roots(config))
    if any(p.is_symlink() or (p.exists() and not p.is_file()) for p in paths):
        raise ValueError("音色绑定必须是普通文件")
    return paths


def binding_path(config, persona):
    """Resolve existing D bindings without writing to a release during a read."""
    current, legacy = _paths(config, persona)
    return legacy if not current.is_file() and legacy.is_file() else current


def _validate(voice):
    if not isinstance(voice, str) or not re.fullmatch(r"[\w-]{1,512}", voice):
        raise ValueError("无效的音色 ID")
    return voice


def _read(path):
    if path.stat().st_size > 4096:
        raise ValueError("无效的音色绑定")
    return _validate(path.read_text(encoding="utf8").strip())


def bound_voice(config, persona):
    with _lock:
        path = binding_path(config, persona)
        return _read(path) if path.is_file() else ""


def _write(path, value, *, new=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(value.encode("utf8"))
            f.flush()
            os.fsync(f.fileno())
            f.close()
            if new:
                # A simultaneous rebind must never be overwritten by an older migration.
                os.link(temp, path)
            else:
                temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def bind_voice(config, persona, voice):
    with _lock:
        current, legacy = _paths(config, persona)
        _validate(voice)
        # Fresh installations need no write permission on the release tree.
        if legacy.is_file() and legacy != current:
            previous = _read(legacy)
            _write(legacy, voice)
            try:
                _write(current, voice)
            except Exception:
                _write(legacy, previous)
                raise
        else:
            _write(current, voice)


def unbind_voice(config, persona):
    with _lock:
        current, legacy = _paths(config, persona)
        legacy.unlink(missing_ok=True)
        current.unlink(missing_ok=True)


def _inventory(config):
    names = {p.stem for folder in _roots(config) for p in folder.glob("*.txt")}
    return [_paths(config, key) for key in sorted(names)]


def is_bound(config, voice):
    """A cloud ID referenced by either generation must not be deleted."""
    with _lock:
        return any(p.is_file() and _read(p) == voice for pair in _inventory(config) for p in pair)


def migrate_bindings(config, *, restore_legacy=False, dry_run=False):
    """Validate both complete inventories first. Copy missing entries, never remove any."""
    with _lock:
        copies = []
        for current, legacy in _inventory(config):
            src, dst = (current, legacy) if restore_legacy else (legacy, current)
            old = _read(src) if src.is_file() else None
            new = _read(dst) if dst.is_file() else None
            if old and new and old != new:
                raise ValueError("音色绑定冲突，请核对数据目录与旧目录")
            if old and not new:
                copies.append((dst, old))
        if not dry_run:
            for dst, value in copies:
                _write(dst, value, new=True)
                if _read(dst) != value:
                    raise ValueError("音色副本校验失败")
        return len(copies)
