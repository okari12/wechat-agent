"""Immutable scope-bound instructions for scheduled read-only work."""

from __future__ import annotations

import json
import re

from ..contracts import Rejected, encode
from ..persistence.storage import capabilities, policy
from ..policy import features
from ..web import sources as share_sources
from .calendar import PERIODS, window


def permit(db, s, actor, task, rule):
    if (
        not isinstance(task, dict)
        or not {"objective", "connection"} <= task.keys() <= {"objective", "connection", "window", "evidence", "output"}
        or not all(isinstance(value, str) for value in task.values())
        or task.get("window", "") not in ("", *PERIODS)
        or task.get("evidence", "") not in ("", "chat", "public", "both")
        or task.get("output", "text") not in ("text", "chart")
    ):
        raise Rejected("invalid_arguments")
    objective = task["objective"]
    if (
        not objective.strip()
        or len(objective) > 200
        or not objective.isprintable()
        or "@" in objective
        or not re.fullmatch("[0-9a-f]{64}", task["connection"])
        or rule["kind"] not in ("at", "every", "daily", "weekly", "monthly")
    ):
        raise Rejected("invalid_arguments")
    caps = capabilities(db, s, actor)
    if policy(db, s)["kind"] != "group" or not {"chat.reply", "schedule.agent"} <= caps:
        raise Rejected("agent_forbidden")
    if rule["kind"] != "at" and "schedule.repeat" not in caps:
        raise Rejected("repeat_forbidden")
    features.require(db, s, "schedules")
    _requirements(task, available(db, s, actor)[0])


def available(db, s, actor):
    """A timer can use read-only services and deliver its own outputs to the original room."""
    caps = capabilities(db, s, actor)
    web = share_sources.settings(db, s)
    names = {"dialogue"} if "chat.reply" in caps else set()
    if "history.read" in caps and features.allowed(db, s, "archive"):
        names.add("archive")
    if "sandbox.run" in caps and features.allowed(db, s, "sandbox"):
        names.add("sandbox")
        if "charts.draw" in caps and features.allowed(db, s, "charts"):
            names.add("charts")
    if web and features.allowed(db, s, "shares"):
        if "links.read" in caps:
            names.add("shares")
        if "web.search" in caps and web["search"] and features.allowed(db, s, "search"):
            names.add("search")
    return names, caps & {"chat.reply", "history.read", "web.search", "links.read", "sandbox.run", "charts.draw"}


def _requirements(task, names):
    evidence = task.get("evidence", "")
    if (task.get("window") or evidence in ("chat", "both")) and "archive" not in names:
        raise Rejected("permission_denied")
    if evidence in ("public", "both") and not {"search", "shares"} <= names:
        raise Rejected("permission_denied")
    if task.get("output") == "chart" and not {"sandbox", "charts"} <= names:
        raise Rejected("permission_denied")


def bind(db, s, actor, job, task, budget=None):
    from ..policy import quota
    from ..policy.budget import Budget
    names, grants = available(db, s, actor)
    limits = quota.limits(db, s, budget or Budget())
    snapshot = {"skills": sorted(names), "grants": sorted(grants),
                    "limits": {k: limits[k] for k in ("max_calls", "per_turn", "daily_calls")},
                    "result": {k: task[k] for k in ("window", "evidence", "output") if k in task}}
    db.execute("INSERT INTO job_bindings VALUES(?,?,?,?)", (s, job, task["objective"], task["connection"]))
    db.execute("INSERT INTO job_authority VALUES(?,?,?,?)", (s, job, actor, encode(snapshot)))


def scope(db, run):
    task = load(db, run)
    s, actor = run["s"], run["actor"]
    ceiling = json.loads(db.execute("SELECT snapshot FROM job_authority WHERE s=? AND job=? AND owner=?",
                                   (s, run["job"], actor)).fetchone()[0])
    names, grants = available(db, s, actor)
    names &= set(ceiling["skills"])
    _requirements(task, names)
    dates = window(task["window"], run["anchor"]) if task.get("window") else (0, run["anchor"] + 1)
    # Before chat.reply was named, the stored dialogue skill was its complete authority.
    ceiling_grants = set(ceiling["grants"])
    if "dialogue" in names:
        ceiling_grants.add("chat.reply")
    return {"skills": names, "grants": grants & ceiling_grants, "start": dates[0], "end": dates[1], "task": task}



def stored(db, s, job_id):
    row = db.execute(
        "SELECT t.objective,t.connection,a.snapshot FROM jobs j JOIN job_authority a ON a.s=j.s AND a.job=j.id "
        "AND a.owner=j.owner JOIN job_bindings t ON t.s=j.s AND t.job=j.id "
        "WHERE j.s=? AND j.id=? AND j.format='agent' AND t.objective=j.text",
        (s, job_id),
    ).fetchone()
    if not row:
        raise Rejected("stale_job")
    return dict(objective=row["objective"], connection=row["connection"], **json.loads(row["snapshot"])["result"])


def load(db, run):
    s, job_id = run["s"], run["job"]
    row = db.execute(
        "SELECT j.rule,n.connection FROM jobs j JOIN runs r ON r.s=j.s AND r.job=j.id AND r.job_rev=j.revision "
        "JOIN read_runs n ON n.s=r.s AND n.run=r.id WHERE j.s=? AND j.id=? AND j.revision=? AND j.owner=? "
        "AND j.state='active' AND r.id=? AND r.actor=j.owner AND r.state IN ('running','queued','committed')",
        (s, job_id, run["job_rev"], run["actor"], run["id"]),
    ).fetchone()
    if not row:
        raise Rejected("stale_job")
    task = stored(db, s, job_id)
    if row["connection"] != task["connection"] or (
        isinstance(run, dict)
        and "read" in run
        and run["read"]["connection"] != task["connection"]
    ):
        raise Rejected("service_unavailable")
    permit(db, s, run["actor"], task, json.loads(row["rule"]))
    return task


BINDING_HINT = "需恢复原连接或重建委托"


def mismatches(db, s, connection):
    """Only compare fingerprints. Do not disclose the connection or read any past run."""
    # A calendar-only proposal has no execution context. An unavailable connection is "".
    if connection is None:
        return set()
    return {
        row[0]
        for row in db.execute(
            "SELECT t.job FROM job_bindings t JOIN open_jobs j ON j.s=t.s AND j.id=t.job "
            "WHERE t.s=? AND t.connection!=?",
            (s, connection),
        )
    }


def connection_failure(db, run, connection):
    """Called under the worker lease, in the transaction that records the failed turn."""
    if run["read"]["connection"] == connection:
        return "service_unavailable"
    # A fired one-off has no future tick. A manual attempt before its due date does.
    db.execute(
        "UPDATE jobs SET state='paused',revision=revision+1 WHERE s=? AND id=? AND revision=? "
        "AND format='agent' AND owner=? AND state='active' AND next_at>0",
        (run["s"], run["job"], run["job_rev"], run["actor"]),
    )
    return "job_connection_changed"


def unmet(run, observations, selected):
    """Never publish an answer pretending the clock itself did the work."""
    task = run["bound_task"]["task"]
    proofs = {o["tool"] for o in observations if o["result"].get("items")}
    if task.get("evidence") in ("chat", "both") and "recall" not in proofs:
        return "还缺时间窗内的本群证据，请先查证。"
    if task.get("evidence") in ("public", "both") and not proofs & {"web_search", "web_fetch"}:
        return "还没有公开来源，请查证。"
    if task.get("output") == "chart" and not selected:
        return "还没有交付图表，请核对最新图并选件。"
    return ""
