"""Composition root for the first standalone V3 flows."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
import time

from . import access, burst, clues, conversation, devices, evidence, features, image_index, jobs, media, memory, participation, proactive, share_sources, sharing, stickers
from .actions import Registry
from .agent import Kernel
from .budget import Budget
from . import follow_up, interrupts, schedule_policy, scheduled, signals, triggers, watches
from .contracts import Message as Message
from .contracts import Rejected, Scope, encode, identifier
from .delivery import Delivery, enqueue
from .hooks import ContextHooks
from .planning import DEFAULT_HOOKS, prepare
from .providers import failure_code
from .render import image_bytes
from .runtime import Deferred, Intake, MODEL_LIMIT, RUN_LIMIT, check_lease, claim_run, finish_run
from .storage import Store, policy, trace

MESSAGES = {
    "share_ambiguous": "请直接发链接或引用想让我读的那条分享。",
    "invalid_query": "请写出要公开搜索的关键词，不要包含私人信息。",
    "sticker_unavailable": "没有对应的表情，可以先问我有哪些表情。",
    "image_not_found": "没有找到能确定的图片，请引用原图或转发记录再问。",
    "media_unavailable": "没能读到对应的原图，请稍后引用再问，或重新发图。",
    "media_limit": "这一组图片太多或太大，请分开问，每次最多 9 张、合计 24 MiB。",
    "vision_unavailable": "当前模型没有启用看图，暂时读不了图片。",
    "turn_budget": "这次请求已到用量预算，请把任务拆小一点。",
    "skill_disabled": "这项能力在这里已关闭。",
    "input_budget": "这条消息过长，请单独说一下需要我做的事。",
    "stale_fact": "请先确认要修改的记录编号，我没有改动。",
    "unknown_member": "没有找到唯一对应的群成员，可能有同名用户，请先确认身份。",
    "missing_quote": "没有找到对应的金句或原话，请确认编号或引用。",
    "invalid_quote": "请引用一句不含联系方式的短消息，或提供要收藏的文案。",
    "invalid_keyword": "请给一个要查的关键词或明确的发言人。",
    "invalid_fact": "请直接告诉我要长期记住的偏好，最多 120 字。",
    "memory_full": "这里的记录已满，请先整理已有记录。",
    "invalid_reminder": "请直接写出要提醒的原话，最多 200 字。",
    "model_unavailable": "模型暂时不可用，这次没有完成操作。",
    "invalid_schedule": "请告诉我具体的日期、北京时间或固定间隔。",
    "time_passed": "提醒时间已过，请换一个未来的时间。",
    "interval_too_short": "提醒间隔低于本会话下限，请增加间隔。",
    "repeat_forbidden": "你还没有在这里创建循环提醒的权限。",
    "invalid_topic": "请写出想持续关注的具体主题，最多 40 字。",
    "watch_forbidden": "根据群消息持续触发需要本群的监听和记录读取权限。",
    "agent_forbidden": "在本群持续跟进问题需要读取记录和委托任务权限。",
    "report_forbidden": "你还没有使用这项群报功能的权限。",
    "schedule_limit": "当前日程数量已达上限。",
    "stale_job": "这条日程已经变更或找不到了，请重新查看日程。",
    "duplicate_job": "已有相同日程，没有重复创建。",
    "ambiguous_job": "需要先确定你要修改哪条日程。",
    "no_report": "没有找到可以复用的群报，请先指定要总结的时间范围。",
    "clarify": "你想让我具体处理哪件事？如果要修改已有记录，也可以告诉我编号。",
}


def clock_ms():
    return time.time_ns() // 1_000_000


class Application(Intake):
    def __init__(self, root: Path, *, provider, clock=clock_ms, renderer=image_bytes,
                 context_hooks=DEFAULT_HOOKS, budget=Budget(), web=None, merge_ms=burst.QUIET_MS):
        self.budget = budget
        self.hooks = ContextHooks(context_hooks)
        super().__init__(Store(root), clock, merge_ms=merge_ms)
        self.provider = provider
        self.renderer = renderer
        self.web = web
        self.actions = Registry()
        self.kernel = Kernel(self.actions.skills)
        self.delivery = Delivery(self.store, clock)
        self.media = media.Library(self.store, clock)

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
            features.configure(db, scope.key, self.kernel.skills, name, enabled)

    def skill_settings(self, scope):
        with self.store.read() as db:
            config = features.flags(db, scope.key)
            return {name: config.get(name, name not in features.OPTIONAL) for name in self.kernel.skills}

    def set_participation(self, scope, **options):
        with self.store.write() as db:
            participation.configure(db, scope.key, self.clock(), **options)

    def participation(self, scope):
        with self.store.read() as db:
            return participation.status(db, scope.key, self.clock())

    def set_web(self, scope, *, enabled, browser=False, search=False, auto=False):
        with self.store.write() as db:
            share_sources.configure(db, scope.key, enabled=enabled, browser=browser, search=search, auto=auto)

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

    def _infer(self, run, stage, instructions, context, *, timeout_s=30.0, images=()):
        payload, units = self.budget.fit(stage, instructions, context, image_count=len(images))
        if images:
            payload = [{"type": "text", "text": payload}, *images]
        s, rid = run["s"], run["id"]
        with self.store.write() as db:
            now = self.clock()
            current = check_lease(db, run, now)
            if current["model_calls"] >= MODEL_LIMIT:
                raise Rejected("model_limit")
            self.budget.charge(db, s, rid, units)
            db.execute("UPDATE runs SET model_calls=model_calls+1 WHERE s=? AND id=?", (s, rid))
            trace(db, s, rid, stage, "model_started", now)
        try:
            # Providers handle safe connection retries. A read timeout may already be billable.
            response = self.provider.chat(
                instructions=instructions, messages=[{"role": "user", "content": payload}],
                tools=(), timeout_s=min(30, timeout_s, (current["until_ms"] - now) / 1000),
            )
        except Exception as exc:
            with self.store.write() as db:
                trace(db, s, rid, stage, failure_code(exc), self.clock())
            raise Rejected("model_unavailable") from None
        done = getattr(response, "finish_reason", "stop") == "stop"
        with self.store.write() as db:
            trace(db, s, rid, stage, "model_finished" if done else "model_incomplete", self.clock(),
                  getattr(response, "input_tokens", 0), getattr(response, "output_tokens", 0))
            check_lease(db, run, self.clock())
        if not done:
            raise Rejected("model_unavailable")
        if getattr(response, "tool_calls", ()):
            raise Rejected("invalid_output")
        return response.content

    def _decision(self, run):
        if run["decision"]:
            return json.loads(run["decision"])
        s = run["s"]
        with self.store.read() as db:
            check_lease(db, run, self.clock())
            if run["job"]:
                return scheduled.request(db, run)
            prepared = prepare(db, run)
        context = prepared.context
        if "archive" in prepared.available:
            terms = clues.obtain(self, run, context["request"])
            if terms:
                context["recall_terms"] = terms
        result = self.hooks.enrich(context["request"], prepared.sources,
                                   timeout=(run["until_ms"] - self.clock()) / 1000)
        if result.selected:
            context["hints"] = {hint.key: hint.value for hint in result.selected}
        if result.issues:
            with self.store.write() as db:
                for name, code in result.issues:
                    trace(db, s, run["id"], "context.enrich", f"{name}.{code}", self.clock())
        def expand(name):
            read = self.actions.expansions.get(name)
            if read:
                with self.store.read() as db:
                    check_lease(db, run, self.clock())
                    return read(db, run)
            return None

        decision = self.kernel.decide(context, prepared.available, lambda *args: self._infer(run, *args),
                                      expand=expand)
        prepared.validate(decision.value)
        with self.store.write() as db:
            check_lease(db, run, self.clock())
            db.execute("UPDATE runs SET decision=? WHERE s=? AND id=?",
                       (encode(decision.value), s, run["id"]))
            for name in decision.mounted:
                trace(db, s, run["id"], "skill", name, self.clock())
        return decision.value

    def _execute(self, run):
        s, rid = run["s"], run["id"]
        candidate = participation.candidate(run)
        if candidate:
            action = "interject"
            prepared = proactive.prepare(self, run)
        else:
            args = self._decision(run)
            action = args["action"]
            if run["request_key"].startswith("event:"):
                interrupts.check(self, run)
            if run["job"] and action == "watch_event":
                return signals.execute(self, run, args)
            if run["job"] and action == "follow_up":
                return follow_up.execute(self, run, args)
            if action != "clarify":
                with self.store.read() as db:
                    check_lease(db, run, self.clock())
                    features.require(db, s, self.kernel.actions[action])
            prepared = self.actions.prepare(self, run, args)
        try:
            with interrupts.submission(self, run) as (db, now):
                if candidate:
                    if not prepared:
                        finish_run(db, run, "silent", "skipped", now)
                        return
                    db.execute("INSERT INTO derived_outputs VALUES(?,?,?)", (s, rid, action))
                    reply = prepared
                else:
                    reply = self.actions.apply(db, run, args, now, prepared)
                enqueue(db, s, rid, now, reply.text, reply.asset,
                        deadline=run["deadline"] if run["job"] else None)
                finish_run(db, run, "committed", action, now)
        except BaseException:
            if prepared and prepared.asset:
                (self.store.root / prepared.asset).unlink(missing_ok=True)
            raise

    def _error(self, run, code, retry=False):
        with self.store.write() as db:
            now = self.clock()
            try:
                check_lease(db, run, now)
            except Rejected as exc:
                if str(exc) == "access_changed":
                    finish_run(db, run, "cancelled", "access_changed", now)
                return
            if retry and run["attempts"] < RUN_LIMIT:
                finish_run(db, run, "queued", code, now)
                db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?",
                           (now + 1000 * run["attempts"], run["s"], run["id"]))
            elif run["job"] or participation.candidate(run):
                finish_run(db, run, "failed", code, now)
            else:
                message = MESSAGES.get(code, "这次没有完成，请确认需求后再试。")
                enqueue(db, run["s"], run["id"], now, message)
                finish_run(db, run, "committed", code, now)

    def work_one(self):
        with self.store.write() as db:
            run = claim_run(db, self.clock())
        if not run:
            return None
        try:
            self._execute(run)
        except Deferred:
            pass
        except Rejected as exc:
            self._error(run, str(exc))
        except ValueError:
            self._error(run, "invalid_arguments")
        except sqlite3.Error:
            self._error(run, "storage_error", retry=True)
        except Exception:
            self._error(run, "execution_error")
        return run["id"]
