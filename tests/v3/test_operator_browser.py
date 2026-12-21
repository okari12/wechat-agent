"""One console shell. Exercise functional parity on a desktop and a small touch screen."""
import os
import socket
from contextlib import closing, contextmanager

import pytest

from wechat_agent.console.access import mobile_code
from wechat_agent.console.hosting import Hosting
from wechat_agent.console.server import make_server
from wechat_agent.v3.console import protocol
from wechat_agent.v3.contracts import Message
from wechat_agent.v3.delivery import devices
from wechat_agent.v3.sites import Adapter, Registry
from wechat_agent.v3.web.reader import PublicReader

from .support import ALICE, MONTH, ROOM, ask, deliver
from .test_directory import GROUPS, SECOND
from .test_directory import ROOM as FIRST
from .test_directory import catalog as catalog  # noqa: PLC0414 - shared pytest fixture
from .test_operator_commands import PRIVATE
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture


@contextmanager
def website(r, width, *, narrow_ticket=""):
    pw = pytest.importorskip("playwright.sync_api")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port = sock.getsockname()[1]
    mobile = width < 760
    url = f"http://127.0.0.1:{port}"
    with closing(Hosting()) as hosting, pw.sync_playwright() as engine:
        hosting.add(make_server(r.panel, r.auth, port=port, mobile_origin=url if mobile else "", control=protocol))
        browser = engine.chromium.launch(channel=os.environ.get("CONSOLE_BROWSER","msedge"), headless=True)
        try:
            page = browser.new_page(viewport={"width":width,"height":912}, is_mobile=mobile, has_touch=mobile)
            errors = []
            page.on("pageerror", lambda err:errors.append(str(err)))
            page.set_default_timeout(5000)
            if mobile:
                r.now[0] += 30_000
                page.goto(url)
                code = mobile_code((r.auth.home/"mobile.key").read_bytes(),r.auth.clock())
                page.locator("#deviceCode").fill(code)
                page.get_by_role("button", name="登录", exact=True).click()
            else:
                page.goto(url + "/#" + (narrow_ticket or r.auth.ticket()))
            page.locator("#v3Scope").wait_for()
            assert page.url == url + "/" and "V3" in page.locator("#crumb").inner_text()
            yield page
            assert not errors
        finally:
            browser.close()


