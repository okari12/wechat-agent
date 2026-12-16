"""Stable opt-in entry for the existing Windows desktop supervisor.

This file and the pinned signers stay outside application updates. No package is
downloaded by this process. Only locally delivered signed files may be selected.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import time

if __package__:
    from . import release_package as package
else:
    import release_package as package


def _write(path, state):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as out:
        json.dump(state, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def initialize(local, raw, target):
    home = local / "updates"
    if (home / "state.json").exists():
        raise FileExistsError("Desktop already initialized")
    slot = package.stage(raw, home / "slots", home / "allowed_signers", target=target, previous="0"*16, after=0)
    meta = package.verify(slot, home / "allowed_signers", target)
    (home / "inbox").mkdir(exist_ok=True)
    _write(home / "state.json", dict(active=target, serial=meta["serial"]))


def check_dependencies(slot):
    probe = """
import sys
sys.path.insert(0, sys.argv[1])
import delivery, managed, voice, winreg, win32gui, uiautomation, psutil
from PIL import Image
from wechatauto import MediaDownloader, WeChatDB
from wechatauto.db import Listener
from wechatauto.guia import WeChatGUI
from wechatauto.msgs.friend import FriendEmojiMessage
"""
    try:
        result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(slot)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=12, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class Host:
    def __init__(self, local):
        self.local_dir = local
        self.home = local / "updates"
        self.allowed = self.home / "allowed_signers"
        self.state = self.home / "state.json"
        self.slots = self.home / "slots"
        self.trial = False
        self._guard = threading.Lock()
        self._last_check = None
        self._stable = json.loads(package.read(self.state))
        current = self._stable["active"]
        if not package._id(current):
            raise package.InvalidRelease("Missing current build")
        self.slot = self.slots / current
        meta = package.verify(self.slot, self.allowed, current)
        if meta["serial"] != self._stable["serial"]:
            raise package.InvalidRelease("Wrong active sequence")
        self.target = self._stable.get("failed", "")
        self.status = "rolled_back" if self.target else "active"
        pending = self._stable.get("pending")
        if pending:
            self.target = pending["build"]
            # An unconfirmed launch is attempted once, even after a hard process exit.
            if not pending["attempted"] and 0 < pending["expires"] - time.time() <= 60:
                try:
                    self._candidate(self.target)
                    pending["attempted"] = True
                    _write(self.state, self._stable)
                    self.trial, self.status, self.slot = True, "trial", self.slots / self.target
                    return
                except (ValueError, OSError):
                    pass
            self._stable.pop("pending")
            self._stable["failed"] = self.target
            _write(self.state, self._stable)
            self.status = "rolled_back"

    def _candidate(self, target):
        if not package._id(target):
            raise package.InvalidRelease("Build")
        meta = package.verify(self.slots / target, self.allowed, target)
        if meta["previous"] != self._stable["active"] or meta["serial"] <= self._stable["serial"]:
            raise package.InvalidRelease("Sequence")
        return meta

    def fields(self, busy=False):
        state = "waiting" if busy and self.status == "staged" else self.status
        return {"updateBuild": self.target, "updateState": state}

    def _check(self, target):
        self.target = target
        path = self.home / "inbox" / (target + ".json")
        if not path.exists():
            self.status = "waiting"
            self._last_check = None
            return
        stamp = (target, path.stat().st_mtime_ns, path.stat().st_size)
        if stamp == self._last_check:
            return
        self._last_check = stamp
        slot = package.stage(package.read(path), self.slots, self.allowed, target=target,
                             previous=self._stable["active"], after=self._stable["serial"])
        self.status = "staged" if check_dependencies(slot) else "incompatible"

    def on_heartbeat(self, reply, *, busy=False):
        """Return True only after persisting a verified, server-authorized handoff."""
        offer = reply.get("adapterUpdate")
        if (reply.get("ok") is not True or reply.get("protocolCompatible") is not True
                or not isinstance(offer, dict) or not package._id(offer.get("target"))):
            return False
        target, action = offer["target"], offer.get("action")
        try:
            if self.trial:
                if target == self.slot.name and action == "confirm":
                    meta = self._candidate(target)
                    state = dict(active=target, serial=meta["serial"], previous=self._stable["active"])
                    with self._guard:
                        _write(self.state, state)
                        self._stable = state
                        self.trial, self.status, self.target = False, "active", ""
            elif busy or target == self.slot.name or target == self._stable.get("failed"):
                return False
            elif action == "check":
                self._check(target)
            elif action == "switch" and self.status == "staged" and self.target == target:
                self._candidate(target)
                pending = dict(build=target, attempted=False, expires=time.time() + 60)
                _write(self.state, dict(self._stable, pending=pending))
                return True
        except (OSError, ValueError):
            if not self.trial:
                self.status = "invalid"
        return False

    def _trial_timeout(self):
        with self._guard:
            if self.trial:
                # The existing supervisor reopens the last known good slot.
                os._exit(3)

    def run(self):
        if self.trial:
            timer = threading.Timer(85, self._trial_timeout)
            timer.daemon = True
            timer.start()
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(self.slot))
        runpy.run_path(str(self.slot / "adapter.py"), init_globals={"_release_host": self}, run_name="__main__")


if __name__ == "__main__":
    Host(Path(__file__).resolve().parent / ".local").run()
