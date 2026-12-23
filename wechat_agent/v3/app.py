"""Composition and trusted operator API for the standalone application."""
from __future__ import annotations

import json
import time
from dataclasses import asdict
from pathlib import Path

from .context import conversation, evidence
from .contracts import Message, Rejected, Scope, identifier
from .delivery import devices, wording
from .delivery.outbox import Delivery
from .documents.library import Library as FileLibrary
from .host.actions import HANDLERS, Registry
from .host.catalog import assemble
from .host.hooks import DEFAULT_HOOKS, ContextHooks
from .host.turn import Turn
from .intake import burst, interrupts, participation, references
from .intake.events import Intake
from .knowledge import memory, sharing
from .media import clips, image_index, speech, stickers, video, voice
from .media import library as media
from .persistence.storage import Store, policy
from .policy import access, features
from .policy.budget import Budget
from .recollection import clues, indexing
from .reporting.render import image_bytes
from .runner import Runner
from .scheduling import follow_up, jobs, signals, triggers, watches
from .scheduling import policy as schedule_policy
from .scheduling import receipts as schedule_receipts
from .web import sources as share_sources

__all__ = ["Application", "Message", "Scope", "clock_ms"]
_DEFAULT_BUDGET = Budget()


def clock_ms():
    return time.time_ns() // 1_000_000


