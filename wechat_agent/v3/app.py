"""Composition and trusted operator API for the standalone application."""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import time

from . import (access, burst, clues, conversation, devices, evidence, features, follow_up,
               image_index, jobs, media, memory, participation, schedule_policy, share_sources,
               sharing, signals, speech, stickers, triggers, video, voice, watches)
from .actions import HANDLERS, Registry
from .agent import Kernel
from .budget import Budget
from .contracts import Message as Message
from .contracts import Rejected, Scope, identifier
from .delivery import Delivery
from .hooks import ContextHooks
from .planning import DEFAULT_HOOKS
from .render import image_bytes
from .runner import Runner
from .runtime import Intake
from .storage import Store, policy
from .turn import Turn


def clock_ms():
    return time.time_ns() // 1_000_000


class Application(Intake):
    def __init__(self, root: Path, *, provider, clock=clock_ms, renderer=image_bytes,
                 context_hooks=DEFAULT_HOOKS, budget=Budget(), web=None, merge_ms=burst.QUIET_MS,
                 extra_handlers=(), speech_service=None):
        self.budget = budget
        self.speech = speech_service
        handlers = Registry((*HANDLERS, *extra_handlers), availability={
            "share_media": lambda: getattr(self.web, "allow_media", False)
                             and getattr(self.provider, "supports_vision", False),
            "voice_input": lambda: voice.available(self.speech, "input"),
            "voice_output": lambda: voice.available(self.speech, "output"),
        })
        self.runner = Runner(handlers, Kernel(handlers.skills), ContextHooks(context_hooks),
                             {"watch_event": signals.execute, "follow_up": follow_up.execute},
                             {"voice": speech.prime, "ambient": speech.prime})
        super().__init__(Store(root), clock, merge_ms=merge_ms)
        self.provider = provider
        self.renderer = renderer
        self.web = web
        self.delivery = Delivery(self.store, clock)
        self.media = media.Library(self.store, clock)
        self.voice = voice.Inbox(self.store, clock, handlers.availability["voice_input"])

    def close(self):
        self.store.close()

    def device_status(self, scope, device):
        return devices.status(self, scope, device)

    def configure(self, scope: Scope, *, enabled: bool):
        with self.store.write() as db:
            access.configure(db, scope, enabled=enabled)

    def grant(self, scope, actor, caps):
        with self.store.write() as db:
            access.grant(db, scope, actor, caps)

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
            features.configure(db, scope.key, self.runner.kernel.skills, name, enabled)

    def skill_settings(self, scope):
        with self.store.read() as db:
            config = features.flags(db, scope.key)
            return {name: config.get(name, name not in features.OPTIONAL) for name in self.runner.kernel.skills}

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

    def save_sticker(self, scope, label, event, *, ordinal=1):
        stickers.save(self, scope, label, event, ordinal)

    def stickers(self, scope):
        with self.store.read() as db:
            return list(stickers.collection(db, scope.key))

    def remove_sticker(self, scope, label):
        with self.store.write() as db:
            return stickers.remove(db, scope.key, label)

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
            return memory.visible(db, scope.key, actor, shared=shared)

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

    def jobs(self, scope, actor):
        with self.store.read() as db:
            policy(db, scope.key)
            return jobs.owned(db, scope.key, actor)

    def preview(self, scope, actor, args):
        """Side-effect-free preview for a trusted control plane."""
        identifier(actor)
        with self.store.read() as db:
            old, job, _ = jobs.propose(db, scope.key, actor, args, self.clock())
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
            return jobs.command(db, scope.key, actor, key, args, self.clock())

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
                "AND c.policy=r.policy AND r.access=(SELECT revision FROM members WHERE s=r.s AND actor=r.actor)",
                (scope.key, run_id),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def register_due(self):
        with self.store.write() as db:
            return jobs.register_due(db, self.clock())

    def work_one(self, *, lane=None):
        turn = Turn(self.store, self.clock, self.provider, self.budget, self.renderer, self.web, self.speech)
        return self.runner.step(turn, lane=lane)
