"""An explicitly selected public notice, including its correction, must reach the delivery adapter."""

from dataclasses import replace
from pathlib import Path

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.illustration.render import Illustrator
from wechat_agent.v3.notices import source
from wechat_agent.v3.notices.render import draw, layout
from wechat_agent.v3.policy.egress import Egress
from wechat_agent.v3.reporting import render
from wechat_agent.v3.web.reader import Page
from wechat_agent.v3.workspace import assets

from .native_support import last_tool, names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_workbench import pick, preview

PAGE = Page(
    "ok",
    "https://library.example/news",
    "南岸图书馆春节开放安排",
    "2月4日至6日闭馆，2月7日起恢复开放。少儿阅览室每日 09:00—17:00 开放，仅限预约读者。"
    "更正：因设备检修，总馆恢复开放时间改为2月8日，分馆不变。",
)
OTHER = Page("ok", "https://museum.example/events", "北街博物馆", "周六免费，仅限持证学生，须预约。")
REQUEST = "查一下南岸图书馆春节开放安排，做张带日期和来源的通知海报。"
DIRECT = f"读公告 {PAGE.url} ，整理成通知卡。"
SEARCH = tools(("find", "web_search", {"query": "南岸图书馆 春节开放安排"}))
READ = tools(("article", "web_fetch", {"target": "link1"}))


def paint(ref="link1", palette="jade", key="card", **extras):
    return tools((key, "render_card", dict(ref=ref, palette=palette, **extras)))


def evidence(ref="link1", page=PAGE):
    return source.Article(ref, page.title, page.text, "library.example", page.url)


@pytest.fixture
def host(trial):
    pytest.importorskip("PIL")
    if not any(Path(p).is_file() for p in render.FONTS):
        pytest.skip("CJK font")
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.illustrator = Illustrator()
    r.app.set_skill(ROOM, "illustrations", enabled=True)
    r.app.grant(ROOM, ALICE, {"web.search", "links.read", "images.create", "media.read", "history.read"})
    return r


def test_search_opens_original_before_offering_card_and_selects_its_actual_source(host):
    r = host
    r.web.pages = [[OTHER, replace(PAGE, text="原定2月7日，详情见公告。")], PAGE]
    r.model.replies = [
        SEARCH,
        tools(("open", "web_fetch", {"target": "hit2"})),
        paint("hit2"),
        preview(r, "card"),
        pick(r, "card"),
        "总馆恢复时间更正为2月8日，少儿阅览室需预约。\n公告原文：[参考来源]",
    ]
    rid = run(r, REQUEST)
    assert [c[:2] for c in r.web.calls] == [("search", "南岸图书馆 春节开放安排"), ("read", PAGE.url)]
    assert not any("render_card" in names(c) for c in r.model.calls[:2])
    assert not r.app.jobs(ROOM, ALICE) and not r.app.memories(ROOM, ALICE)
    item = result(r.model.calls[2], "open")["items"][0]
    assert item["coverage"] == "article" and item["text"] == PAGE.text
    assert "render_card" in names(r.model.calls[2])
    text = deliver(r).text
    assert PAGE.url in text and "museum" not in text and "2月8日" in text and "已隐藏" not in text
    packet = deliver(r)
    assert packet.kind == "image" and assets.load_image(r.app.store.root, packet.asset) == draw(
        evidence("hit2"), "jade"
    )
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed", "confirmed"]


