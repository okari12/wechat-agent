"""Execute a checked decision. Preparation may block, the commit never calls external services."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace

from . import diagnostics, interrupts, participation, runtime, scene, share_sources
from .actions import Registry
from .activity import assistant
from .contracts import MissingCapability, Rejected
from .delivery import enqueue, submit
from .failures import MESSAGES
from .job_tasks import connection_failure
from .read_loop import Loop
from .runtime import Deferred, check_lease, finish_run
from .scheduled import request as scheduled_request
from .storage import trace
from .submission import Reply
from .turn import Turn

_RECOVERABLE = {"stale_fact", "memory_full", "duplicate_change", "duplicate_job", "schedule_limit", "stale_job"}


@dataclass(frozen=True)
class Runner:
    actions: Registry
    delegates: dict[str, Callable]
    sources: dict[str, Callable]
    assemble: Callable

    def _command(self, turn, run):
        """Only the host can bind a deterministic service request. Never parse model prose as one."""
        if run["request_key"].startswith("persona:"):
            return {"action": "persona"}
        if run.get("read"):
            return None
        if not run["job"]:
            return {"action": "read_share"} if share_sources.automatic(run) else None
        with turn.store.read() as db:
            check_lease(db, run, turn.clock())
            return scheduled_request(db, run)

    def _execute(self, turn, run, lane):
        key, s, rid = run["request_key"], run["s"], run["id"]
        candidate = participation.candidate(run)
        resumed = run.get("resumed_from") if interrupts.interruptible(run) else None
        if resumed:
            interrupts.check(turn, run)
        if resumed or candidate or key.startswith("diagnostic:"):
            with turn.store.write() as db:
                row = check_lease(db, run, now := turn.clock())
                if key.startswith("diagnostic:"):
                    self.actions.require(db, run, "answer")
                    enqueue(db, s, rid, now, diagnostics.explain(db, run, now))
                    db.execute("INSERT INTO derived_outputs VALUES(?,?,?)", (s, rid, "diagnostic"))
                    return finish_run(db, run, "committed", "diagnostic", now)
                if resumed and row["ready"] > now:
                    return finish_run(db, run, "queued", resumed, now)
                if candidate and scene.overtaken(db, run):
                    return finish_run(db, run, "silent", "skipped", now)
        if (source := self.sources.get(key.partition(":")[0])) and source(turn, run):
            return
        args, plan = self._command(turn, run), None
        if args is None:
            plan = Loop(turn, run, self.actions, lane, self.assemble).execute()
            prepared = plan.prepared
        else:
            action = args["action"]
            if lane != "share" and action in runtime.PUBLIC_ACTIONS:
                with turn.store.write() as db:
                    check_lease(db, run, now := turn.clock())
                    if lane == "chat" or not runtime.claim_inline_share(db, run, now):
                        return finish_run(db, run, "queued", "waiting_share", now)
            if interrupts.interruptible(run):
                interrupts.check(turn, run)
            if run["job"] and action in self.delegates:
                return self.delegates[action](turn, run, args)
            with turn.store.read() as db:
                check_lease(db, run, turn.clock())
                self.actions.require(db, run, action)
            prepared = self.actions.prepare(turn, run, args)
        try:
            with interrupts.submission(turn, run) as (db, now):
                if candidate and (not prepared or scene.overtaken(db, run)):
                    return finish_run(db, run, "silent", "skipped", now)
                # Only independent, already evidenced results can survive a late write conflict.
                preserve = plan and plan.summary and plan.change and not prepared
                if preserve:
                    db.execute("SAVEPOINT local_changes")
                try:
                    args, rows = plan.checked(db, now) if plan else (args, ())
                    action = "batch" if isinstance(args, list) else args["action"]
                    reply = self.actions.apply(db, run, args, now, prepared)
                except Rejected as exc:
                    if not preserve or str(exc) not in _RECOVERABLE:
                        raise
                    db.execute("ROLLBACK TO local_changes")
                    self.actions.require(db, run, "answer")
                    rows = plan.selection.checked(db, now) if plan.selection else ()
                    action, plan = str(exc), replace(plan, record_results=None)
                    reply = Reply("本批更改均未执行。" + MESSAGES[action])
                if preserve:
                    db.execute("RELEASE local_changes")
                submit(db, run, now, plan, reply, rows, bundle=s in turn.bundle_rooms)
                if plan and plan.record_results:
                    plan.record_results(db, run, action)
                outcome = "interject" if candidate else action
                finish_run(db, run, "committed", outcome, now)
                assistant.publish(db, run, outcome)
        except BaseException:
            if prepared and prepared.asset:
                (turn.store.root / prepared.asset).unlink(missing_ok=True)
            raise

    def _error(self, turn, run, code, retry=False, feature=""):
        with turn.store.write() as db:
            now = turn.clock()
            try:
                check_lease(db, run, now)
            except Rejected as exc:
                if str(exc) == "access_changed":
                    finish_run(db, run, "cancelled", "access_changed", now)
                return
            if retry and run["attempts"] < runtime.RUN_LIMIT:
                finish_run(db, run, "queued", code, now)
                db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?",
                           (now + 1000 * run["attempts"], run["s"], run["id"]))
            elif run["job"] or participation.candidate(run) or run["request_key"].startswith("ambient:"):
                if code == "service_unavailable" and run["job"] and run.get("read"):
                    key = turn.native_read.key if turn.native_read else ""
                    code = connection_failure(db, run, key)
                finish_run(db, run, "failed", code, now)
            else:
                message = MESSAGES.get(code, "这次没有完成，请确认需求后再试。")
                if feature in diagnostics.FEATURES:
                    trace(db, run["s"], run["id"], "requirement", feature, now)
                    message = diagnostics.requirement(feature, code) or message
                enqueue(db, run["s"], run["id"], now, message)
                finish_run(db, run, "committed", code, now)

    def step(self, turn: Turn, *, lane=None):
        with turn.store.write() as db:
            run = runtime.claim_run(db, turn.clock(), lane=lane)
        if not run:
            return None
        try:
            self._execute(turn, run, lane)
        except Deferred:
            pass
        except Rejected as exc:
            self._error(turn, run, str(exc), feature=exc.feature if isinstance(exc, MissingCapability) else "")
        except ValueError:
            self._error(turn, run, "invalid_arguments")
        except sqlite3.Error:
            self._error(turn, run, "storage_error", retry=True)
        except Exception:  # noqa: BLE001 - Isolate plugin failures at the worker boundary.
            self._error(turn, run, "execution_error")
        return run["id"]
