"""Single export lane. Native SDK handles and SQLite connections belong to the worker thread."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event

from wechat_agent.v3.delivery.device import Device


class MediaPump:
    def __init__(self, device, factory, *, voice=False):
        self.voice = voice
        self.device, self.factory = device, factory
        self.cancel = Event()
        self.future = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wx-media")

    @property
    def busy(self):
        return self.future is not None and not self.future.done()

    @property
    def needs_ui(self):
        return getattr(self.factory, "needs_ui", False)

    @property
    def using_desktop(self):
        return self.busy and self.needs_ui

    def _transfer(self, lease):
        source = self.device
        with Device(source.path.parent, source.http, source.scope, source.device) as copy:
            copy.lease = lease
            copy.generation = source.generation

            def export(key, paths):
                if self.cancel.is_set():
                    return None
                handle = self.factory(copy, self.cancel) if self.factory else nullcontext(None)
                try:
                    with handle as capture:
                        files = capture(key, paths) if capture else {}
                        return None if self.cancel.is_set() else files
                except Exception:  # noqa: BLE001 - native SDK failures must not stop intake
                    return None

            if self.voice:
                copy.upload_voice(export)
            else:
                if copy.files_pending():
                    copy.upload_files(export)
                else:
                    copy.upload_media(export)

    def finish(self, *, timeout=None):
        if self.future:
            self.future.result(timeout=timeout)
            self.future = None

    def advance(self):
        if self.busy:
            return
        try:
            self.finish()
        except Exception:  # noqa: BLE001 - native SDK failures must not stop intake
            # Per-source attempts persist. A failed transfer must not stop ordinary intake.
            self.future = None
            return
        pending = bool(self.factory) if self.voice else self.device.media_pending() or self.device.files_pending()
        if pending:
            self.cancel.clear()
            self.future = self.executor.submit(self._transfer, self.device.lease)

    def close(self):
        self.cancel.set()
        self.executor.shutdown(wait=True, cancel_futures=True)