def test_card_without_caption_still_shows_a_complete_notice_and_source(host):
    r = host
    r.web.pages = [PAGE]
    r.model.replies = [READ, paint(palette="ink"), preview(r, "card"), pick(r, "card"), ""]
    run(r, DIRECT + "只发图，不用配文。")
    packet = deliver(r)
    assert packet.kind == "image" and assets.load_image(r.app.store.root, packet.asset) == draw(
        evidence(), "ink"
    )
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "state,code",
    [
        ("disabled", "feature_disabled"),
        ("grant", "permission_denied"),
        ("vision", "service_unavailable"),
        ("engine", "service_unavailable"),
        ("actions", "service_unavailable"),
    ],
)
def test_missing_drawing_capability_still_delivers_readable_source_and_reason(host, state, code):
    r = host
    if state == "disabled":
        r.app.set_skill(ROOM, "illustrations", enabled=False)
    elif state == "grant":
        r.app.grant(ROOM, ALICE, {"links.read", "web.search"})
    elif state == "engine":
        r.app.illustrator = None
    else:
        r.app.native_read = replace(
            r.app.native_read, **{"image_in" if state == "vision" else "actions": False}
        )
    r.web.pages = [PAGE]
    r.model.replies = [READ, paint(), PAGE.text + "海报暂时做不了。\n[参考来源]"]
    rid = run(r, DIRECT)
    assert all("render_card" not in names(c) for c in r.model.calls)
    text = deliver(r).text
    assert PAGE.text in text and PAGE.url in text and "已发送" not in text
    assert last_tool(r)["safe_code"] == code and "海报暂时做不了" in text
    with r.app.store.read() as db:
        assert (
            db.execute(
                "SELECT safe_code FROM diagnostic_steps WHERE run=? AND tool='render_card'", (rid,)
            ).fetchone()[0]
            == code
        )
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("status", ["snippet", "excerpt", "wall"])
def test_no_flyer_can_be_issued_from_a_teaser_a_wall_or_a_partial_page(host, status):
    r = host
    r.web.pages = (
        [[OTHER]]
        if status == "snippet"
        else [replace(PAGE, status="partial" if status == "excerpt" else "login_required")]
    )
    r.model.replies = [SEARCH if status == "snippet" else READ, "还缺原文，没法出海报。"]
    run(r, REQUEST if status == "snippet" else DIRECT)
    assert all("render_card" not in names(c) for c in r.model.calls)
    text = deliver(r).text
    assert text == "还缺原文，没法出海报。" and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("mode", ["unchecked", "unselected", "redraw", "revoked"])
def test_a_new_draft_or_an_excluded_request_cannot_reuse_a_prior_send_permit(host, mode):
    r = host
    r.web.pages = [PAGE]
    ops = [READ, paint()]
    if mode != "unchecked":
        ops.append(preview(r, "card"))
    if mode in ("redraw", "revoked"):
        ops.append(pick(r, "card"))
    if mode == "redraw":
        ops.append(paint(palette="ink", key="new"))

    def stop():
        if mode == "revoked":
            r.app.exclude(ROOM, "request")
        return "先核对海报。"

    r.model.replies = [*ops, stop, "图还没核实好。总馆改为2月8日恢复。"]
    run(r, DIRECT)
    if mode != "revoked":
        text = deliver(r).text
        assert text == "图还没核实好。总馆改为2月8日恢复。"
        assert result(r.model.calls[1], "article")["items"][0]["text"] == PAGE.text
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "bad,reason", [("临时闭馆时间暂未确定。", "notice_uncertain"), ("正文" * 225, "notice_length")]
)
def test_dubious_and_oversized_articles_get_an_honest_explanation(host, bad, reason):
    r = host
    r.web.pages = [replace(PAGE, text=bad)]
    answer = "闭馆时间没定，先不做通知图。" if reason == "notice_uncertain" else "这篇太长了，一张图排不完。"
    r.model.replies = [READ, paint(), answer]
    run(r, DIRECT)
    assert result(r.model.calls[2], "card")["safe_code"] == reason
    assert deliver(r).text == answer and not r.app.delivery.claim(ROOM, "desk")


def test_every_body_character_and_the_actual_source_fit_the_selected_layout(host):
    original = evidence()
    for body in [
        original.body,
        "最新安排更正为九月十日。" + "仅限已登记的预约读者参加，" * 24 + "不得转让。",
    ]:
        article = replace(original, body=body)
        _, titles, _, _, groups, source_lines, height = layout(article, render.typeface())
        assert "".join(titles) == original.title
        assert "".join(line for _, lines, _, _ in groups for line in lines) == body
        assert any(updated for _, _, updated, _ in groups)
        assert "".join(source_lines) == original.host and height <= 2440


def test_public_title_translation_keeps_contact_fields_local():
    release = Egress.bind(REQUEST).release
    assert release("Nanan library holiday hours")
    with pytest.raises(Rejected):
        release("南岸图书馆 春节开放安排 13800000000")