def fit(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    assert page.evaluate("""[...document.querySelectorAll('main input, main select, main button, main textarea')]
        .every(e => !e.getClientRects().length || e.getBoundingClientRect().right <= innerWidth+1)""")


def go(page, number, target):
    page.locator(f'nav [data-act="tab{number}"]').click()
    page.locator(target).first.wait_for()
    fit(page)


def action(page, name):
    page.locator(f'[data-act="{name}"]').first.click()


def setup(r):
    r.app.web = PublicReader(sites=Registry((Adapter(("sample.example",), duration=("sample",250)),)))
    r.app.receive(ROOM, Message("new","bob","<img src=x onerror=alert(1)>",r.now[0],author="群友"))
    ask(r,"make","每个月4号提醒发月报",MONTH)
    deliver(r)
    ask(r, "question", "你好", "你好。")
    deliver(r)
    devices.heartbeat(
        r.app,
        ROOM,
        "desk",
        {
            "protocol": 3,
            "instance": "1" * 32,
            "read": "ok",
            "desktop": "ready",
            "pending": 0,
            "blocked": 0,
            "receipts": 0,
            "rejected": 0,
        },
    )


@pytest.mark.parametrize("width",[1366,390,320])
def test_control_parity_on_real_browser(panel, width):
    r = panel
    setup(r)
    with website(r, width) as p:
        assert p.locator("nav button").count() == 8
        assert p.locator("#v3Scope").input_value() == ROOM.key
        p.locator("#onlineOverview").wait_for()
        assert "未定价 1 次" in p.locator("#page").inner_text()
        fit(p)
        go(p,1,"#plans")
        assert "每月" in p.locator("#plans").inner_text()
        action(p,"newPlan")
        p.locator("#planOwner").select_option(ALICE)
        p.locator("#planFormat").select_option("wordcloud")
        action(p,"createPlan")
        p.get_by_text("今日词云", exact=True).first.wait_for()
        assert len(r.app.jobs(ROOM, ALICE)) == 2
        go(p,2,'[data-path="persona.name"]')
        p.locator('[data-path="persona.name"]').fill("茶茶")
        action(p,"save-persona")
        p.get_by_text("已保存",exact=True).wait_for()
        assert r.app.persona(ROOM)["name"] == "茶茶"
        go(p,3,"#sampleText")
        r.model.replies = ["你好，今天想聊什么？"]
        p.locator("#sampleText").fill("你好呀")
        action(p,"preview")
        p.get_by_text("你好，今天想聊什么？",exact=True).wait_for()
        assert not r.app.delivery.claim(ROOM,"desk")
        go(p,4,'[data-path="limits.daily_calls"]')
        go(p,5,".trace-row")
        assert "发月报" not in p.locator("#page").inner_text()
        p.locator(".trace-row").first.click()
        p.locator("#traceDetail .stage").first.wait_for()
        assert "未定价 1 次" in p.locator("#traceDetail").inner_text()
        action(p,"history")
        p.locator('dialog button[value="ok"]').click()
        p.get_by_text("<img src=x onerror=alert(1)>",exact=True).wait_for()
        assert not p.locator("#page img").count()
        go(p,6,'[data-path="video.duration_s"]')
        p.locator('[data-profile="sample"]').fill("310")
        p.locator('[data-path="video.search_candidates"]').fill("5")
        p.locator('[data-path="video.max_images"]').fill("1")
        with p.expect_response(lambda req: req.url.endswith("/api/control") and
                               req.request.post_data_json["method"]=="PATCH") as save:
            action(p,"save-video")
        assert save.value.status == 200
        p.get_by_text("已保存",exact=True).wait_for()
        assert r.app.video_settings(ROOM)["site_duration_s"] == {"sample":310}
        assert r.app.video_settings(ROOM)["search_candidates"] == 5
        assert r.app.video_settings(ROOM)["max_images"] == 1
        assert p.locator('[data-path="video.search_candidates"]').input_value()=="5"
        go(p,7,"#memberActor")
        p.locator("#memberActor").select_option("bob")
        p.locator('[data-cap="media.read"]').check()
        p.locator('[data-deny="history.read"]').check()
        action(p,"save-grants")
        p.locator('dialog button[value="ok"]').click()
        p.get_by_text("授权来源 · 控制台",exact=True).wait_for()
        bob = next(m for m in r.mac.show()["data"]["members"] if m["actor"] == "bob")
        assert "media.read" in bob["explicit_grants"]
        assert "history.read" in bob["explicit_denials"] and "history.read" not in bob["capabilities"]
        assert p.locator('[data-deny="history.read"]').is_checked()
        p.locator("#v3Scope").select_option(PRIVATE.key)
        p.wait_for_function("id=>document.querySelector('#v3Scope').value===id", arg=PRIVATE.key)
        go(p,2,'[data-path="persona.name"]')
        assert not p.locator('[data-path="voice.transcribe_all"]').count()
        assert p.locator('[data-path="persona.name"]').input_value() == "助手"
        p.locator("#exit").click()
        p.locator("#onlineLogin").wait_for()
        assert not p.evaluate("sessionStorage.getItem('onlineLogin')")


def test_stale_draft_can_be_inspected_and_explicitly_discarded(panel):
    r = panel
    with website(r, 1220) as p:
        go(p,2,'[data-path="persona.name"]')
        name = p.locator('[data-path="persona.name"]')
        name.fill("本地草稿")
        r.phone.patch("new",r.phone.show()["revision"],"persona",{"name":"另一端的修改"})
        action(p,"save-persona")
        p.get_by_text("重新加载",exact=True).wait_for()
        assert name.input_value() == "本地草稿"
        action(p,"reload")
        p.locator('dialog button[value="ok"]').click()
        p.wait_for_function('()=>document.querySelector(\'[data-path="persona.name"]\')?.value==="另一端的修改"')


def test_group_monitor_has_no_management_routes_or_body_controls(panel):
    r = panel
    setup(r)
    ticket = r.auth.group_ticket(ROOM,ALICE,{"observe"})
    with website(r,1200,narrow_ticket=ticket) as p:
        assert p.locator("nav button:visible").count() == 2
        assert p.locator("#v3Scope option").count() == 1
        go(p,5,".trace-row")
        assert not p.locator('[data-act="history"]').count() and "发月报" not in p.locator("#page").inner_text()


def test_live_status_marks_stale_devices_and_revocation_closes_the_view(panel):
    r = panel
    setup(r)
    with website(r,1280) as p:
        p.get_by_text("收发就绪",exact=True).wait_for()
        r.now[0] += 31_000
        p.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        p.get_by_text("上次上报 · 可发送",exact=True).wait_for()
        assert p.locator("#status").inner_text() == "心跳超时"
        go(p,2,"#roleText")
        r.auth.revoke_all()
        p.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        p.locator("#onlineLogin").wait_for()
        assert not p.locator("#roleText").count() and not p.evaluate("sessionStorage.getItem('onlineLogin')")


def test_selected_sticker_and_edited_schedule_match_the_real_services(panel):
    from .test_media import offer, picture, put
    r = panel
    setup(r)
    r.app.set_media(ROOM, enabled=True)
    put(r, offer(r, "original-photo"), picture())
    with website(r, 390) as p:
        go(p,2,"#roleText")
        action(p,"history")
        p.locator('dialog button[value="ok"]').click()
        p.get_by_text("预览图片 1",exact=True).click()
        p.locator(".sticker-thumb").wait_for()
        put(r, offer(r, "later-photo"), picture("blue"))
        p.locator("#stickerLabel").fill("笑")
        action(p,"saveSticker")
        p.get_by_text("表情已保存",exact=True).wait_for()
        with r.app.store.read() as db:
            assert db.execute("SELECT event FROM stickers").fetchone()[0] == "original-photo"
        action(p,"removeSticker-0")
        p.locator('dialog button[value="ok"]').click()
        p.get_by_text("表情已移除",exact=True).wait_for()
        assert not r.app.stickers(ROOM)
        go(p,1,"#plans")
        action(p,"editPlan-0")
        p.locator("#planMonth").select_option("5")
        action(p,"createPlan")
        p.get_by_text("日程已更新",exact=True).wait_for()
        assert r.app.jobs(ROOM, ALICE)[0].rule["day"] == 5
        p.locator('[data-change="pause"]').click()
        p.locator('[data-change="resume"]').wait_for()
        assert r.app.jobs(ROOM, ALICE)[0].state=="paused"
        p.locator('[data-change="cancel"]').click()
        p.locator('dialog button[value="ok"]').click()
        p.get_by_text("当前没有日程",exact=True).wait_for()
        assert not r.app.jobs(ROOM, ALICE)


@pytest.mark.parametrize("width",[1366,390,320])
def test_same_named_groups_owner_confirms_account_and_selected_id(catalog,width):
    r = catalog
    if width<760:
        key=r.auth.home/"mobile.key"
        key.write_bytes(b"test-only-mobile-seed-for-console")
        key.chmod(0o600)
    name="<img src=x onerror=alert(1)> 同名"
    r.sync([dict(g,name=name) for g in GROUPS])
    # Phone sign-in moves this synthetic clock by one code step.
    if width<760:
        r.now[0]-=30000
    with website(r,width) as p:
        options=p.locator("#v3Scope option").all_text_contents()
        assert len(options)==2 and all(name in s and "@chatroom" in s for s in options)
        p.locator("#v3Scope").select_option(SECOND.key)
        go(p,1,'[data-act="scopeEnabled"]')
        assert not p.locator("main img").count()
        action(p,"scopeEnabled")
        text=p.locator("dialog[open]").inner_text()
        assert all(s in text for s in (name,SECOND.peer,SECOND.account,SECOND.key[:8]))
        p.locator('dialog button[value="ok"]').click()
        p.locator("#plans").wait_for()
        assert [g["peer"] for g in r.sync()["enabled"]]==[SECOND.peer]
        r.sync([GROUPS[1]])
        p.locator("#v3Scope").select_option(FIRST.key)
        p.get_by_text("群目录暂不可用，刷新后再试",exact=True).wait_for()
        assert not p.locator('[data-act="scopeEnabled"]').count()
        fit(p)
