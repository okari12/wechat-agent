"""An operator can trace one synthetic task without reading cookies, raw links or other tasks."""
import json
import sqlite3

import httpx
import pytest

from scripts import v3_trace
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.delivery.transfer import Unavailable
from wechat_agent.v3.persistence.storage import Store, trace

from .http_support import running_gateway
from .native_support import FETCH, run
from .support import ALICE, ROOM, SYNTHETIC_KEY, deliver
from .test_public_reader import reader


def test_trace_upgrade_idempotent_and_detail_is_bounded(trial):
    trial.model.replies = ["你好"]
    rid = run(trial)
    root = trial.app.store.root
    trial.app.close()
    with sqlite3.connect(root / "v3.sqlite3") as db:
        for table, field in (("trace", "detail"), ("media", "reason"), ("adapter_sessions", "detail")):
            db.execute(f"ALTER TABLE {table} DROP COLUMN {field}")
    Store(root).close()
    store = Store(root)
    try:
        with store.write() as db:
            assert db.execute("SELECT DISTINCT detail FROM trace").fetchall()[0][0] == ""
            trace(db, ROOM.key, rid, "web", "response", 1, detail={
                "http_status": 415, "model": SYNTHETIC_KEY, "provider": "cookie: priv", "host": "client.private",
                "body": "不能保存正文" * 500, "fg": "#32770:群聊内容", "ms": 2})
            raw = db.execute("SELECT detail FROM trace ORDER BY seq DESC LIMIT 1").fetchone()[0]
            assert len(raw.encode()) <= 512 and json.loads(raw) == {"http_status": 415, "fg": "#32770", "ms": 2}
    finally:
        store.close()


def test_model_failure_records_safe_timing_not_exception(trial):
    def failed():
        trial.now[0] += 315
        raise TimeoutError(SYNTHETIC_KEY)

    trial.model.replies = [failed]
    rid = run(trial)
    with trial.app.store.read() as db:
        row = db.execute("SELECT detail FROM trace WHERE run=? AND code='model_timeout'", (rid,)).fetchone()
        assert json.loads(row[0]) == {"provider": "responses", "model": "sample", "ms": 315}


def test_live_wal_trace_cli_and_foreground_detail(trial, capsys):
    r = trial
    r.app.web = reader(lambda _: httpx.Response(415))
    r.model.replies = [FETCH, "网页读不了。"]
    rid = run(r, "帮我读 https://reading.example/hidden?x=notpublic")
    with running_gateway(r.app, register=False) as client, Device(r.app.store.root / "desk", client, ROOM, "desk") as d:
        for _ in range(2):
            d.heartbeat(read="ok", desktop="unfocused", rejected=0, detail="fg=#32770:保存")
        d.heartbeat(read="ok", desktop="ready", rejected=0)
    r.now[0] += 123
    deliver(r)
    db = r.app.store.path
    for selected in (["--run", rid[:10]], ["--event", "1"]):
        v3_trace.main(["--db", str(db), *selected])
        out = capsys.readouterr().out
        assert all(v in out for v in (rid, "events #1", "model_finished", "sample", "reading.example",
                                      '"http_status":415', "diagnostic_steps", "web_fetch", "attempts",
                                      "+123ms", "confirmed", "actual_layout"))
        assert out.count("#32770:保存") == 1 and "notpublic" not in out
    v3_trace.main(["--db", str(db)])
    summary = capsys.readouterr().out
    assert "model_calls=2" in summary and "123ms" in summary and "notpublic" not in summary


@pytest.mark.parametrize(("kind", "early"), [("image", True), ("image", False), ("video", False)])
def test_reason_follows_only_the_bound_run(trial, kind, early):
    r = trial
    r.app.set_media(ROOM, enabled=True)
    with running_gateway(r.app) as client, Device(r.app.store.root / "desk", client, ROOM, "desk") as d:
        d.stage(Message("m", ALICE, "素材", r.now[0], kind=kind))
        assert d.upload() == 1
        if early:
            d.upload_media(lambda *_: Unavailable("offscreen"))
        d.stage(Message("q", ALICE, "评价一下", r.now[0], True, reply_to="m"))
        assert d.upload() == 1
        r.model.replies = ["没拿到素材。"]
        rid = r.app.work_one()
        if not early:
            d.upload_media(lambda *_: Unavailable("offscreen"))
            assert r.app.work_one() == rid
        assert not d.media_pending()
        with r.app.store.read() as db:
            row, = db.execute("SELECT run,detail FROM trace WHERE stage IN ('clips','media') AND code='unavailable'")
            assert row["run"] == rid and json.loads(row["detail"])["reason"] == "offscreen"
