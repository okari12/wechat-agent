"""Single export lane. Native SDK handles and SQLite connections belong to the worker thread."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event

from wechat_agent.v3.delivery import transfer
from wechat_agent.v3.delivery.device import Device

from . import clips


class MediaPump:
    def __init__(self, device, factory, *, voice=False):
        self.voice = voice
        self.device, self.factory = device, factory
        self.cancel = Event()
        self.future = None
        self._using_ui = False
        self._missing = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wx-media")

    @property
    def busy(self):
        return self.future is not None and not self.future.done()

    @property
    def needs_ui(self):
        if self.busy:
            return self._using_ui
        if not getattr(self.factory, "needs_ui", False):
            return False
        if hasattr(self.factory, "local") and (clip := transfer.pending_clip(self.device)):
            return clip in self._missing
        self._missing.clear()
        return bool(self.device.media_pending() or self.device.files_pending())

    @property
    def using_desktop(self):
        return self.busy and self._using_ui

    def _transfer(self, lease):
        source = self.device
        with Device(source.path.parent, source.http, source.scope, source.device) as copy:
            copy.lease = lease
            copy.generation = source.generation
            clip = None if self.voice else transfer.pending_clip(copy)
            expected = self._missing.pop(clip, None) if self._using_ui else None

            def missing_video(chat, scope, row, full):
                # Only a proven disk miss can ask for a later exclusive UI turn.
                if not self._using_ui:
                    self._missing[clip] = clips.identity(full)
                    return None
                if expected is None or self.cancel.is_set():
                    return transfer.Unavailable("cancelled" if self.cancel.is_set() else "target_changed")
                return self.factory.fetch_clip(chat, scope, self.cancel, row, full)

            def export(key, paths):
                if self.cancel.is_set():
                    return None if self.voice else transfer.Unavailable("cancelled", retry=True)
                factory = self.factory
                if not self._using_ui or paths == ("video",):
                    factory = getattr(factory, "local", factory)
                handle = factory(copy, self.cancel) if factory else nullcontext(None)
                try:
                    with handle as capture:
                        if paths == ("video",) and hasattr(self.factory, "fetch_clip"):
                            if not clip or clip[1] != key:
                                return None
                            files = capture(key, paths, missing_video=missing_video, expected_clip=expected)
                            return transfer.Unavailable("cancelled") if self.cancel.is_set() else files
                        files = capture(key, paths) if capture else {}
                        if self.cancel.is_set():
                            return None if self.voice else transfer.Unavailable("cancelled", retry=True)
                        return files
                except TimeoutError:
                    return None if self.voice else transfer.Unavailable("timeout", retry=True)
                except Exception:  # noqa: BLE001 - native SDK failures must not stop intake
                    return None

            if self.voice:
                copy.upload_voice(export)
            elif clip:
                copy.upload_media(export)
            elif copy.files_pending():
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
        if not pending:
            self._missing.clear()
        else:
            self._using_ui = self.needs_ui
            self.cancel.clear()
            self.future = self.executor.submit(self._transfer, self.device.lease)

    def close(self):
        self.cancel.set()
        self.executor.shutdown(wait=True, cancel_futures=True)
