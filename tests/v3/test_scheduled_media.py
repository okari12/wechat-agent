"""Real scheduler, read loop, assets and delivery, with only external ports replaced."""

from dataclasses import replace

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.web import browser

from .native_support import ARTICLE, LINK, names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_controlled_browser import browse, fields
from .test_diagnostics import followup
from .test_job_tasks import CAPS, MONDAY, ONCE, change, current, request
from .test_media import picture
from .test_public_reader import HOST, reader
from .test_read_assets import MOVIE, PICTURES, _search_clip, approved, confirm
from .test_read_assets import gallery as gallery  # noqa: PLC0414 - pytest fixture
from .test_video import movies as movies  # noqa: PLC0414 - pytest fixture

GRANTS = CAPS | {"links.media", "web.search", "links.read", "links.render"}


def schedule(r, objective="找个奶蛋视频发给我", output="video", trigger=ONCE, **options):
    args = request(r, trigger)
    args["task"].update(objective=objective, output=output, **options)
    change(r, **args)


def fire(r):
    r.now[0] = current(r).next_at
    assert r.app.register_due() == 1
    rid = r.app.work_one()
    assert rid
    return rid


def status(r, rid):
    return r.app.status(ROOM, ALICE, rid)


def arm(r):
    r.app.set_web(ROOM, enabled=True, browser=True, search=True)
    r.app.grant(ROOM, ALICE, GRANTS)


def test_due_search_to_verified_clip(gallery, movies):
    arm(gallery)
    gallery.app.native_read = replace(gallery.app.native_read, actions=True)
    task = {"objective": "给我找个奶蛋视频发给我", "sources": "public", "output": "video"}
    gallery.model.replies = [tools(("create", "schedule", {"op": "create", "task": task, "trigger": ONCE})), "到点找视频。"]
    run(gallery, "我睡觉了，两分钟后起床，两分钟后给我找个奶蛋视频发给我")
    spec = fields(gallery, "schedule")["task"]
    assert "video" in spec["properties"]["output"]["enum"] and "output" in spec["required"]
    assert current(gallery).format == "agent" and "本群" in deliver(gallery).text
    gallery.model.calls.clear()
    _search_clip(gallery, replace(ARTICLE, video=MOVIE))
    gallery.web.files[MOVIE] = movies[0].read_bytes()
    gallery.model.replies.extend([approved(gallery, (0,)), ""])
    rid = fire(gallery)
    assert gallery.web.downloads == [MOVIE]
    assert "include_media" in fields(gallery, "web_search") and "include_media" in fields(gallery, "web_fetch")
    assert not names(gallery.model.calls[0]) & {"memory", "schedule"}
    assert not fields(gallery, "attach").keys() & {"mention_user_ids", "reply_to"}
    assert result(gallery.model.calls[3], "media")["assets"][0]["mime"] == "video/mp4"
    assert status(gallery, rid)["outcome"] == "pending"
    assert deliver(gallery).kind == "video"
    assert status(gallery, rid)["outcome"] == "confirmed"
    assert not gallery.app.delivery.claim(ROOM, "desk")


def test_due_images_selected_from_search(gallery):
    arm(gallery)
    schedule(gallery, "搜两张照片发群里", "image", evidence="public", count=2)
    gallery.web.pages = [[replace(ARTICLE, images=PICTURES[:2])]]
    gallery.model.replies = [tools(("find", "web_search", {"query": "日本雪山", "include_media": True})),
                       approved(gallery, (0, 1), call="find"), ""]
    rid = fire(gallery)
    assert set(gallery.web.downloads) == set(PICTURES[:2])
    assert status(gallery, rid)["delivery"] == ["pending", "pending"]
    for _ in range(2):
        packet, state = confirm(gallery)
        assert state == "confirmed" and packet.kind == "image"
    assert status(gallery, rid)["outcome"] == "confirmed"


def test_due_screenshot_bound_link(trial, monkeypatch):
    arm(trial)
    trial.app.web = reader(lambda req: pytest.fail("unexpected HTTP"), allow_media=True)
    trial.app.set_video(ROOM, enabled=True, max_images=3)
    schedule(trial, "把这个网页截图发群里 " + HOST, "image")
    calls = []

    def render(http, url, **kw):
        kw["guard"]()
        calls.append((url, kw["screenshot"]))
        return browser.Rendered("ok", url, "合成页面", "脚本正文", picture("green", (800, 420)))

    monkeypatch.setattr(browser, "render", render)
    trial.model.replies = [browse("screenshot"), approved(trial, (0,), call="view"), ""]
    rid = fire(trial)
    assert calls == [(HOST, True)]
    packet, state = confirm(trial)
    assert packet.kind == "image" and state == "confirmed"
    assert status(trial, rid)["outcome"] == "confirmed"


