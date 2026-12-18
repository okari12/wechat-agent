"""Composition root for the first standalone V3 flows."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
import time

from . import access, devices, jobs
from .agent import Kernel
from .assets import render_image
from .calendar import Rule
from .contracts import Message as Message
from .contracts import Rejected, Scope, encode, identifier
from .delivery import Delivery, enqueue
from .hooks import ContextHooks
from .planning import DEFAULT_HOOKS, prepare
from .providers import failure_code
from .render import image_bytes
from .reporting import build_report
from .reports import as_text
from .runtime import Intake, MODEL_LIMIT, RUN_LIMIT, check_lease, claim_run, finish_run
from .skills import REPORTS, SCHEDULES
from .storage import Store, policy, trace

MESSAGES = {
    "input_budget": "这条消息过长，请单独说一下需要我做的事。",
    "invalid_reminder": "请直接写出要提醒的原话，最多 200 字。",
    "model_unavailable": "模型暂时不可用，这次没有完成操作。",
    "repeat_forbidden": "你还没有在这里创建循环提醒的权限。",
    "report_forbidden": "你还没有使用这项群报功能的权限。",
    "schedule_limit": "当前日程数量已达上限。",
    "stale_job": "这条日程已经变更或找不到了，请重新查看日程。",
    "duplicate_job": "已有相同日程，没有重复创建。",
    "ambiguous_job": "需要先确定你要修改哪条日程。",
    "no_report": "没有找到可以复用的群报，请先指定要总结的时间范围。",
    "clarify": "请再说明一下要总结的时间范围，或要设置、修改的日程和时间。",
}


def clock_ms():
    return time.time_ns() // 1_000_000


class Application(Intake):
    def __init__(self, root: Path, *, provider, clock=clock_ms, renderer=image_bytes, context_hooks=DEFAULT_HOOKS):
        self.hooks = ContextHooks(context_hooks)
        super().__init__(Store(root), clock)
        self.provider = provider
        self.renderer = renderer
        self.kernel = Kernel((REPORTS, SCHEDULES))
        self.delivery = Delivery(self.store, clock)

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
            if db.execute("UPDATE events SET excluded=1 WHERE s=? AND key=? AND excluded=0",
                          (s, event)).rowcount:
                db.execute("UPDATE scopes SET memory=memory+1 WHERE s=?", (s,))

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
            return {"zone": "Asia/Shanghai", "cron": Rule.parse(job.rule).cron(), "rule": job.rule,
                    "next_at": job.next_at if job.state == "active" else None, "state": job.state,
                    "ref": old.ref if old else None, "period": job.period, "format": job.format, "text": job.text}

    def manage(self, scope, actor, key, args):
        identifier(actor)
        with self.store.write() as db:
            return jobs.command(db, scope.key, actor, key, args, self.clock())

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

    def _infer(self, run, stage, instructions, context):
        payload = encode(context)
        if len(payload) + len(instructions) > 20000:
            raise Rejected("input_budget")
        s, rid = run["s"], run["id"]
        with self.store.write() as db:
            now = self.clock()
            current = check_lease(db, run, now)
            if current["model_calls"] >= MODEL_LIMIT:
                raise Rejected("model_limit")
            db.execute("UPDATE runs SET model_calls=model_calls+1 WHERE s=? AND id=?", (s, rid))
            trace(db, s, rid, stage, "model_started", now)
        try:
            # Providers handle safe connection retries. A read timeout may already be billable.
            response = self.provider.chat(
                instructions=instructions, messages=[{"role": "user", "content": payload}],
                tools=(), timeout_s=min(30, (current["until_ms"] - now) / 1000),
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
                job = db.execute("SELECT period,format FROM jobs WHERE s=? AND id=?", (s, run["job"])).fetchone()
                return {"action": "report", **dict(job)}
            prepared = prepare(db, run)
        context = prepared.context
        result = self.hooks.enrich(context["request"], prepared.sources,
                                   timeout=(run["until_ms"] - self.clock()) / 1000)
        if result.selected:
            context["hints"] = {hint.key: hint.value for hint in result.selected}
        if result.issues:
            with self.store.write() as db:
                for name, code in result.issues:
                    trace(db, s, run["id"], "context.enrich", f"{name}.{code}", self.clock())
        decision = self.kernel.decide(context, prepared.available, lambda *args: self._infer(run, *args))
        prepared.validate(decision.value)
        with self.store.write() as db:
            check_lease(db, run, self.clock())
            db.execute("UPDATE runs SET decision=? WHERE s=? AND id=?",
                       (encode(decision.value), s, run["id"]))
            for name in decision.mounted:
                trace(db, s, run["id"], "skill", name, self.clock())
        return decision.value

    def _execute(self, run):
        args = self._decision(run)
        action = args["action"]
        s, rid = run["s"], run["id"]
        report = None
        asset = ""
        text = ""
        if action in ("report", "render"):
            report, report_id = build_report(self.store, self.clock, self._infer, run, args)
            text = as_text(report)
            if report["total"] and (action == "render" or args.get("format") == "image"):
                try:
                    payload = self.renderer(report, args.get("theme", "paper"))
                    asset = render_image(self.store.root, payload)
                    text = ""
                except (OSError, ImportError, ValueError):
                    text = "长图暂时无法生成，先发文字版。\n" + text
        elif action == "clarify" and not args.get("reason"):
            raise Rejected("clarify")
        try:
            with self.store.write() as db:
                now = self.clock()
                check_lease(db, run, now)
                if report is not None:
                    db.execute("UPDATE runs SET report_id=? WHERE s=? AND id=?", (report_id, s, rid))
                elif action == "clarify":
                    candidates = jobs.change(db, s, run["actor"], {"action": "list"}, now)
                    text = "你想改哪一条？可以告诉我编号。\n" + candidates
                else:
                    text = jobs.change(db, s, run["actor"], args, now)
                enqueue(db, s, rid, now, text, asset, deadline=run["deadline"] if run["job"] else None)
                finish_run(db, run, "committed", action, now)
        except BaseException:
            if asset:
                (self.store.root / asset).unlink(missing_ok=True)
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
            elif run["job"]:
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
        except Rejected as exc:
            self._error(run, str(exc))
        except ValueError:
            self._error(run, "invalid_arguments")
        except sqlite3.Error:
            self._error(run, "storage_error", retry=True)
        except Exception:
            self._error(run, "execution_error")
        return run["id"]
