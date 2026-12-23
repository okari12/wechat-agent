"""Execute a checked decision. Preparation may block, the commit never calls external services."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace

from .activity import assistant, diagnostics
from .context import scene
from .contracts import MissingCapability, Rejected
from .delivery.outbox import enqueue, submit
from .delivery.wording import RECOVERABLE, UNSAVED, failure
from .execution.loop import Loop
from .execution.submission import Reply
from .host.actions import Registry
from .host.turn import Turn
from .intake import interrupts
from .persistence import runtime
from .persistence.storage import trace
from .scheduling.dispatch import request as scheduled_request
from .scheduling.job_tasks import connection_failure, missing_output


@dataclass(frozen=True)
class Runner:
    actions: Registry
    delegates: dict[str, Callable]
    sources: dict[str, Callable]
    assemble: Callable

    def _command(self, turn, run):
        if not run["job"] or run.get("read"):
            return {"action": "persona"} if run["request_key"].startswith("persona:") else None
        with turn.store.read() as db:
            runtime.check_lease(db, run, turn.clock())
            return scheduled_request(db, run)

    def _execute(self, turn, run, lane):
        key, s = run["request_key"], run["s"]
        candidate = scene.candidate(run)
        resumed = run.get("resumed_from") if interrupts.interruptible(run) else None
        if resumed:
            interrupts.check(turn, run)
        if resumed or candidate:
            with turn.store.write() as db:
                row = runtime.check_lease(db, run, now := turn.clock())
                if resumed and row["ready"] > now:
                    return runtime.finish_run(db, run, "queued", resumed, now)
                if candidate and scene.overtaken(db, run):
                    return runtime.finish_run(db, run, "silent", "skipped", now)
        if (source := self.sources.get(key.partition(":")[0])) and source(turn, run):
            return
        args, plan = self._command(turn, run), None
        if args is None:
            plan = Loop(turn, run, self.actions, lane, self.assemble).execute()
            prepared = plan.prepared
        else:
            action = args["action"]
            if interrupts.interruptible(run):
                interrupts.check(turn, run)
            if run["job"] and action in self.delegates:
                return self.delegates[action](turn, run, args)
            with turn.store.read() as db:
                runtime.check_lease(db, run, turn.clock())
                self.actions.require(db, run, action)
            prepared = self.actions.prepare(turn, run, args)
        try:
            with interrupts.submission(turn, run) as (db, now):
                if not prepared and (candidate or key.startswith("auto-share:")) or candidate and scene.overtaken(db, run):
                    return runtime.finish_run(db, run, "silent", "skipped", now)
                # Only independent, already evidenced results can survive a late write conflict.
                preserve = plan and plan.summary and plan.change and not prepared
                if preserve:
                    db.execute("SAVEPOINT local_changes")
                try:
                    args, rows = plan.checked(db, now) if plan else (args, ())
                    if run.get("bound_task") and missing_output(run["bound_task"]["task"], rows):
                        raise Rejected("incomplete_material")
                    action = "batch" if isinstance(args, list) else args["action"]
                    reply = self.actions.apply(db, run, args, now, prepared)
                except Rejected as exc:
                    if not preserve or str(exc) not in RECOVERABLE:
                        raise
                    db.execute("ROLLBACK TO local_changes")
                    self.actions.require(db, run, "answer")
                    rows = plan.selection.checked(db, now) if plan.selection else ()
                    action, plan = str(exc), replace(plan, record_results=None)
                    reply = Reply(UNSAVED)
                if preserve:
                    db.execute("RELEASE local_changes")
                submit(db, run, now, plan, reply, rows, bundle=s in turn.bundle_rooms)
                if plan and plan.record_results:
                    plan.record_results(db, run, action)
                outcome = "interject" if candidate else plan.failure if plan and plan.failure else action
                runtime.finish_run(db, run, "committed", outcome, now)
                assistant.publish(db, run, outcome)
        except BaseException:
            if prepared and prepared.asset:
                (turn.store.root / prepared.asset).unlink(missing_ok=True)
            raise

    def _error(self, turn, run, code, retry=False, feature=""):
        retry = retry and run["attempts"] < runtime.RUN_LIMIT
        quiet = run["job"] or run["request_key"].startswith(("join:", "ambient:"))
        blocked = code == "policy_denied" and run["request_key"].startswith("auto-share:")
        message = None if retry or quiet or blocked else failure(turn, run, code)
        with turn.store.write() as db:
            try:
                runtime.check_lease(db, run, now := turn.clock())
            except Rejected as exc:
                if str(exc) == "access_changed":
                    runtime.finish_run(db, run, "cancelled", "access_changed", now)
                return
            if retry:
                runtime.finish_run(db, run, "queued", code, now)
                db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?",
                           (now + 1000 * run["attempts"], run["s"], run["id"]))
            elif quiet or blocked:
                if code == "service_unavailable" and run["job"] and run.get("read"):
                    code = connection_failure(db, run, getattr(turn.native_read, "key", ""))
                runtime.finish_run(db, run, "silent" if blocked else "failed", code, now)
            else:
                if feature in diagnostics.FEATURES:
                    trace(db, run["s"], run["id"], "requirement", feature, now)
                enqueue(db, run["s"], run["id"], now, message)
                runtime.finish_run(db, run, "committed", code, now)

    def step(self, turn: Turn, *, lane=None):
        with turn.store.write() as db:
            run = runtime.claim_run(db, turn.clock(), lane=lane)
        if not run:
            return None
        try:
            self._execute(turn, run, lane)
        except runtime.Deferred:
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