def test_photo_cannot_complete_video_task_and_alert_is_not_result(gallery):
    arm(gallery)
    schedule(gallery, "把短视频发来 " + LINK)
    gallery.web.pages = [replace(ARTICLE, images=PICTURES[:1])]
    gallery.model.replies = [tools(("media", "web_fetch", {"target": "link1", "focus": "images"})),
                       approved(gallery, (0,)), "这是视频。", "这是视频。"]
    rid = fire(gallery)
    assert status(gallery, rid)["reason"] == "incomplete_material"
    gallery.app = gallery.reopen()
    notice = deliver(gallery)
    assert notice.kind == "text" and "没能完成" in notice.text and LINK not in notice.text
    assert not gallery.app.delivery.claim(ROOM, "desk")
    summary = status(gallery, rid)
    assert summary["state"] == "failed" and summary["delivery"] == []
    assert summary["failure_notice"] == "confirmed" and summary["outcome"] != "confirmed"
    prompt = followup(gallery, "ask")
    assert "把短视频发来" in prompt["last_activity"]["objective"]
    assert LINK not in str(prompt) and prompt["last_issue"]["delivery"]["state"] == "none"


def test_repeated_failure_deduplicates_until_next_different_result(gallery):
    arm(gallery)
    schedule(gallery, trigger=MONDAY)
    for i in range(3):
        gallery.model.replies = ["没找到。", "没找到。"]
        rid = fire(gallery)
        assert status(gallery, rid)["reason"] == "incomplete_material"
        if not i:
            assert "没能完成" in deliver(gallery).text
            gallery.app = gallery.reopen()
        else:
            assert status(gallery, rid)["failure_notice"] == "merged"
        assert not gallery.app.delivery.claim(ROOM, "desk")
    gallery.app.native_read = None
    rid = fire(gallery)
    assert status(gallery, rid)["reason"] == "job_connection_changed"
    assert "连接" in deliver(gallery).text


@pytest.mark.parametrize("initial", [True, False])
def test_media_and_browser_require_creation_and_current_grants(gallery, initial):
    arm(gallery)
    gallery.web.allow_browser = True
    withheld = {"links.render", "links.media"}

    def disable():
        gallery.app.grant(ROOM, ALICE, GRANTS - withheld, denied=withheld)

    if not initial:
        disable()
    schedule(gallery, "查最新发布会的消息", "text")
    if initial:
        disable()
    else:
        arm(gallery)
    gallery.model.replies = ["本次没有查到。"]
    fire(gallery)
    assert {"web_search", "web_fetch"} <= names(gallery.model.calls[0])
    assert "browser" not in names(gallery.model.calls[0])
    for name in ("web_search", "web_fetch"):
        assert "include_media" not in fields(gallery, name)
    assert not gallery.web.downloads


@pytest.mark.parametrize("denial", ["grant", "room"])
def test_lost_media_access_reports_failed_occurrence_instead_of_silent_pause(gallery, denial):
    arm(gallery)
    schedule(gallery)
    if denial == "grant":
        gallery.app.grant(ROOM, ALICE, GRANTS - {"links.media"}, denied={"links.media"})
    else:
        gallery.app.set_video(ROOM, enabled=False)
    rid = fire(gallery)
    assert not gallery.model.calls and not gallery.web.downloads
    assert status(gallery, rid)["state"] == "failed" and status(gallery, rid)["delivery"] == []
    assert "权限" in deliver(gallery).text
    assert not gallery.app.delivery.claim(ROOM, "desk")


def test_cannot_delegate_more_than_current_media_quota(gallery):
    arm(gallery)
    with pytest.raises(Rejected, match="permission_denied"):
        schedule(gallery, "发四张图", "image", count=4)
    gallery.app.grant(ROOM, ALICE, GRANTS - {"links.media"}, denied={"links.media"})
    with pytest.raises(Rejected, match="permission_denied"):
        schedule(gallery)


