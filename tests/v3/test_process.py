"""Exercise actual process death without closing the writer or unwinding an open transaction."""
import subprocess
import sys
from pathlib import Path

import pytest

from evals.v3.scenarios import MONDAY, MONTHLY
from wechat_agent.v3.app import Message
from wechat_agent.v3.reporting.render import FONTS
from wechat_agent.v3.scheduling.calendar import stamp

from .support import ALICE, MONTH, ROOM, ask, deliver, enable_tools

CHILD = """
import os
from pathlib import Path
import sys
from tests.v3.support import Model\nfrom tests.v3.native_support import tools\nfrom wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.app import Application
from wechat_agent.v3.contracts import Scope
from wechat_agent.v3.persistence.runtime import claim_run

path, clock, step = sys.argv[1:]
model = Model()
app = Application(Path(path), provider=model, native_read=NativeRead("responses", "sample", actions=True), merge_ms=0, clock=lambda: int(clock))
if step == "claimed":
    with app.store.write() as db:
        assert claim_run(db, int(clock))
elif step == "image":
    def disconnect(*args, **kwargs):
        assert list(app.store.root.glob("v3-report-*.png"))
        os._exit(13)
    with app.store.write() as db:
        db.create_function("disconnect", 0, disconnect)
        db.execute("CREATE TEMP TRIGGER crash_at_enqueue BEFORE INSERT ON outbox BEGIN SELECT disconnect(); END")
    model.replies.extend([tools(("r","group_report",{"period":"previous_week", "format":"image"})), "好", {}])
    app.work_one()
    raise RuntimeError("failed to reach image checkpoint")
elif step == "submit":
    scope = Scope("account", "group", "a")
    packet = app.delivery.claim(scope, "desk")
    assert app.delivery.begin(scope, "desk", packet.attempt)
else:
    raise ValueError("unknown crash point")
os._exit(13)
"""


def crash(rig, step):
    result = subprocess.run(
        [sys.executable, "-B", "-c", CHILD, str(rig.app.store.root), str(rig.now[0]), step],
        check=False,
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=12,
    )
    assert result.returncode == 13, result.stderr
    rig.app.close()
    rig.app = rig.reopen()
    enable_tools(rig)
    if step == "submit":
        rig.now[0] += 121000
    else:
        with rig.app.store.read() as db:
            expiry = db.execute("SELECT until_ms FROM runs WHERE state='running'").fetchone()[0]
        assert expiry > rig.now[0]
        rig.now[0] = expiry + 1
    with rig.app.store.read() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_process_dies_holding_generation_lease(rig):
    enable_tools(rig)
    run = rig.app.receive(ROOM, Message("a", ALICE, MONTHLY, rig.now[0], True))
    crash(rig, "claimed")
    from .native_support import tools

    rig.model.replies = [tools(("m", "schedule", MONTH)), "好"]
    assert rig.app.work_one() == run
    assert rig.app.status(ROOM, ALICE, run)["attempts"] == 2
    assert "已设置" in deliver(rig).text
    assert len(rig.app.jobs(ROOM, ALICE)) == 1


def test_process_dies_during_result_commit_after_png_is_written(rig):
    pytest.importorskip("PIL.Image")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    enable_tools(rig)
    rig.app.backfill(ROOM, [Message("a", ALICE, "校对", stamp(MONDAY))])
    run = rig.app.receive(ROOM, Message("b", ALICE, "上周群报长图", rig.now[0], True))
    crash(rig, "image")
    assert rig.app.report(ROOM, run) is None
    assert rig.app.delivery.claim(ROOM, "desk") is None
    assert rig.app.work_one() == run
    assert not rig.model.calls
    assert rig.app.report(ROOM, run)["total"] == 1
    assert deliver(rig).kind == "image"
    assert rig.app.delivery.claim(ROOM, "desk") is None


def test_process_dies_after_begin_no_repeat_submission(rig):
    run = ask(rig, "a", MONTHLY, MONTH)
    crash(rig, "submit")
    assert rig.app.delivery.claim(ROOM, "desk") is None
    info = rig.app.status(ROOM, ALICE, run)
    assert info["delivery"] == ["uncertain"]
    with rig.app.store.read() as db:
        attempt, = db.execute("SELECT id FROM attempts WHERE s=?", (ROOM.key,)).fetchall()
    rig.app.delivery.receipt(ROOM, "desk", attempt[0], "confirmed")
    assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["confirmed"]
