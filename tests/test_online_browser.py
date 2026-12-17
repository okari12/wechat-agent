"""Real browser checks at phone and desktop widths, plus dependency-free asset checks."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time

import httpx
import pytest

from console_fixtures import panel
from test_console_hosting import free_port
from wechat_agent.console.access import Access, mobile_code
from wechat_agent.console.server import make_server
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.types import Scope

A = "group:a@chatroom"
TRACE = "a"*32


@contextmanager
def serve(panel, mobile):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    access = Access(panel.rt.config.data_dir / ".console")
    if mobile:
        seed = access.home / "mobile.key"
        seed.write_bytes(os.urandom(32))
        seed.chmod(0o600)
    with make_server(panel, access, port=port, mobile_origin=url if mobile else "") as srv:
        worker = threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        try:
            yield url, access
        finally:
            srv.shutdown()
            worker.join(1)


def test_remote_assets_share_the_local_menu_and_video_controls(panel):
    with serve(panel, False) as (url, access), httpx.Client(base_url=url, trust_env=False) as c:
        html = c.get("/").text
        assert 'data-online="mac"' in html and 'src="/app.js"' in html and 'src="/online.js"' in html
        assert 'href="/online.css"' in html
        common, remote = c.get("/app.js").text, c.get("/online.js").text
        assert "function videoSettings(" in common and "function videoSettings(" not in remote
        assert "videoSettings(" in remote and "renderNav(" in remote
        assert "login" in remote and "private-" not in html + remote
        assert c.get("/online.css").status_code == 200
        assert c.get("/../scripts/console/online.js").status_code == 404


def fixtures(panel):
    rt = panel.rt
    ScopedMemory(rt.db, Scope("group", A, "a@chatroom")).record_member("alice", "Alice")
    rt.sync_heartbeat(startup=False, adapter=dict(instanceId="sender", adapterVersion="a"*16,
             deliveryProtocol=2, wechatLogin="online", pendingReceipts=0, listenerActive=True,
             desktopState="available", updateState="active"))
    now = time.time()
    with rt.db.transaction() as c:
        c.execute("INSERT INTO inbound_events(event_id,scope_id,trace_id,received_at) VALUES('event',?,?,?)",
                  (A, TRACE, now))
        c.execute("INSERT INTO outbound_commands(command_id,conversation_id,trace_id,status,attempts,created_at,"
                  "updated_at,text) VALUES('out','a@chatroom',?,'sent',1,?,?,?)", (TRACE, now, now+0.7,
                  "<img src=x onerror=alert(1)>"))
    from wechat_agent.observability.writer import Recorder
    from wechat_agent.observability.events import record

    recorder = Recorder(rt.config)
    try:
        record(recorder, TRACE, "ingress", name="text")
        record(recorder, TRACE, "planner")
        record(recorder, TRACE, "model")
        record(recorder, TRACE, "review_cache", status="rejected", name="video_frame", reason="political_event")
        record(recorder, TRACE, "route", reason="agent_replied", status="queued")
    finally:
        recorder.close()
    root = rt.config.data_dir / "deploy_state"
    root.mkdir(exist_ok=True)
    (root/"release.json").write_text(json.dumps(dict(phase="active", target="1"*40, active="1"*40,
                                           running="2"*40, adapter="a"*16)))


@contextmanager
def browser(panel, width):
    pw = pytest.importorskip("playwright.sync_api")
    fixtures(panel)
    mobile = width < 760
    with serve(panel, mobile) as (url, access), pw.sync_playwright() as runner:
        app = runner.chromium.launch(channel=os.environ.get("CONSOLE_BROWSER", "msedge"), headless=True)
        try:
            page = app.new_page(viewport={"width":width,"height":900}, is_mobile=mobile, has_touch=mobile)
            errors = []
            page.on("pageerror", lambda e:errors.append(str(e)))
            page.set_default_timeout(4000)
            if mobile:
                page.goto(url)
                page.locator("#deviceCode").fill(mobile_code((access.home/"mobile.key").read_bytes(), time.time()))
                page.get_by_role("button", name="登录", exact=True).click()
            else:
                page.goto(url+"/#"+access.ticket())
            page.locator("#onlineOverview").wait_for()
            assert page.url == url + "/"
            assert "线上" in page.locator("#crumb").inner_text()
            assert "本机管理" not in page.locator("body").inner_text()
            assert page.locator("nav button").count() == 8
            assert not page.locator('[data-act=start],[data-act=stop],[data-act=pause]').count()
            yield page, access
            assert not errors
        finally:
            app.close()


def fit(p):
    assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    assert p.evaluate("""Array.from(document.querySelectorAll('main input,main select,main button')).every(
        e => !e.getClientRects().length || e.getBoundingClientRect().right <= innerWidth+1)""")


def go(page, tab, selector):
    page.locator(f'nav [data-act="tab{tab}"]').click()
    page.locator(selector).first.wait_for()
    fit(page)


@pytest.mark.parametrize("width", [1280, 390, 320])
def test_same_eight_tabs_show_real_data_and_live_writes(panel, width):
    with browser(panel, width) as (p, access):
        fit(p)
        assert "微信在线" in p.locator("#onlineOverview").inner_text()
        assert "222222222222" in p.locator("#onlineOverview").inner_text()
        go(p, 1, "#roomForm")
        p.locator('[data-opt="auto_url_summary"]').check()
        p.locator('[data-opt="persona"]').select_option("sample")
        p.locator("[data-act=saveRoom]").click()
        p.get_by_text("会话设置已生效",exact=True).first.wait_for()
        assert panel.rt._group_settings(A)["auto_url_summary"] == 1
        assert panel.dispatch("room",dict(scope=A))["persona"] == "sample"
        go(p, 2, "#roleText")
        p.locator("#roleText").fill("UI test")
        p.locator("[data-act=saveRole]").click()
        p.locator("dialog button[value=ok]").click()
        p.get_by_text("提示词已生效",exact=True).first.wait_for()
        assert (panel.rt.config.data_dir/"persona_prompts").is_dir()
        go(p, 3, "#message")
        p.locator("#message").fill("预览")
        go(p, 4, "#budgetDaily")
        p.locator("#budgetDaily").fill("1.5")
        p.locator("[data-act=saveBudget]").click()
        p.get_by_text("预算已生效",exact=True).first.wait_for()
        assert panel.dispatch("budget",{})["daily"] == "1.5"
        go(p, 5, "[data-act^=inspect-]")
        item = p.locator("[data-act^=inspect-]").first
        assert "中国政治" in item.inner_text()
        item.click()
        p.locator("#traceDetail").wait_for()
        details = p.locator("#traceDetail").inner_text()
        for expected in ("Planner → AgentLoop", "视频抽帧", "涉及政治事件", "命中拦截缓存"):
            assert expected in details
        fit(p)
        p.locator("[data-act=records-deliveries]").click()
        p.locator("#deliveryList").wait_for()
        p.locator("[data-act=records-messages]").click()
        p.locator("#messageList").wait_for()
        assert "<img src=x" in p.locator("#messageList").inner_text()
        assert not p.locator("#messageList img").count()
        p.locator("[data-act=records-compare]").click()
        p.locator("#comparisons").wait_for()
        fit(p)
        go(p, 6, "[data-video=video_send_max_mb]")
        p.locator("[data-video=video_send_max_mb]").fill("70")
        p.locator("[data-act=applyVideo]").click()
        p.get_by_text("视频设置已生效",exact=True).first.wait_for()
        assert panel.dispatch("video",{})["limits"]["video_send_max_mb"] == 70
        go(p, 7, "#member")
        p.locator("#member").select_option("alice")
        p.locator("#cap").select_option("group_mod")
        p.locator("[data-act=grantMember]").click()
        p.locator("dialog button[value=ok]").click()
        p.locator("[data-act^=revoke-]").first.wait_for()
        assert "group_mod" in panel.rt._load_member_capabilities(A,"alice")
        p.locator("#exit").click()
        p.locator("#onlineLogin").wait_for()
        assert not p.locator("#page #member").count()
        assert panel.rt.is_group_enabled("a@chatroom")


def test_disconnect_preserves_draft_and_rejects_stale_writes(panel):
    with browser(panel, 390) as (p, access):
        go(p, 6, "[data-video=video_send_max_mb]")
        field = p.locator("[data-video=video_send_max_mb]")
        field.fill("70")
        p.context.set_offline(True)
        p.locator("#page[inert]").wait_for(state="attached")
        assert "断开" in p.locator("#status").inner_text()
        current = panel.dispatch("video", {"with_read":True})
        newer = dict(current["limits"], video_send_max_mb=65)
        panel.dispatch("video", dict(limits=newer, with_read=True, read_limits=current["read_limits"],
                                    revision=current["revision"]))
        p.context.set_offline(False)
        p.locator("#page[inert]").wait_for(state="detached")
        assert field.input_value() == "70"
        p.locator("[data-act=applyVideo]").click()
        p.get_by_text("配置已发生变化", exact=False).first.wait_for()
        assert panel.dispatch("video", {})["limits"] == newer
        p.locator("[data-act=readVideo]").click()
        p.locator("dialog button[value=ok]").click()
        p.locator('[data-video=video_send_max_mb][value="65"]').wait_for()
        assert not p.evaluate("dirty")
        assert p.locator("#notice").is_hidden()


def test_role_and_voice_drafts_survive_independent_saves(panel):
    with browser(panel, 1280) as (p, access):
        go(p, 2, "#roleText")
        p.locator("#roleText").fill("First draft")
        p.locator("#voiceRate").fill("1.25")
        p.locator("[data-act=saveVoice]").click()
        p.get_by_text("音色设置已生效",exact=True).first.wait_for()
        assert p.locator("#roleText").input_value() == "First draft"
        assert p.evaluate("dirty")
        p.locator("nav [data-act=tab3]").click()
        p.locator("dialog button[value=cancel]").click()
        assert p.locator("#roleText").input_value() == "First draft"
        p.locator("[data-act=saveRole]").click()
        p.locator("dialog button[value=ok]").click()
        p.get_by_text("提示词已生效",exact=True).first.wait_for()
        assert not p.evaluate("dirty")
        assert p.locator("#voiceRate").input_value() == "1.25"


def test_preview_and_simulation_stay_on_the_panel(panel, monkeypatch):
    calls = []
    dispatch = panel.dispatch

    def simulate(action,args):
        if action in {"simulate","preview"}:
            calls.append(action)
            return dict(wav="UklGRg==", text="示例", cost=0.1)
        return dispatch(action, args)

    monkeypatch.setattr(panel, "dispatch", simulate)
    with browser(panel, 390) as (p, access):
        go(p, 2, "#roleText")
        p.locator("[data-act=tryVoice]").click()
        p.locator("#playback audio").wait_for()
        assert "费用" in p.locator("#playback").inner_text()
        go(p, 3, "#message")
        p.locator("#message").fill("单轮预览")
        p.locator("[data-act=simulate]").click()
        p.locator("#player audio").wait_for()
        assert calls == ["preview", "simulate"]
        access.revoke_all()
        p.locator("#refreshOnline").click()
        p.locator("#onlineLogin").wait_for()
        assert not p.evaluate("sessionStorage.getItem('onlineLogin')")
        assert "示例" not in p.locator("body").inner_text()


def test_unlimited_deployment_default_does_not_block_other_edits(panel):
    object.__setattr__(panel.rt.config, "group_hourly_cap", 0)
    with browser(panel, 390) as (p, access):
        go(p, 1, "#roomForm")
        field = p.locator('[data-opt="hourly_cap"]')
        assert field.evaluate("el=>el.checkValidity()")
        assert "不限" in p.locator("#roomForm").inner_text()
        field.fill("3")
        assert not field.evaluate("el=>el.checkValidity()")
        field.fill("")
        p.locator('[data-opt="auto_url_summary"]').check()
        p.locator("[data-act=saveRoom]").click()
        p.get_by_text("会话设置已生效",exact=True).first.wait_for()
        assert panel.dispatch("room",dict(scope=A))["group"]["hourly_cap"] == 0
        assert panel.rt._group_settings(A)["auto_url_summary"] == 1
        field.fill("15")
        p.locator("[data-act=saveRoom]").click()
        p.locator('[data-opt="hourly_cap"][value="15"]').wait_for()
        assert panel.dispatch("room",dict(scope=A))["group"]["hourly_cap"] == 15


def test_background_refresh_cannot_start_during_logout(panel):
    with browser(panel,1280) as (p, access):
        requests = []
        p.on("request",lambda r:requests.append(r.url.split("/")[-1]))
        p.evaluate("""async () => {
          const exiting=document.querySelector('#exit');
          exiting.click();
          await pollOnline();
        }""")
        p.locator("#onlineLogin").wait_for()
        assert "exit" in requests and "state" not in requests


@pytest.mark.parametrize("width", [320, 1280])
def test_modal_and_disk_space_are_independent_of_wechat_login(panel, width):
    with browser(panel, width) as (p, access):
        def update(window, free):
            panel.rt.sync_heartbeat(startup=False, adapter=dict(
                instanceId="sender", deliveryProtocol=2, wechatLogin="online", listenerActive=True,
                desktopState="available", wechatWindow=window, systemFreeMiB=free))
            p.evaluate("() => pollOnline(true)")
            fit(p)
            return p.locator("#onlineOverview").inner_text()
        blocked = update("blocked", 2045)
        assert "微信窗口被阻挡" in blocked and "2045 MiB" in blocked
        assert "暂停领取" in blocked and "监听中" in blocked
        assert p.locator("#status").inner_text() == "窗口被阻挡"
        assert "系统盘空间偏低" in update("enabled", 0)
        assert p.locator("#status").inner_text() == "微信在线"
        healthy = update("enabled", 8192)
        assert "8.00 GiB" in healthy and "系统盘空间偏低" not in healthy
        assert "窗口被阻挡" not in healthy
