"""Immutable scope-bound instructions for scheduled read-only work."""

from __future__ import annotations

import json
import re

from ..contracts import MAX_SHARE_IMAGES, Rejected, encode
from ..media import video
from ..persistence.storage import capabilities, policy
from ..policy import features
from ..web import sources as share_sources
from .calendar import PERIODS, window


def permit(db, s, actor, task, rule, *, check_resources=True):
    if (
        not isinstance(task, dict)
        or not {"objective", "connection"} <= task.keys() <= {"objective", "connection", "window", "evidence", "output", "count"}
        or not all(isinstance(value, str) for k, value in task.items() if k != "count")
        or task.get("window", "") not in ("", *PERIODS)
        or task.get("evidence", "") not in ("", "chat", "public", "both")
        or task.get("output", "text") not in ("text", "chart", "image", "video")
        or type(task.get("count", 1)) is not int
        or not 1 <= task.get("count", 1) <= (MAX_SHARE_IMAGES if task.get("output") == "image" else 1)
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
    require_owner(db, s, actor, rule["kind"])
    if check_resources:
        names, _, outputs = available(db, s, actor)
        _requirements(task, names, outputs)


def require_owner(db, s, actor, kind):
    caps = capabilities(db, s, actor)
    if policy(db, s)["kind"] != "group" or not {"chat.reply", "schedule.agent"} <= caps:
        raise Rejected("agent_forbidden")
    if kind != "at" and "schedule.repeat" not in caps:
        raise Rejected("repeat_forbidden")
    features.require(db, s, "schedules")


def available(db, s, actor):
    """A timer can use read-only services and deliver its own outputs to the original room."""
    caps = capabilities(db, s, actor)
    web = share_sources.settings(db, s)
    names = {"dialogue"} if "chat.reply" in caps else set()
    outputs = {"text": 1}
    permitted = {"chat.reply", "history.read", "web.search", "links.read", "sandbox.run", "charts.draw"}
    if "history.read" in caps and features.allowed(db, s, "archive"):
        names.add("archive")
    if "sandbox.run" in caps and features.allowed(db, s, "sandbox"):
        names.add("sandbox")
        if "charts.draw" in caps and features.allowed(db, s, "charts"):
            names.add("charts")
            outputs["chart"] = 1
    if web and features.allowed(db, s, "shares"):
        if "links.read" in caps:
            names.add("shares")
            if web["browser"]:
                permitted.add("links.render")
            limits = video.settings(db, s)
            if "links.media" in caps and features.allowed(db, s, "share_media") and limits.enabled:
                names.add("share_media")
                permitted.add("links.media")
                if limits.max_images:
                    outputs["image"] = limits.max_images
                if limits.download_mb:
                    outputs["video"] = 1
        if "web.search" in caps and web["search"] and features.allowed(db, s, "search"):
            names.add("search")
    return names, caps & permitted, outputs


def evidence_options(names):
    choices = []
    if "archive" in names:
        choices.append("chat")
    if "shares" in names or "search" in names:
        choices.append("public")
    if len(choices) == 2:
        choices.append("both")
    return choices


def _requirements(task, names, outputs):
    evidence = task.get("evidence", "")
    if task.get("window") and "archive" not in names:
        raise Rejected("permission_denied")
    if evidence and evidence not in evidence_options(names):
        raise Rejected("permission_denied")
    if outputs.get(task.get("output", "text"), 0) < task.get("count", 1):
        raise Rejected("permission_denied")


def bind(db, s, actor, job, task, budget=None):
    from ..policy import quota
    from ..policy.budget import Budget
    names, grants, outputs = available(db, s, actor)
    limits = quota.limits(db, s, budget or Budget())
    snapshot = {"skills": sorted(names), "grants": sorted(grants), "outputs": outputs,
                "limits": {k: limits[k] for k in ("max_calls", "per_turn", "daily_calls")},
                "result": {k: task[k] for k in ("window", "evidence", "output", "count") if k in task}}
    db.execute("INSERT INTO job_bindings VALUES(?,?,?,?)", (s, job, task["objective"], task["connection"]))
    db.execute("INSERT INTO job_authority VALUES(?,?,?,?)", (s, job, actor, encode(snapshot)))


def scope(db, run):
    task = load(db, run)
    s, actor = run["s"], run["actor"]
    ceiling = json.loads(db.execute("SELECT snapshot FROM job_authority WHERE s=? AND job=? AND owner=?",
                                   (s, run["job"], actor)).fetchone()[0])
    names, grants, outputs = available(db, s, actor)
    names &= set(ceiling["skills"])
    saved = ceiling.get("outputs", {"text": 1, "chart": int("charts" in names)})
    outputs = {k: min(n, saved[k]) for k, n in outputs.items() if saved.get(k)}
    _requirements(task, names, outputs)
    dates = window(task["window"], run["anchor"]) if task.get("window") else (0, run["anchor"] + 1)
    # Before chat.reply was named, the stored dialogue skill was its complete authority.
    ceiling_grants = set(ceiling["grants"])
    if "dialogue" in names:
        ceiling_grants.add("chat.reply")
    return {"skills": names, "grants": grants & ceiling_grants, "outputs": outputs,
            "start": dates[0], "end": dates[1], "task": task}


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
    # A missing input or output capability fails this occurrence in scope(), before any
    # tool can run. Losing authority to schedule or speak still invalidates the lease.
    permit(db, s, run["actor"], task, json.loads(row["rule"]), check_resources=run["state"] == "committed")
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


def photo_shortfall(run, selected):
    """The typed goal is authoritative. Never infer a promised count from group prose."""
    task = run.get("bound_task", {}).get("task", {})
    expected = task.get("count", 1)
    if task.get("output") == "image" and 0 < len(selected) < expected:
        return f"图片 {len(selected)}/{expected} 张，其余未核实。"
    return ""


def missing_output(task, rows):
    """Only attested assets count. A poster, sampled frame or URL is not a video."""
    kind = task.get("output", "text")
    if kind == "text":
        return ""
    if kind == "video":
        return "" if any(r["mime"] == "video/mp4" for r in rows) else "还缺可交付的视频本体，链接或封面不能代替。"
    images = {r["sha"] for r in rows if r["mime"].startswith("image/") and
              ((kind == "chart") == (r["source"] == "derived"))}
    if kind == "chart":
        return "" if images else "还没有交付图表，请核对最新图并选件。"
    if not images or len(images) != len(rows):
        return "还缺可交付的不同图片，请核对选件。"
    return ""


def unmet(run, observations, rows):
    """Never publish an answer pretending the clock itself did the work."""
    task = run["bound_task"]["task"]
    proofs = {o["tool"] for o in observations if o["result"].get("items") or o["result"].get("assets")}
    if task.get("evidence") in ("chat", "both") and "recall" not in proofs:
        return "还缺时间窗内的本群证据，请先查证。"
    if task.get("evidence") in ("public", "both") and not proofs & {"web_search", "web_fetch", "browser"}:
        return "还没有公开来源，请查证。"
    return missing_output(task, rows)
