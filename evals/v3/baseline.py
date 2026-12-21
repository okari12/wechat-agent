"""Run with python -m evals.v3.baseline. No production paths or outbound connections."""
import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from wechat_agent.core.scheduler import claim_due_digests
from wechat_agent.storage.db import Database
from wechat_agent.storage.group_history import GroupHistory, period_since
from wechat_agent.tools.schedule_tools import parse_reminder_spec

from .scenarios import CN, FRIDAY, MONDAY, MONTHLY, history


def measure(root: Path) -> dict:
    db = Database(root / "control.db")
    try:
        output = {}
        for skewed in (False, True):
            name = "skewed" if skewed else "uniform"
            scope = "group:" + name
            with db.transaction() as conn:
                conn.executemany(
                    "INSERT INTO group_messages(scope_id,event_id,sender_id,sender_name,content,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    ((scope, name + eid, actor, actor, body, at / 1000)
                     for eid, actor, body, at in history(skewed)),
                )
            with patch("time.time", return_value=(MONDAY + timedelta(days=7)).timestamp()):
                report = GroupHistory(db, scope).report(MONDAY.timestamp())
            output[name] = {
                "total": report.total, "people": report.people, "sample": len(report.sample),
                "dates": sorted({datetime.fromtimestamp(row["created_at"], CN).day for row in report.sample}),
            }
        with patch("time.time", return_value=FRIDAY.timestamp()):
            output["week_start"] = datetime.fromtimestamp(period_since("本周")[0], CN).isoformat()
        with db.transaction() as conn:
            conn.execute("INSERT INTO scopes(scope_id,scope_type,conversation_id,enabled,updated_at)"
                         " VALUES('group:daily','group','daily',1,0)")
            conn.execute("INSERT INTO group_settings(scope_id,conversation_id,digest_time,updated_at)"
                         " VALUES('group:daily','daily','21:00',0)")
        output["claimed"] = len(claim_due_digests(db, now_dt=FRIDAY))
        db.close()
        db = Database(root / "control.db")
        output["claimable_after_restart"] = len(claim_due_digests(db, now_dt=FRIDAY))
        when, repeat, content = parse_reminder_spec(MONTHLY, now_dt=FRIDAY)
        output["monthly"] = [datetime.fromtimestamp(when, CN).isoformat(), repeat, content]
        return output
    finally:
        db.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(measure(Path(directory)), ensure_ascii=False, indent=2))
