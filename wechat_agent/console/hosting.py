"""Own only management listeners, never the agent, scheduler, or desktop."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading

from .access import Access
from .server import STATIC, make_server

LOG = logging.getLogger(__name__)


def _config(home):
    path = home / "listen.json"
    if (home.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > 4096
            or (os.name != "nt" and (path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid()))):
        raise ValueError("Invalid console configuration")
    cfg = json.loads(path.read_text("utf-8"))
    if not isinstance(cfg, dict) or cfg.keys() - {"port", "mobile", "static"}:
        raise ValueError("Invalid settings")
    port = cfg.get("port")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid console port")
    static = Path(cfg.get("static", STATIC))
    if not static.is_absolute() or static.parts[-2:] != ("scripts", "console") or not static.is_dir():
        raise ValueError("Missing static directory")
    return cfg, static


def issue(cfg):
    home = cfg.data_dir / ".console"
    _config(home)
    return Access(home).ticket()


class Hosting:
    def __init__(self):
        self.listeners = []

    def add(self, listener):
        worker = threading.Thread(target=listener.serve_forever, args=(0.1,), daemon=True, name="agent-console")
        try:
            worker.start()
        except Exception:
            listener.server_close()
            raise
        self.listeners.append(listener)

    def close(self):
        while self.listeners:
            listener = self.listeners.pop()
            listener.shutdown()
            listener.server_close()


def start(runtime):
    def build():
        from .panel import OnlinePanel
        return OnlinePanel(runtime), Access(runtime.config.data_dir / ".console")

    return serve(runtime.config.data_dir / ".console", build)


def serve(home, build, *, control=None):
    hosting = Hosting()
    try:
        if not (home / "listen.json").is_file():
            return hosting
        cfg, static = _config(home)
        panel, access = build()
        hosting.add(make_server(panel, access, port=cfg["port"], static=static, control=control))
        if "mobile" in cfg:
            from .mobile import load
            relay = load(home, cfg["mobile"])
            hosting.add(make_server(panel, access, relay=relay, static=static, control=control))
    except Exception as exc:
        # Keep the main gateway alive even if the admin port is occupied.
        LOG.error("%s console unavailable (%s)", "Mobile" if hosting.listeners else "Online", type(exc).__name__)
    return hosting
