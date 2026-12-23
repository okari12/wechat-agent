"""Foreground adapter loop. The transport may use TLS or an authenticated local tunnel."""
from __future__ import annotations

import sqlite3
import ssl
import time
from urllib.parse import urlsplit

import httpx

from wechat_agent.v3.activity.trace_detail import foreground
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.devices import READ_STATES

from ..managed import CacheRetention
from .inbound import Inbox, check_account
from .media_worker import MediaPump


def _foreground():
    try:
        import win32gui

        hwnd = win32gui.GetForegroundWindow()
        kind = win32gui.GetClassName(hwnd)
        title = win32gui.GetWindowText(hwnd) if kind == "#32770" or kind.startswith("Qt") else ""
        return "fg=" + foreground(kind, title)
    except Exception:  # noqa: BLE001 - a transient window must not break a heartbeat
        return ""


def client_for(endpoint, token, *, ca=None):
    if not token.isascii() or not token.isprintable() or not 32 <= len(token.strip()) <= 256:
        raise ValueError("invalid_token")
    url = urlsplit(endpoint)
    if (not url.hostname or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment
            or "\\" in endpoint or any(ch.isspace() for ch in endpoint)
            or not (url.scheme == "https" or
                    (url.scheme == "http" and url.hostname == "127.0.0.1" and url.port and not ca))):
        raise ValueError("invalid_endpoint")
    tls = ssl.create_default_context(cafile=ca) if ca else True
    return httpx.Client(base_url=f"{url.scheme}://{url.netloc}/v3/",
                        headers={"Authorization": "Bearer " + token},
                        timeout=httpx.Timeout(10.0, connect=4.0), trust_env=False,
                        verify=tls, follow_redirects=False)


class Loop:
    def run(self, stop, *, notify, interval=1.0):
        delay, prior = interval, None
        try:
            while not stop.is_set():
                try:
                    result = self.tick()
                    state = {k: result[k] for k in ("read", "desktop", "blocked", "receipts")}
                    if "active" in result:
                        state.update(active=result["active"], errors=result["errors"])
                    if "cache" in result:
                        state["cache"] = result["cache"]
                    delay = interval if result["read"] == "ok" else min(10, 2 * delay)
                except httpx.HTTPStatusError as exc:
                    self.refresh()
                    status = exc.response.status_code
                    state = {"gateway": {401: "unauthorized", 403: "disabled", 409: "conflict"}.get(
                        status, "unavailable")}
                    delay = min(30, 2 * delay)
                except Rejected as exc:
                    self.refresh()
                    state = {"read": str(exc) if str(exc) in READ_STATES else "history_unavailable"}
                    delay = min(30, 2 * delay)
                except (httpx.HTTPError, ValueError, KeyError, sqlite3.Error, OSError):
                    self.refresh()
                    state = {"gateway": "unavailable"}
                    delay = min(30, 2 * delay)
                if state != prior:
                    notify(state)
                    prior = state
                stop.wait(delay)
        finally:
            self.close()