class Application(Intake):
    def __init__(
        self,
        root: Path,
        *,
        provider,
        fast_provider=None,
        clock=clock_ms,
        renderer=image_bytes,
        context_hooks=DEFAULT_HOOKS,
        budget=_DEFAULT_BUDGET,
        web=None,
        merge_ms=burst.QUIET_MS,
        extra_handlers=(),
        speech_service=None,
        video_analyzer=None,
        native_read=None,
        verified_original_devices=(),
        sandbox=None,
        history_encoder=None,
        illustrator=None,
        mcp=None,
    ):
        self.extension = None
        if mcp is not None:
            from .mcp import Mount
            self.extension = mcp if isinstance(mcp, Mount) else Mount(mcp)
            extra_handlers = (*extra_handlers, *self.extension.handlers)
        self.verified_original_devices = frozenset(verified_original_devices)
        self.native_read = native_read
        self.budget = budget
        self.speech = speech_service
        self.video_analyzer = video_analyzer
        self.sandbox = sandbox
        self.illustrator = illustrator
        self.history_encoder = history_encoder
        handlers = Registry((*HANDLERS, *extra_handlers), availability={
            "grounded_memory": lambda: self.native_read is not None and self.native_read.actions,
            "hosted_image": lambda: self.native_read is not None and self.native_read.hosted_image is not None,
            "share_media": lambda: getattr(self.web, "allow_media", False)
                             and getattr(self.provider, "supports_vision", False),
            "illustrations": lambda: self.illustrator is not None and self.native_read is not None
                                      and self.native_read.actions and self.native_read.image_in,
            "sandbox": lambda: self.sandbox is not None and self.native_read is not None,
            "voice_input": lambda: voice.available(self.speech, "input"),
            "voice_output": lambda: voice.available(self.speech, "output"),
        })
        self.context_hooks = ContextHooks(context_hooks)
        self.runner = Runner(
            handlers,
            {"watch_event": signals.execute, "follow_up": follow_up.execute},
            {"voice": speech.prime, "ambient": speech.prime, "probe": interrupts.discard_probe,
             "event": references.resolve, "follow": references.resolve},
            assemble,
        )
        super().__init__(Store(root), clock, merge_ms=merge_ms, resolve_reply=schedule_receipts.route,
                         capture_request=schedule_receipts.capture)
        if self.extension:
            self.extension.install(self.store)
        self.provider = provider
        self.fast_provider = fast_provider
        self.renderer = renderer
        self.web = web
        self.delivery = Delivery(self.store, clock, notice=self._notice)
        self.clips = clips.Inbox(self.store, clock)
        self.media = media.Library(self.store, clock)
        self.files = FileLibrary(self.store, clock)
        self.voice = voice.Inbox(self.store, clock, handlers.availability["voice_input"])

    def close(self):
        self.store.close()

    def device_status(self, scope, device):
        return devices.status(self, scope, device)

    def configure(self, scope: Scope, *, enabled: bool):
        with self.store.write() as db:
            access.configure(db, scope, enabled=enabled)

    def grant(self, scope, actor, caps, *, denied=None):
        with self.store.write() as db:
            access.grant(db, scope, actor, caps, denied=denied)

    def exclude(self, scope, event):
        """Invalidate derived views immediately, while retaining the archived message."""
        s = scope.key
        with self.store.write() as db:
            policy(db, s)
            memory.exclude(db, s, event)
            image_index.exclude(db, s, event)
            db.execute("DELETE FROM share_cache WHERE s=? AND event=?", (s, event))

    def set_skill(self, scope, name, *, enabled):
        with self.store.write() as db:
            features.configure(db, scope.key, self.runner.actions.handlers, name, enabled)

    def skill_settings(self, scope):
        with self.store.read() as db:
            config = features.flags(db, scope.key)
            return {name: config.get(name, name not in features.OPTIONAL) for name in self.runner.actions.handlers}

    def set_participation(self, scope, **options):
        with self.store.write() as db:
            participation.configure(db, scope.key, self.clock(), **options)

    def participation(self, scope):
        with self.store.read() as db:
            return participation.status(db, scope.key, self.clock())

    def set_web(self, scope, *, enabled, browser=False, search=False, auto=False):
        with self.store.write() as db:
            share_sources.configure(db, scope.key, enabled=enabled, browser=browser, search=search, auto=auto)

    def video_settings(self, scope):
        with self.store.read() as db:
            return asdict(video.settings(db, scope.key))

    def set_video(self, scope, **changes):
        with self.store.write() as db:
            return video.configure(db, scope.key, **changes)

    def set_voice(self, scope, **settings):
        with self.store.write() as db:
            voice.configure(db, scope.key, **settings)

    def voice_settings(self, scope):
        with self.store.read() as db:
            return {**voice.usage(db, scope.key, self.clock()),
                    "input_available": voice.available(self.speech, "input"),
                    "output_available": voice.available(self.speech, "output")}

    def set_media(self, scope, *, enabled, indexing="off"):
        self.media.configure(scope, enabled=enabled, indexing=indexing)

    def set_history_index(self, scope, *, mode):
        with self.store.write() as db:
            indexing.configure(db, scope.key, mode=mode, available=self.history_encoder is not None)

    def save_sticker(self, scope, label, event, *, ordinal=1):
        stickers.save(self, scope, label, event, ordinal)

    def stickers(self, scope):
        with self.store.read() as db:
            return list(stickers.collection(db, scope.key))

    def remove_sticker(self, scope, label):
        with self.store.write() as db:
            return stickers.remove(db, scope.key, label)

    def set_group_access(self, scope, *, personas=None, repeat_reminders=None, defaults=None):
        """Host-only. Empty maps clear the whitelist or defaults. Omitted options stay unchanged."""
        with self.store.write() as db:
            conversation.set_group_access(db, scope.key, personas, repeat_reminders, defaults)

    def set_persona(self, scope, *, name, style, voice=""):
        with self.store.write() as db:
            conversation.configure(db, scope.key, name=name, style=style, voice=voice)

    def persona(self, scope):
        with self.store.read() as db:
            return conversation.persona(db, scope.key)

    def allow_profile(self, scope, *, enabled):
        with self.store.write() as db:
            sharing.allow(db, scope, enabled)

    def shared_profile(self, scope, actor):
        with self.store.read() as db:
            return sharing.profile(db, scope.key, actor)

    def profile_revisions(self, scope, actor):
        with self.store.read() as db:
            policy(db, scope.key)
            return dict(db.execute("SELECT field,revision FROM profile_fields WHERE s=? AND actor=?",
                                   (scope.key, identifier(actor))))

    def share_preference(self, source, target, actor, ref, **fields):
        """For the authenticated member control plane. Never accept actor or target from a model."""
        with self.store.write() as db:
            return sharing.publish(db, source, target, actor, ref, **fields)

    def withdraw_preference(self, scope, actor, field, *, revision):
        with self.store.write() as db:
            return sharing.withdraw(db, scope, actor, field, revision)

    def memories(self, scope, actor, *, shared=False):
        with self.store.read() as db:
            return memory.visible(db, scope.key, actor, shared=shared, now=self.clock())

    def watch_policy(self, scope):
        with self.store.read() as db:
            return watches.status(db, scope.key, self.clock())

    def set_watch_policy(self, scope, **options):
        with self.store.write() as db:
            watches.configure(db, scope.key, **options)

    def schedule_policy(self, scope):
        with self.store.read() as db:
            return schedule_policy.status(db, scope.key)

    def set_schedule_policy(self, scope, **options):
        with self.store.write() as db:
            schedule_policy.configure(db, scope.key, **options)

    @property
    def schedule_connection(self):
        return self.native_read.key if self.native_read else ""

    def jobs(self, scope, actor):
        with self.store.read() as db:
            policy(db, scope.key)
            return jobs.owned(db, scope.key, actor)

    def preview(self, scope, actor, args):
        """Side-effect-free preview for a trusted control plane."""
        identifier(actor)
        with self.store.read() as db:
            old, job, _ = jobs.propose(db, scope.key, actor, args, self.clock(), connection=self.schedule_connection)
            if not job:
                raise Rejected("invalid_preview")
            return {"zone": "Asia/Shanghai", "cron": triggers.stored(job.rule).cron(), "rule": job.rule,
                    "next_at": job.next_at if job.state == "active" and job.next_at > 0 else None, "state": job.state,
                    "ref": old.ref if old else None, "focus": job.focus, "period": job.period, "format": job.format, "text": job.text}

    def task_progress(self, scope, actor, job_id):
        with self.store.read() as db:
            return follow_up.progress(db, scope.key, actor, job_id)

    def run_job(self, scope, actor, ref, key):
        return self.manage(scope, actor, key, {"action": "run_now", "ref": ref})

    def manage(self, scope, actor, key, args):
        identifier(actor)
        with self.store.write() as db:
            return jobs.command(db, scope.key, actor, key, args, self.clock(), connection=self.schedule_connection)

    def set_recall(self, scope, *, mode, max_daily=100, timeout_ms=5000):
        with self.store.write() as db:
            clues.configure(db, scope.key, mode, max_daily, timeout_ms)

    def link_evidence(self, scope, actor, parent, child, relation):
        with self.store.write() as db:
            evidence.link(db, scope, actor, parent, child, relation)

    def report(self, scope, run_id):
        with self.store.read() as db:
            row = db.execute(
                "SELECT p.data FROM runs r JOIN reports p ON p.s=r.s AND p.id=r.report_id "
                "JOIN scopes c ON c.s=r.s WHERE r.s=? AND r.id=? AND c.enabled AND p.memory=c.memory "
                "AND NOT EXISTS(SELECT 1 FROM report_requests q WHERE q.s=r.s AND q.run=r.id AND q.detached) "
                "AND c.policy=r.policy AND r.access=(SELECT revision FROM members WHERE s=r.s AND actor=r.actor)",
                (scope.key, run_id),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def register_due(self):
        with self.store.write() as db:
            return jobs.register_due(db, self.clock())

    def _notice(self, s, device, packet, media=None):
        if self.fast_provider is None:
            return packet
        return wording.prepare(self._turn(), s, device, packet, media)

    def _turn(self):
        return Turn(
            self.store,
            self.clock,
            self.provider,
            self.budget,
            self.renderer,
            self.web,
            self.speech,
            self.native_read,
            self.sandbox,
            self.history_encoder,
            self.illustrator,
            self.context_hooks,
            self.extension,
            frozenset(s for s, _, fmt in self.verified_original_devices if fmt == "forward_bundle"),
            self.video_analyzer,
            self.fast_provider,
        )

    def work_one(self, *, lane=None):
        return self.runner.step(self._turn(), lane=lane)
