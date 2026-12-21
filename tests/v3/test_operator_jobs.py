
"""C09: one schedule identity and one set of checks from chat, phone and Mac."""
import pytest

from wechat_agent.v3.contracts import Message, Rejected

from .support import ALICE, MONTH, ROOM, WEEK, ask, deliver
from .test_operator_commands import OTHER
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture
from .test_operator_records import scoped

PATH = "/v3/jobs/"+ROOM.key


def post(client, change, actor=ALICE, key="jobs"):
    return client.request("POST", PATH+"/changes", {"request_id": key, "revision": client.show()["revision"],
                                                        "actor": actor, "change": change})


def test_jobs_share_identity_with_chat_and_guard_against_stale_time_and_duplicates(panel):
    r = panel
    ask(r, "chat", "每周五21点发本周的群报长图", WEEK)
    deliver(r)
    with pytest.raises(Rejected, match="duplicate_job"):
        post(r.phone, WEEK)
    initial, = r.mac.request("GET", PATH)["data"]["items"]
    assert initial["ref"] == r.app.jobs(ROOM, ALICE)[0].ref
    update = {"action": "edit", "ref": initial["ref"], "changes": {"hour":22}}
    assert post(r.mac, update) == post(r.mac, update)
    with pytest.raises(Rejected, match="stale_job"):
        post(r.phone, {"action": "pause", "ref": initial["ref"]})
    current, = r.phone.request("GET", PATH)["data"]["items"]
    assert current["rule"]["hour"] == 22 and current["format"] == "image"
    post(r.phone, {"action": "run_now", "ref": current["ref"]}, key="try")
    post(r.phone, {"action": "run_now", "ref": current["ref"]}, key="try")
    runs = r.mac.request("GET", "/v3/runs/"+ROOM.key)["data"]["items"]
    assert sum(item["scheduled"] for item in runs) == 1
    post(r.phone, {"action": "pause", "ref": current["ref"]}, key="hold")
    assert not r.app.work_one()
    post(r.mac, {"action": "create", "trigger": WEEK["trigger"], "period": "today", "format": "wordcloud"}, key="cloud")
    assert {j.format: j.state for j in r.app.jobs(ROOM, ALICE)} == {"image":"paused","wordcloud":"active"}


def test_jobs_cannot_target_unknown_people_or_grant_schedule_rights(panel):
    r = panel
    only_mine = scoped(r, "schedule")
    r.app.receive(ROOM, Message("new-member", "bob", "普通发言", r.now[0]))
    once = dict(MONTH, trigger={"kind":"at", "after_minutes":12})
    for user, actor, args in [(only_mine, "bob", once), (r.mac, "missing", once),
                              (r.mac, "bob", WEEK), (scoped(r, "observe"), ALICE, WEEK)]:
        with pytest.raises(Rejected):
            post(user, args, actor)
    post(r.phone, once, "bob")
    post(only_mine, MONTH)
    listing = only_mine.request("GET", PATH)["data"]
    assert len(listing["items"]) == 1 and listing["actor"] == ALICE
    assert "bob" not in str(listing) and "发月报" not in str(listing)
    assert len(r.mac.request("GET", PATH)["data"]["items"]) == 2
    with pytest.raises(Rejected, match="unavailable"):
        only_mine.request("GET", "/v3/jobs/"+OTHER.key)
    with r.app.store.read() as db:
        assert "发月报" not in str([tuple(x) for x in db.execute("SELECT * FROM console_operations")])