@pytest.mark.parametrize(
    "request_text",
    [
        "搜一下南岸图书馆的海报发我",
        "不要做海报，查一下周六图书馆开门吗",
        "翻译一下“查一下开放时间做张海报”",
        "查一下图书馆开放时间，做个通知卡先别发",
        "读这个链接，做一张通知卡私发给我 https://library.example/a",
    ],
)
def test_finding_describing_or_holding_a_poster_is_not_permission_to_create_one(host, request_text):
    host.model.replies = ["未生成。"] * 2
    run(host, request_text)
    assert not host.web.calls and not list(host.app.store.root.glob("*.png"))
    assert deliver(host).kind == "text" and not host.app.delivery.claim(ROOM, "desk")


def test_wrong_organization_with_same_dates_may_not_supply_a_card(host):
    r = host
    wrong = replace(PAGE, title="北岸图书馆春节开放安排", url="https://north.example/news")
    r.web.pages = [[wrong, PAGE], wrong, PAGE]
    r.model.replies = [
        SEARCH,
        tools(("read1", "web_fetch", {"target": "hit1"})),
        tools(("read2", "web_fetch", {"target": "hit2"})),
        paint("hit2"),
        preview(r, "card"),
        pick(r, "card"),
        "总馆改为2月8日恢复，少儿阅览室仅限预约。\n[参考来源]",
    ]
    run(r, REQUEST)
    assert "render_card" not in names(r.model.calls[2])
    text = deliver(r).text
    assert "2月8日" in text and "仅限预约" in text and "无需预约" not in text
    assert "north.example" not in text and "library.example" in text
    assert result(r.model.calls[4], "card")["source_ref"] == "hit2"
    assert deliver(r).kind == "image"


def test_semantic_footer_correction_survives_html_to_selected_image(host):
    from wechat_agent.v3.web.reader import _resolve

    r = host
    html = (
        f"<html><title>{PAGE.title}</title><article><p>{PAGE.text.split('更正')[0]}</p>"
        f"<footer>更正{PAGE.text.split('更正')[1]}</footer></article>"
        "<footer>站点导航 返回首页</footer></html>"
    )
    page = _resolve(PAGE.url, 200, "text/html", html)
    assert page.status == "ok" and "2月8日" in page.text and "站点导航" not in page.text
    r.web.pages = [page]
    r.model.replies = [READ, paint(), preview(r, "card"), pick(r, "card"), "留意最后的更正，总馆改为2月8日了。"]
    run(r, DIRECT)
    assert "改为2月8日" in deliver(r).text
    assert "改为2月8日" in result(r.model.calls[1], "article")["items"][0]["text"]
    assert assets.load_image(r.app.store.root, deliver(r).asset) == draw(evidence(page=page), "jade")


@pytest.mark.parametrize("mode", ["repeat", "invalid", "mixed", "mixed_restart", "new_selection"])
def test_a_failed_redraw_or_reselection_never_commits_the_old_attachment(host, mode, monkeypatch):
    from wechat_agent.v3.execution.task import Task
    from wechat_agent.v3.persistence.runtime import NATIVE_LEASE_MS

    from .native_support import receive
    from .test_task_runtime import Crash
    from .test_workbench import image_id

    r = host
    r.web.pages = [PAGE]

    def revise():
        key = image_id(r, "card")
        again = ("rev", "render_card", {"ref": "link1", "palette": "ink"})
        if mode == "repeat":
            return paint(key="rev")
        if mode == "invalid":
            return paint(key="rev", title="全部免费")
        if mode == "new_selection":
            again = ("rev", "attach", {"asset_ids": []})
        return tools(again, ("readagain", "web_fetch", {"target": key}))

    answer = "这次先说日期，改为2月8日了。"
    r.model.replies = [READ, paint(), preview(r, "card"), pick(r, "card"), revise, answer, answer]
    rid = receive(r, DIRECT)
    if mode == "mixed_restart":
        original = Task.save

        def crash_after_save(task, *args, **kwargs):
            original(task, *args, **kwargs)
            if kwargs.get("split"):
                raise Crash()

        with monkeypatch.context() as m:
            m.setattr(Task, "save", crash_after_save)
            with pytest.raises(Crash):
                r.app.work_one()
        profile = r.app.native_read
        r.app.close()
        r.now[0] += NATIVE_LEASE_MS
        r.app = r.reopen(profile)
        r.app.illustrator = Illustrator()
    assert r.app.work_one() == rid
    text = deliver(r).text
    assert text == answer and not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM rendered_assets WHERE submitted=1").fetchone()
    assert len(r.web.calls) == 1
