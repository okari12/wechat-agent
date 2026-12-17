"""Negotiate a local, signed desktop update through the existing heartbeat.

The gateway supplies a build id, never an executable, a command, or a download URL.
"""
import json
import re

from .adapter_status import _flags, _tag, claims_paused

PAUSE_SECONDS = 150


def target_build(data_dir):
    state = data_dir / "deploy_state"
    try:
        info = json.loads((state / "release.json").read_text("utf8"))
        sha = (state / "deployed_sha").read_text("ascii").strip()
        if (isinstance(info, dict) and info.get("phase") == "active"
                and re.fullmatch("[a-f0-9]{40}", sha) and info.get("active") == sha
                and isinstance(info.get("adapter"), str) and re.fullmatch("[a-f0-9]{16}", info["adapter"])):
            return info["adapter"]
    except (OSError, ValueError):
        pass
    return ""


def _pending(conn, now):
    row = conn.execute("SELECT value FROM kv_state WHERE key='adapter:handoff'").fetchone()
    if row:
        try:
            item = json.loads(row[0])
            if isinstance(item, dict) and 0 < float(item["pause"]) - now <= PAUSE_SECONDS:
                return item
        except (TypeError, KeyError, ValueError):
            pass
        conn.execute("DELETE FROM kv_state WHERE key='adapter:handoff'")
    return {}


def _busy(conn, now):
    return bool(conn.execute(
        "SELECT 1 FROM outbound_commands WHERE status IN ('pending','inflight','uncertain') LIMIT 1"
    ).fetchone() or conn.execute(
        "SELECT 1 FROM inbox_tasks WHERE status IN ('pending','claimed','running') "
        "AND (job_until>? OR updated_at>?) LIMIT 1", (now, now - 300)
    ).fetchone())


def _release(conn, item):
    conn.execute("DELETE FROM kv_state WHERE key='delivery:pause' AND value=?", (item.get("pause"),))
    conn.execute("DELETE FROM kv_state WHERE key='adapter:handoff'")


def _write(conn, item, now):
    conn.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('adapter:handoff',?,?)",
                 (json.dumps(item), now))


def negotiate(conn, raw, target, now):
    facts = _flags(raw)
    state, build = facts["updateState"], facts["adapterVersion"]
    tag = _tag(raw.get("instanceId"))
    if not target or not state or not build or not tag or facts["deliveryProtocol"] != 2:
        return {}
    result = {"target": target, "action": "wait"}
    item = _pending(conn, now)
    # The original process is still running. It can relinquish its own
    # handoff before the trial, without releasing the sender's lease.
    if (item and tag == item.get("owner") and not item.get("trial")
            and build == item.get("from") and facts["updateBuild"] == item.get("to")
            and (raw.get("updateDeferred") is True or facts["wechatWindow"] == "blocked" or _busy(conn, now)
                 or not conn.execute("SELECT 1 FROM kv_state WHERE key='delivery:pause' AND value=?",
                                     (item["pause"],)).fetchone())):
        _release(conn, item)
        return result
    if (raw.get("updateDeferred") is True or facts["wechatLogin"] != "online" or facts["desktopState"] != "available"
            or not facts["listenerActive"] or facts["receivingPaused"] or facts["pendingReceipts"] != 0):
        return result

    owner = conn.execute("SELECT value,updated_at FROM kv_state WHERE key='delivery:owner'").fetchone()
    if item:
        previous = item.get("owner")
        if previous == tag:
            if (state == "staged" and build == item.get("from") and target == item.get("to")
                    and facts["updateBuild"] == target and not item.get("trial")):
                result["action"] = "switch"
            return result
        if state == "trial" and build == item.get("to") == target and item.get("trial", tag) == tag:
            _write(conn, dict(item, trial=tag), now)
            result["action"] = "confirm"
            return result
        committed = state == "active" and build == item.get("to") == target and tag == item.get("trial")
        reverted = state == "rolled_back" and build == item.get("from")
        if committed or reverted:
            # Give up only our own hold and the departing sender's lease.
            _release(conn, item)
            if owner and _tag(owner[0]) == previous:
                conn.execute("DELETE FROM kv_state WHERE key='delivery:owner'")
            result["action"] = "active" if committed else "wait"
        return result

    if build == target:
        result["action"] = "wait" if state == "trial" else "active"
    elif state != "staged":
        result["action"] = "check"
    elif (facts["updateBuild"] == target and facts["wechatWindow"] != "blocked"
          and owner and owner[0] == raw.get("instanceId")
          and 0 <= now - owner[1] < 60 and not claims_paused(conn, now) and not _busy(conn, now)):
        pause = str(now + PAUSE_SECONDS)
        conn.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES('delivery:pause',?,?)",
                     (pause, now))
        _write(conn, {"owner": tag, "from": build, "to": target, "pause": pause}, now)
        result["action"] = "switch"
    return result
