"""Opt-in account bridge. The host decides which stable peer IDs are enabled."""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing

import httpx

from wechat_agent.v3.contracts import Rejected, Scope, digest, identifier, identity
from wechat_agent.v3.delivery import transfer
from wechat_agent.v3.delivery.device import Device, acknowledge, receipt_body
from wechat_agent.v3.delivery.directory import snapshot

from .bridge import Bridge, Loop
from .inbound import check_account


def _name(value):
    name = value.strip() if isinstance(value, str) else ""
    return name if name.isprintable() and len(name) <= 128 else ""


class Groups(Loop):
    def __init__(self, root, http, account, device, chat, *, desktop=None, export=None, voice=None,
                 auto_switch=False):
        if auto_switch and not desktop:
            raise Rejected("duplex_required")
        self.auto_switch = auto_switch
        self._last_turn = ""
        self.account, self.device = identifier(account), identifier(device)
        self.root, self.http, self.chat = root, http, chat
        self.instance = identity()
        self.headers = {"X-V3-Binding": digest("directory", account, device)}
        self.desktop, self.export, self.voice = desktop, export, voice
        self._receipt_check = 0
        self.rooms = {}
        self.names = {}
        self._next = 0

    def refresh(self):
        self._next = 0
        for bridge in self.rooms.values():
            bridge.refresh()

    def _snapshot(self, refresh):
        check_account(self.chat, self.account)
        names = self.names
        body = {"protocol": 3, "instance": self.instance}
        if refresh or time.monotonic() >= self._next:
            rows = self.chat.get_groups()
            if not isinstance(rows, (list, tuple)) or any(not isinstance(g, dict) for g in rows):
                raise Rejected("group_unavailable")
            groups = [{"peer": g.get("username"), "name": _name(g.get("name"))} for g in rows]
            names = snapshot(groups)
            check_account(self.chat, self.account)
            body["groups"] = groups
        return names, body

    def _lookup(self, refresh):
        try:
            names, body = self._snapshot(refresh)
        except Rejected:
            raise
        except Exception:  # noqa: BLE001 - Do not forward native SDK details across the adapter boundary.
            raise Rejected("group_unavailable") from None
        if self.auto_switch:
            body["outbox"] = True
        response = self.http.post("groups", json=body, headers=self.headers)
        response.raise_for_status()
        result = response.json()
        enabled = result.get("enabled") if isinstance(result, dict) else None
        if not isinstance(enabled, list) or len(enabled) > len(names):
            raise Rejected("invalid_enrollment")
        active, due = {}, set()
        for row in enabled:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("peer"), str)
                or row["peer"] not in names
                or row["peer"] in active
                or (self.auto_switch and type(row.get("pending")) is not bool)
                or not isinstance(row.get("generation"), str)
                or not re.fullmatch("[0-9a-f]{32}", row["generation"])
            ):
                raise Rejected("invalid_enrollment")
            active[row["peer"]] = row["generation"]
            if self.auto_switch and row["pending"]:
                due.add(row["peer"])
        if "groups" in body:
            self._next = time.monotonic() + 10
        return names, active, due

    def _open(self, peer, generation):
        scope = Scope(self.account, "group", peer)
        title = self.names[peer]
        device = Device(self.root, self.http, scope, self.device)
        device.instance = self.instance
        device.generation = generation
        try:
            desktop = self.desktop(scope, title) if self.desktop and title and not title.endswith("@chatroom") else None
            return Bridge(
                device,
                self.chat,
                desktop,
                export_factory=self.export(title) if self.export else None,
                voice_factory=self.voice,
            )
        except BaseException:
            device.close()
            raise

    def _closed_receipts(self):
        """Reconcile interrupted submissions even if a room is no longer enrolled."""
        journal = self.root / "v3-device.sqlite3"
        if journal.is_symlink() or not journal.is_file():
            return 0
        with closing(sqlite3.connect(journal, isolation_level=None)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wx_generation'").fetchone():
                return 0
            pending = db.execute(
                "SELECT b,attempt,result FROM submissions JOIN wx_generation USING(b) "
                "WHERE owner=? AND generation!='' AND acknowledged=0 ORDER BY submissions.rowid LIMIT 32",
                (self.headers["X-V3-Binding"],),
            ).fetchall()
            open_bindings = {b.device.binding for b in self.rooms.values()}
            errors = 0
            for binding, attempt, result in pending:
                if binding in open_bindings:
                    continue
                try:
                    response = self.http.post(
                        "outbox/receipt",
                        headers={"X-V3-Binding": binding},
                        json=receipt_body(db, binding, attempt, result),
                    )
                    response.raise_for_status()
                    acknowledge(db, binding, attempt, result, response.json()["state"])
                except (httpx.HTTPError, ValueError, KeyError):
                    errors += 1
            return errors

    def _retire(self, peer):
        bridge = self.rooms.pop(peer)
        self._receipt_check = 0
        try:
            bridge.close()
        finally:
            bridge.device.close()

    def close(self):
        for peer in tuple(self.rooms):
            self._retire(peer)

    def _foreground(self, readable, due, counts):
        """One attempt per tick, rotating past blocked rooms as well as successful sends."""
        if (self.root / "v3-recording-open").exists():
            return "input_unavailable"
        if any(b.media.using_desktop for b in self.rooms.values()):
            return "reading_media"
        for peer in sorted(readable, key=lambda p: (p <= self._last_turn, p)):
            bridge = self.rooms[peer]
            try:
                # A receipt replay, cancellation or group disable may have invalidated the directory hint.
                send = peer in due and bridge.device.post("outbox/pending", {}).get("pending") is True
                if not send and not (bridge.media.needs_ui and transfer.preview_pending(bridge.device)):
                    continue
                self._last_turn = peer
                state = bridge.desktop.state(switch=True)
                # Retire the previous foreground heartbeat before the next room can claim.
                for prior, status in readable.items():
                    if prior != peer and status == "ready":
                        other = self.rooms[prior]
                        other.publish_desktop(other.desktop.state())
                return bridge.foreground_turn(state, send=send)
            except (httpx.HTTPError, ValueError, KeyError, sqlite3.Error, OSError):
                bridge.refresh()
                counts["errors"] += 1
                self._last_turn = peer
                return "desktop_unavailable"
        return "managed"

    def tick(self, *, refresh=False):
        try:
            names, active, due = self._lookup(refresh)
        except Exception as exc:
            self.refresh()
            reason = None
            if isinstance(exc, Rejected):
                reason = "wrong_account" if str(exc) == "wrong_account" else "group_unavailable"
            for bridge in self.rooms.values():
                bridge.pause(reason)
            raise
        for peer, bridge in list(self.rooms.items()):
            if bridge.device.generation != active.get(peer) or names[peer] != self.names[peer]:
                self._retire(peer)
        self.names = names
        counts = {"active": len(active), "errors": 0, "blocked": 0, "receipts": 0, "uploaded": 0}
        readable = {}
        for peer, generation in active.items():
            try:
                if peer not in self.rooms:
                    self.rooms[peer] = self._open(peer, generation)
                bridge = self.rooms[peer]
                busy = any(other.media.using_desktop for other in self.rooms.values() if other is not bridge)
                if self.desktop and (self.root / "v3-recording-open").exists():
                    busy = True
                result = bridge.tick(desktop_busy=busy, cache_allowed=len(active) == 1, defer_ui=self.auto_switch)
                if bridge.desktop and result["read"] == "ok":
                    readable[peer] = result["desktop"]
                for key in ("blocked", "receipts", "uploaded"):
                    counts[key] += result[key]
                counts["errors"] += int(result["read"] != "ok")
            except (httpx.HTTPError, ValueError, KeyError, sqlite3.Error, OSError):
                if peer in self.rooms:
                    self.rooms[peer].refresh()
                counts["errors"] += 1
        if time.monotonic() >= self._receipt_check:
            counts["receipts"] += self._closed_receipts()
            self._receipt_check = time.monotonic() + 10
        desktop = "managed" if self.desktop else "receive_only"
        if self.auto_switch:
            desktop = self._foreground(readable, due, counts)
        return dict(read="ok", desktop=desktop, **counts)