@pytest.mark.parametrize("result", ["failed", "uncertain"])
def test_failed_delivery_notifies_once_unknown_delivery_never_replays(gallery, result):
    arm(gallery)
    schedule(gallery, "搜两张照片发群里", "image", count=2)
    gallery.web.pages = [[replace(ARTICLE, images=PICTURES[:2])]]
    gallery.model.replies = [tools(("find", "web_search", {"query": "雪山", "include_media": True})),
                       approved(gallery, (0, 1), call="find"), ""]
    rid = fire(gallery)
    delivery = gallery.app.delivery
    first = delivery.claim(ROOM, "desk")
    assert first.kind == "image"
    if result == "uncertain":
        assert delivery.begin(ROOM, "desk", first.attempt)
    assert delivery.receipt(ROOM, "desk", first.attempt, result) == result
    if result == "failed":
        alert = delivery.claim(ROOM, "desk")
        assert alert.kind == "text" and "没能发出" in alert.text
        assert status(gallery, rid)["delivery"] == ["failed", "cancelled"]
        assert delivery.receipt(ROOM, "desk", alert.attempt, "failed") == "failed"
        assert status(gallery, rid)["failure_notice"] == "failed"
    else:
        packet, state = confirm(gallery)
        assert packet.item != first.item and state == "confirmed"
        assert status(gallery, rid)["delivery"] == ["uncertain", "confirmed"]
        assert "failure_notice" not in status(gallery, rid)
    assert not delivery.claim(ROOM, "desk")


def test_cancel_or_revoke_prevents_leased_failure_notice(gallery):
    arm(gallery)
    schedule(gallery, trigger=MONDAY)
    gallery.model.replies = ["没找到", "没找到"]
    rid = fire(gallery)
    packet = gallery.app.delivery.claim(ROOM, "desk")
    assert packet.kind == "text"
    gallery.app.grant(ROOM, ALICE, GRANTS - {"schedule.agent"}, denied={"schedule.agent"})
    assert not gallery.app.delivery.begin(ROOM, "desk", packet.attempt)
    assert status(gallery, rid)["failure_notice"] == "cancelled"
    assert not gallery.app.delivery.claim(ROOM, "desk")


def test_new_success_resets_failure_streak(gallery):
    arm(gallery)
    schedule(gallery, "搜一张花的照片发到群里", "image", trigger=MONDAY)
    for index in range(3):
        if index == 1:
            gallery.web.pages = [[replace(ARTICLE, images=PICTURES[:1])]]
            gallery.model.replies = [tools(("find", "web_search", {"query": "花", "include_media": True})),
                               approved(gallery, (0,), call="find"), ""]
            rid = fire(gallery)
            assert confirm(gallery)[1] == "confirmed"
            assert status(gallery, rid)["outcome"] == "confirmed"
        else:
            gallery.model.replies = ["没找到", "没找到"]
            rid = fire(gallery)
            assert "没能完成" in deliver(gallery).text
            assert status(gallery, rid)["failure_notice"] == "confirmed"
        assert not gallery.app.delivery.claim(ROOM, "desk")


def test_explicit_count_is_distinct_not_repeated_handles(gallery):
    arm(gallery)
    schedule(gallery, "搜两张不同照片", "image", count=2)
    gallery.web.pages = [[replace(ARTICLE, images=PICTURES[:1])]]
    gallery.model.replies = [tools(("find", "web_search", {"query": "花", "include_media": True})),
                       approved(gallery, (0, 0), call="find"), "找到了两张。", "找到了两张。"]
    rid = fire(gallery)
    assert status(gallery, rid)["reason"] == "incomplete_material"
    assert "没能完成" in deliver(gallery).text
    assert not gallery.app.delivery.claim(ROOM, "desk")


def test_due_image_shortfall_delivers_verified_subset_and_records_partial(gallery):
    arm(gallery)
    schedule(gallery, "搜三张不同照片", "image", count=3, evidence="public")
    gallery.web.pages = [[replace(ARTICLE, images=PICTURES)]]
    gallery.web.files.update({PICTURES[0]: b"broken", PICTURES[1]: b"not an image"})
    gallery.model.replies = [
        tools(("find", "web_search", {"query": "花", "include_media": True})),
        approved(gallery, (0,), call="find"), "",
    ]
    rid = fire(gallery)
    assert "1/3" in deliver(gallery).text and confirm(gallery)[1] == "confirmed"
    with gallery.app.store.read() as db:
        row = db.execute("SELECT result,safe_code FROM goal_results WHERE run=? AND kind='attachment'", (rid,)).fetchone()
        assert tuple(row) == ("partial", "media_partial")
    assert not gallery.app.delivery.claim(ROOM, "desk")