class Bridge(Loop):
    """One cursor, one device and one UI thread. No service state lives in the GUI driver."""

    def __init__(self, device, chat, desktop=None, *, export_factory=None, voice_factory=None):
        self.device, self.desktop = device, desktop
        self.inbox = Inbox(device, chat)
        self.retention = CacheRetention(device.path.parent, device.scope.account) if desktop else None
        self.media = MediaPump(device, export_factory)
        self.voice = MediaPump(device, voice_factory, voice=True)
        self._last = None
        self._next = 0

    def refresh(self):
        self._next = 0

    def _heartbeat(self, read, desktop):
        data = (read, desktop, self.inbox.rejected, self.device.counters())
        if self._last != data or time.monotonic() >= self._next:
            detail = _foreground() if desktop in ("unfocused", "wrong_window", "window_unavailable") else ""
            valid = self.device.heartbeat(read=read, desktop=desktop, rejected=self.inbox.rejected,
                                          **({"detail": detail} if detail else {}))
            if self.device.yield_preview:
                self.media.cancel.set()
            self._next = time.monotonic() + min(1 if desktop == "reading_media" else 10, valid / 3000)
            self._last = data

    def pause(self, reason):
        self.media.cancel.set()
        self.voice.cancel.set()
        if reason and self.device.lease:
            try:
                self._heartbeat(reason, "desktop_unavailable")
            except (httpx.HTTPError, ValueError, sqlite3.Error, KeyError):
                self.refresh()

    def _idle_cache(self):
        if not self.retention or self.device.yield_preview or self.media.busy or self.voice.busy:
            return None
        try:
            if (not (self.retention.local / "cache-retention.json").is_file()
                    or self.device.media_pending() or any(self.device.counters().values())):
                return None
            chat = self.inbox.chat
            check_account(chat, self.device.scope)
            return self.retention.step(getattr(chat, "account_dir", None))
        except Exception:  # noqa: BLE001 - native SDK failures must not stop intake
            # Cleanup is optional. Never log a file name or stop message intake on failure.
            return {"errors": 1}

    def _deliver(self):
        formats = tuple(name for name, flag in (("voice", "play_voice"), ("video", "video_enabled"),
                                                ("original_image", "original_enabled"), ("forward_bundle", "staging_chat"),
                                                ("native_media", "original_enabled"),
                                                ("file", "file_enabled"), ("addressing", "address_enabled"))
                        if getattr(self.desktop, flag, False))
        return self.device.poll(self.desktop.ready, self.desktop.submit, formats=formats)

    def publish_desktop(self, state):
        self._heartbeat("wrong_account" if state == "wrong_account" else "ok", state)

    def foreground_turn(self, state, *, send):
        """Only called by a directory with the exclusive UI turn and verified work."""
        self.publish_desktop(state)
        if state == "ready":
            if send:
                self._deliver()
            elif self.desktop.ready():
                self.media.advance()
            state = "reading_media" if self.media.using_desktop else self.desktop.state()
            self.publish_desktop(state)
        return state

    def tick(self, *, desktop_busy=False, cache_allowed=True, defer_ui=False):
        read = "ok"
        if self.device.counters()["receipts"]:
            # A native quote may refer to a confirmation whose HTTP response was lost.
            self.device.reconcile()
        try:
            self.inbox.scan()
        except Rejected as exc:
            read = str(exc) if str(exc) in READ_STATES else "history_unavailable"
        except sqlite3.Error:
            read = "storage_failure"
        except Exception:  # noqa: BLE001 - native SDK failures must not stop intake
            read = "history_unavailable"
        if read != "ok":
            self.media.cancel.set()
            self.voice.cancel.set()
        desktop = "receive_only"
        if self.desktop is not None and (desktop_busy or self.media.using_desktop):
            desktop = "reading_media"
        elif self.desktop is not None:
            desktop = self.desktop.state() if read == "ok" else "desktop_unavailable"
        self._heartbeat(read, desktop)
        uploaded, delivery, cache = 0, None, None
        if read == "ok":
            uploaded = self.device.upload()
            if desktop == "ready" and not defer_ui:
                delivery = self._deliver()
                if cache_allowed and not uploaded and delivery is None:
                    cache = self._idle_cache()
            self.voice.advance()
            if (not desktop_busy and desktop != "reading_media" and not self.media.busy
                    and not (defer_ui and self.media.needs_ui)
                    and not getattr(self.desktop, "recording_unresolved", False)):
                self.media.advance()
            if self.desktop and self.media.using_desktop:
                desktop = "reading_media"
        self._heartbeat(read, desktop)
        return {"read": read, "desktop": desktop, "uploaded": uploaded, "delivery": delivery,
                **self.device.counters(), **({"cache": cache} if cache else {})}

    def close(self):
        self.voice.close()
        self.media.close()
        if self.device.lease:
            try:
                self.device.heartbeat(read="stopped", desktop="stopped", rejected=self.inbox.rejected)
            except (httpx.HTTPError, sqlite3.Error, ValueError, KeyError):
                pass
