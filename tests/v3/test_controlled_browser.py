"""All public addresses resolve to fixtures. No page, model, device or DNS service is contacted."""
from __future__ import annotations

import os
import threading
import time
from io import BytesIO
from pathlib import Path

import httpx
import pytest

from wechat_agent.v3.policy.egress import Egress
from wechat_agent.v3.web import browser as port
from wechat_agent.v3.web.http import Unsafe
from wechat_agent.v3.workspace import assets

from .native_support import attachment_choices, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_media import picture
from .test_public_reader import BODY, BROWSER_SITES, HOST, POST, reader, resolve
from .test_read_assets import confirm


def html(raw):
    return httpx.Response(200, text=raw, headers={"content-type": "text/html", "set-cookie": "fixture=no"})


def browser_trial(r, web, *, browser=True, render=True, media=True):
    r.app.web = web
    r.app.set_web(ROOM, enabled=True, browser=browser)
    r.app.set_video(ROOM, enabled=True, max_images=3)
    grants = {"links.read", "history.read"}
    if render:
        grants.add("links.render")
    if media:
        grants.add("links.media")
    r.app.grant(ROOM, ALICE, grants, denied=set() if media else {"links.media"})
    return r


def browse(action="open", **params):
    return tools(("view", "browser", {"action": action, "target": "link1", **params}))


def fields(r, name="browser"):
    spec = next((t["function"] for t in r.model.calls[0]["tools"] if t["function"]["name"] == name), None)
    if not spec:
        return {}
    assert "attach" not in spec["description"] and "web_search" not in spec["description"]
    return spec["parameters"]["properties"]


def broker(web, guard=lambda: None):
    return port.Broker(web.http, time.monotonic() + 3, web._inspect_document, guard)


def require_chromium():
    runner = pytest.importorskip("playwright.sync_api")
    with runner.sync_playwright() as pw:
        binary = os.environ.get("WECHAT_V3_CHROMIUM") or pw.chromium.executable_path
    if not Path(binary).is_file():
        pytest.skip("Install Chromium or set WECHAT_V3_CHROMIUM to a test executable")


def exercise_screenshot(r):
    handles = []

    def observe():
        reply = result(r.model.calls[-1], "view")
        assert reply["safe_code"] == "ok" and reply["attempts"][0]["provider"] == "browser"
        assert "脚本正文" in reply["items"][0]["text"]
        handles.extend(reply["asset_ids"])
        assert handles == attachment_choices(r.model.calls[-1]) and len(handles) == 1
        return tools(("preview", "web_fetch", {"target": handles[0]}))

    def select():
        latest = r.model.calls[-1]
        assert result(latest, "preview")["preview"] == handles[0]
        assert latest["messages"][-1]["content"][1]["type"] == "image_url"
        assert not r.app.delivery.claim(ROOM, "desk")
        return tools(("pick", "attach", {"asset_ids": handles}))

    r.model.replies = [
        browse("screenshot", scroll=1, ref=None, cursor=""),
        observe, select, "脚本正文对应的截图。"
    ]
    run(r, "把这个网页第二屏截图发到群里 " + HOST)
    assert all(field["description"] for field in fields(r).values())
    assert handles and "脚本正文" in deliver(r).text
    packet, state = confirm(r)
    assert state == "confirmed" and packet.kind == "image"
    return assets.load_image(r.app.store.root, packet.asset)


def test_screenshot_review_local_preview_attach_and_confirm(trial, monkeypatch):
    calls = []
    png = picture("red", (1000, 550))

    def render(http, url, **kw):
        kw["guard"]()
        calls.append((url, kw["scroll"], kw["screenshot"]))
        return port.Rendered("ok", url, "合成页面", "脚本正文", png)

    monkeypatch.setattr(port, "render", render)
    r = browser_trial(trial, reader(lambda req: pytest.fail("unexpected HTTP"), allow_media=True))
    assert exercise_screenshot(r) == png
    assert calls == [(HOST, 1, True)]


def test_real_offline_chromium_script_scroll_screenshot_and_delivery(trial):
    require_chromium()
    requests = []

    def respond(req):
        assert req.url.host == "93.184.216.34"
        assert not ({"cookie", "authorization", "referer"} & set(req.headers))
        requests.append(req.url.path)
        if req.url.path == "/app.js":
            return httpx.Response(200, headers={"content-type": "text/javascript"}, text="""
                document.cookie='session=discard'; localStorage.setItem('example','ephemeral');
                window.addEventListener('scroll', () => {
                  if (window.scrollY >= 700) document.querySelector('article').innerText='脚本正文';
                });
            """)
        return html('<body style="height:1800px"><article>占位</article><script src="/app.js"></script></body>')

    web = reader(respond, allow_media=True)
    png = exercise_screenshot(browser_trial(trial, web))
    with pytest.importorskip("PIL.Image").open(BytesIO(png)) as image:
        assert image.size == (1024, 768) and image.format == "PNG"
    assert requests == ["/post", "/app.js"]
    # A second call gets no storage from the first, even on exactly the same origin.
    fresh = reader(lambda req: html("""<main></main><script>
        document.querySelector("main").innerText =
           (document.cookie || localStorage.getItem("example")) ? "leaked" : "clean";
        </script>""")).browse(HOST)
    assert fresh.status == "ok" and fresh.text == "clean"


@pytest.mark.parametrize("config,web_enabled,field", [
    ({"browser": False}, True, "render"),
    ({"render": False}, True, "render"),
    ({"media": False}, True, "screenshot"),
    ({}, False, "screenshot"),
])
def test_host_gates_fields_and_refuses_forged_calls(trial, monkeypatch, config, web_enabled, field):
    invoked = []
    monkeypatch.setattr(port, "render", lambda *a, **kw: invoked.append("browser"))
    web = reader(lambda req: invoked.append("http"), allow_browser=web_enabled, allow_media=True)
    r = browser_trial(trial, web, **config)
    r.model.replies = [browse("screenshot" if field == "screenshot" else "open"), "没有读取。"]
    run(r, "看看网页 " + HOST)
    assert not invoked and {"screenshot", "render", "scroll"}.isdisjoint(fields(r, "web_fetch"))
    if "media" in config:
        assert "screenshot" not in fields(r)["action"]["enum"] and "scroll" in fields(r)
    else:
        assert not fields(r)


def test_public_static_http_stays_lightweight_and_optional_values_are_omitted(trial, monkeypatch):
    calls = []
    monkeypatch.setattr(port, "render", lambda *a, **kw: pytest.fail("browser started"))
    web = reader(lambda req: calls.append(req.url.path) or html(BODY), sites=BROWSER_SITES, allow_media=True)
    r = browser_trial(trial, web)
    r.model.replies = [tools(("view", "web_fetch", {"target": "link1", "focus": "", "range": []})), "便携屏幕"]
    run(r, "读一下网页 " + POST)
    assert "render" not in fields(r, "web_fetch") and fields(r) and calls == ["/1234/Abcdef"]
    assert result(r.model.calls[-1], "view")["items"][0]["text"] == BODY


@pytest.mark.parametrize("outcome", ["blocked", "login_required", "browser_busy", "service_unavailable"])
def test_explicit_render_honest_failure_no_fallback_no_screenshot(trial, monkeypatch, outcome):
    calls = []

    def render(*args, **params):
        calls.append(params["screenshot"])
        return port.Rendered(outcome)

    monkeypatch.setattr(port, "render", render)
    r = browser_trial(trial, reader(lambda req: pytest.fail("no second channel"), allow_media=True))
    r.model.replies = [browse("screenshot"), "网页不可读。"]
    run(r, "看看这个网页并截图 " + HOST)
    item = result(r.model.calls[-1], "view")
    assert calls == [True] and item["status"] == outcome
    assert item["safe_code"] == ("access_wall" if outcome in ("blocked", "login_required") else outcome)
    assert not item.get("asset_ids") and not attachment_choices(r.model.calls[-1])


def test_disallowed_page_never_issues_screenshot(trial, monkeypatch):
    monkeypatch.setattr(port, "render", lambda *a, **kw: port.Rendered("ok", HOST, "", "未成年性暗示", picture()))
    r = browser_trial(trial, reader(lambda req: None, allow_media=True))
    r.model.replies = [browse("screenshot"), "不能转述。"]
    run(r, "页面截图 " + HOST)
    data = result(r.model.calls[-1], "view")
    assert not data.get("asset_ids") and data["safe_code"] == "policy_denied"
    assert not attachment_choices(r.model.calls[-1])


@pytest.mark.parametrize("kind", ["document", "script", "image", "fetch", "stylesheet"])
@pytest.mark.parametrize("forbidden", [
    "file:///tmp/file", "https://localhost/", "http://169.254.169.254/latest", "https://127.0.0.1/",
    "https://reading.example:8443/", "https://private.example/", "https://reading.example/?token=secret",
    "https://cdn.example/path/%2570rivatevalue",
])
def test_first_hop_and_redirect_obey_same_egress_and_dns_checks(kind, forbidden):
    calls = []
    boundary = Egress(True, True, frozenset({"privatevalue"}))

    def respond(req):
        calls.append(req.url.path)
        return httpx.Response(302, headers={"location": forbidden})

    web = reader(respond).for_task(boundary)
    with pytest.raises(Unsafe):
        broker(web).fetch(kind, forbidden)
    assert not calls
    with pytest.raises(Unsafe):
        broker(web).fetch(kind, HOST)
    assert calls == ["/post"]


@pytest.mark.parametrize("ip", ["127.0.0.2", "10.0.0.1", "169.254.169.254", "fe80::1", "::1", "::ffff:127.0.0.1"])
def test_mixed_public_and_private_dns_rejected_before_transport(ip):
    web = reader(lambda req: pytest.fail("nonpublic DNS"))
    web.http.resolve = lambda *a, **kw: resolve(*a, **kw) + [(None, None, None, None, (ip, 443))]
    with pytest.raises(Unsafe):
        broker(web).fetch("script", HOST)


def test_dns_rebinding_second_hop_is_revalidated_and_cookie_never_forwarded():
    checks, calls = [], []
    addresses = iter(["reading.example", "private.example"])
    web = reader(lambda req: calls.append(req) or httpx.Response(302, headers={
        "location": "/next", "set-cookie": "session=fake",
    }))
    web.http.resolve = lambda h, p, **k: resolve(next(addresses), p)
    with pytest.raises(Unsafe):
        broker(web, lambda: checks.append(1)).fetch("document", HOST)
    assert len(checks) == 2 and len(calls) == 1
    assert calls[0].url.host == "93.184.216.34" and calls[0].extensions["sni_hostname"] == "reading.example"


@pytest.mark.parametrize("status,raw,reason", [
    (401, "", "login_required"), (403, "", "blocked"), (429, "", "blocked"),
    (200, "请先登录后查看正文", "login_required"), (200, "Sign in to read", "login_required"),
    (200, '<form><input type="password"></form>', "login_required"),
    (200, "<div class='cf-turnstile'></div>", "blocked"),
    (200, "<div data-sitekey='gate'></div>", "blocked"),
    (200, '<iframe src="https://challenges.cloudflare.com/check"></iframe>', "blocked"),
    (200, "<iframe src='/hcaptcha/frame'></iframe>", "blocked"),
    (200, "<div class='g-recaptcha'></div>", "blocked"),
    (200, "Cloudflare Turnstile", "blocked"),
    (200, "安全验证", "blocked"), (200, "Verify you are human", "blocked"),
])
def test_access_barrier_never_reaches_dom(status, raw, reason):
    web = reader(lambda req: httpx.Response(status, text=raw, headers={"content-type": "text/html"}))
    with pytest.raises(port.Stop, match=reason):
        broker(web).fetch("document", HOST)


def test_static_reader_does_not_launch_a_browser_to_retry_a_gate(monkeypatch):
    monkeypatch.setattr(port, "render", lambda *a, **kw: pytest.fail("do not retry gates"))
    for response in (html("<div class='cf-turnstile'></div>"), html("登录后再读"), httpx.Response(403)):
        web = reader(lambda req, page=response: page, sites=BROWSER_SITES)
        page = web.read(POST, browser=True)
        assert page.status in ("login_required", "restricted") and not page.text


def test_budget_includes_all_redirects_bytes_and_subrequests(monkeypatch):
    web = reader(lambda req: html("x" * 200))
    with pytest.raises(port.Stop, match="media_too_large"):
        monkeypatch.setattr(port, "MAX_TOTAL", 300)
        task = broker(web)
        task.fetch("document", HOST)
        task.fetch("fetch", HOST)
    monkeypatch.setattr(port, "MAX_REQUESTS", 2)
    calls = []
    web = reader(lambda req: calls.append(req) or httpx.Response(302, headers={"location": "/next"}))
    with pytest.raises(port.Stop, match="budget_exhausted"):
        broker(web).fetch("script", HOST)
    assert len(calls) == 2
    monkeypatch.setattr(port, "LIMIT", 2)
    with pytest.raises(port.Stop, match="media_too_large"):
        broker(reader(lambda req: html("long page"))).fetch("document", HOST)


@pytest.mark.parametrize("scroll", [-1, 4, True, 1.5])
def test_scroll_is_bounded_even_without_tool_schema(scroll):
    assert reader(lambda req: None).browse(HOST, scroll=scroll).status == "invalid_arguments"


def test_no_playwright_or_chromium_does_not_break_plain_http(monkeypatch, tmp_path):
    web = reader(lambda req: html(BODY))
    monkeypatch.setattr(port, "find_spec", lambda name: None)
    assert web.browse(HOST).status == "service_unavailable"
    assert web.read(HOST, browser=True).text == BODY
    monkeypatch.setattr(port, "find_spec", lambda name: True)
    monkeypatch.setenv("WECHAT_V3_CHROMIUM", str(tmp_path / "missing"))
    assert web.browse(HOST).status == "service_unavailable"
    assert web.read(HOST).text == BODY


def test_slot_is_nonblocking_across_threads_processes_and_released_after_an_error(monkeypatch):
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(port, "find_spec", lambda name: True)
    web = reader(lambda req: pytest.fail("busy browser must not start HTTP"))
    with pytest.raises(RuntimeError, match="release"), port._slot(), ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(web.browse, HOST).result(timeout=1).status == "browser_busy"
        code = """
from wechat_agent.v3.web import browser as port
try:
    with port._slot():
        print("held")
except port.Stop as exc:
    print(str(exc))
"""
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                check=True, timeout=5)
        assert result.stdout.strip() == "browser_busy"
        raise RuntimeError("release")
    with port._slot():
        pass


@pytest.mark.parametrize("mode", ["hang", "crash", "invalid"])
def test_timeout_exception_and_invalid_worker_cleanup(tmp_path, monkeypatch, mode):
    marker = tmp_path / "worker-info"
    worker = tmp_path / "test-worker.py"
    worker.write_text(f"""
import json, os, sys, time
from pathlib import Path
args = json.loads(sys.stdin.readline())
assert 'WECHAT_V3_MODEL_KEY' not in os.environ
assert 'HTTP_PROXY' not in os.environ
assert Path.home().resolve() == Path.cwd().resolve() and args["end"] - time.monotonic() < 20
Path({str(marker)!r}).write_text(str(os.getpid()) + '\\n' + str(Path.cwd()))
if {mode!r} == "hang":
    time.sleep(10)
elif {mode!r} == "crash":
    sys.exit(17)
else:
    print('invalid')
""")
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "fixture")
    monkeypatch.setenv("HTTP_PROXY", "http://unusable.invalid/")
    monkeypatch.setattr(port, "find_spec", lambda name: True)
    monkeypatch.setattr(port, "WORKER", worker)
    start = time.monotonic()
    outcome = reader(lambda req: None).browse(HOST, timeout_s=1.8 if mode == "hang" else 60)
    assert outcome.status == ("read_timeout" if mode == "hang" else "service_unavailable")
    assert time.monotonic() - start < 3
    pid, root = marker.read_text().splitlines()
    assert not Path(root).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)
    with port._slot():
        pass


@pytest.mark.parametrize("markup,expected", [
    ('<script src="https://private.example/script.js"></script>', "policy_denied"),
    ('<script src="/redirect.js"></script>', "policy_denied"),
    ('<script src="/asset.js?x=privatevalue"></script>', "policy_denied"),
    ("<script>fetch('/submit', {method:'POST',body:'never sent'})</script>", "blocked"),
    ("<script>document.body.innerText='Ver'+'ify you are human'</script>", "blocked"),
    ("<script>document.body.innerText='Sign'+' in to continue'</script>", "login_required"),
])
def test_real_chromium_stops_at_runtime_barriers_and_subresource_denials(markup, expected):
    require_chromium()
    calls = []

    def serve(req):
        calls.append(req.url.path)
        if req.url.path == "/redirect.js":
            return httpx.Response(302, headers={"Location": "http://private.example/"})
        return html("<body>" + markup + "</body>")

    web = reader(serve, allow_media=True).for_task(Egress(True, True, frozenset({"privatevalue"})))
    outcome = web.browse(HOST, screenshot=True)
    assert outcome == port.Rendered(expected)
    assert calls == (["/post", "/redirect.js"] if "redirect.js" in markup else ["/post"])


def test_real_chromium_stalled_script_kills_process_group_and_removes_profile(monkeypatch):
    require_chromium()
    observed = []
    clean = port._cleanup

    def cleanup(proc, root):
        pid = Path(root) / "browser.pid"
        observed.append((proc, Path(root), int(pid.read_text()) if pid.exists() else 0))
        clean(proc, root)

    monkeypatch.setattr(port, "_cleanup", cleanup)
    start = time.monotonic()
    outcome = reader(lambda req: html("<body><script>while(true){}</script></body>")).browse(HOST, timeout_s=4)
    assert outcome == port.Rendered("read_timeout")
    assert time.monotonic() - start <= 4.5
    proc, root, chrome_pid = observed[0]
    assert proc.poll() is not None and not root.exists() and chrome_pid > 1
    for pid in (proc.pid, chrome_pid):
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)


def test_real_rendered_next_page_is_opaque_limited_to_three_and_scoped_to_run(trial):
    require_chromium()
    calls, cursors = [], []

    def serve(req):
        calls.append(req.url.path)
        n = len(calls)
        return html(f"""<main>本页公开内容编号是 {n}</main><script>
            const a = document.createElement('a'); a.rel = "next";
            a.href = '/p{n+1}'; document.body.appendChild(a);
        </script>""")

    r = browser_trial(trial, reader(serve))

    def advance():
        data = result(r.model.calls[-1], "view" if not cursors else "page2")
        cursor = data["cursor"]
        assert len(cursor) == 32 and "/" not in cursor and cursor not in cursors
        cursors.append(cursor)
        return tools((f"page{len(cursors)+1}", "browser", {"action": "navigate", "target": "link1", "cursor": cursor}))

    r.model.replies = [browse(), advance, advance, "三页内容已读。"]
    run(r, "请按顺序看看这篇文章前三页 " + HOST)
    assert calls == ["/post", "/p2", "/p3"]
    final = result(r.model.calls[-1], "page3")
    assert "cursor" not in final and "编号是 3" in final["items"][0]["text"]
    deliver(r)
    r.model.replies = [browse(cursor=cursors[0]), "无法使用该游标。"]
    run(r, "继续看看 " + HOST, key="other")
    assert result(r.model.calls[-1], "view")["safe_code"] == "invalid_arguments"
    assert len(calls) == 3


@pytest.mark.parametrize("target", ["https://other.example/p2", "http://reading.example/p2", HOST,
                                    HOST + "?token=private", "file:///tmp/foreign", HOST + "/captcha"])
def test_cross_origin_or_restricted_next_page_is_not_issued(target):
    task = broker(reader(lambda req: html(BODY)))
    task.fetch("document", HOST)
    assert task.continuation(target) == ""


def test_next_page_redirect_cannot_change_origin():
    requests = []
    task = broker(reader(lambda req: requests.append(req) or httpx.Response(
        302, headers={"location": "https://another.example/page"})))
    task.origin = ("https", "reading.example")
    with pytest.raises(port.Stop, match="policy_denied"):
        task.fetch("document", HOST)
    assert len(requests) == 1


def test_browser_revocation_stops_next_request_and_cancels_reply(trial, monkeypatch):
    from wechat_agent.v3.contracts import Rejected

    calls = []

    def revoke(*args, **params):
        params["guard"]()
        calls.append("first")
        trial.app.grant(ROOM, ALICE, {"history.read", "links.read"})
        with pytest.raises(Rejected):
            params["guard"]()
        calls.append("stopped")
        return port.Rendered("policy_denied")

    monkeypatch.setattr(port, "render", revoke)
    r = browser_trial(trial, reader(lambda req: None))
    r.model.replies = [browse()]
    rid = run(r, "读取这个动态网页 " + HOST)
    assert calls == ["first", "stopped"]
    assert r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert not r.app.delivery.claim(ROOM, "desk")


def test_browser_flags_on_local_handle_never_leave_the_workspace(trial, monkeypatch):
    calls = []

    def render(http, url, **kw):
        calls.append(url)
        return port.Rendered("ok", url, "", BODY, picture())

    r = browser_trial(trial, reader(lambda req: None, allow_media=True))
    monkeypatch.setattr(port, "render", render)

    def attempt():
        key = result(r.model.calls[-1], "view")["asset_ids"][0]
        return tools(("local", "browser", {"target": key, "action": "open"}))

    r.model.replies = [browse("screenshot"), attempt, "无法再次渲染本地图片。"]
    run(r, "看看这个页面截图 " + HOST)
    assert calls == [HOST] and result(r.model.calls[-1], "local")["safe_code"] == "invalid_arguments"


@pytest.mark.parametrize("path,reason", [
    ("/login", "login_required"), ("/signin/", "login_required"),
    ("/cdn-cgi/challenge-platform/start", "blocked"), ("/captcha/frame", "blocked"),
])
def test_redirect_to_access_gate_stops_before_any_second_request(path, reason):
    requests = []
    task = broker(reader(lambda req: requests.append(req) or httpx.Response(302, headers={"location": path})))
    with pytest.raises(port.Stop, match=reason):
        task.fetch("document", HOST)
    assert len(requests) == 1


def test_explicit_screen_height_and_size_limit_are_enforced(monkeypatch):
    require_chromium()
    monkeypatch.setattr(port, "MAX_PNG", 1024)
    web = reader(lambda req: html("<main style='height:9000px'>" + BODY + "</main>"), allow_media=True)
    assert web.browse(HOST, screenshot=True) == port.Rendered("media_too_large")


def test_chromium_distinguishes_article_topic_from_new_verification_prompt():
    require_chromium()
    article = "<title>安全验证的设计与实现</title><article>排查访问异常。" + BODY * 4 + "</article>"
    web = reader(lambda req: html(article))
    view = web.browse(HOST)
    assert view.status == "ok" and BODY in view.text
    gate = "<script>document.title = '安全' + '验证'</script>"
    web = reader(lambda req: html(article + gate), allow_media=True)
    assert web.browse(HOST, screenshot=True) == port.Rendered("blocked")


def test_visible_page_state_not_sdk_names_controls_browser():
    require_chromium()
    requests = []

    def serve(req):
        requests.append(req.url.path)
        if req.url.path.endswith(".js"):
            return httpx.Response(200, text="window.captcha = true;", headers={"content-type": "application/javascript"})
        return html('<script src="/captcha/vendor-341.js"></script><script>window.futureCaptcha=true</script>'
                    '<div style="display:none"><div class="g-recaptcha">人机验证</div></div>'
                    '<article>' + BODY + ' CAPTCHA 控件设计，登录后使用。</article>')

    web = reader(serve)
    view = web.browse(HOST)
    assert view.status == "ok" and BODY in view.text and "/captcha/vendor-341.js" in requests
    gate = ("<article>" + BODY * 4 + "</article><div id='form'> </div>"
            "<script>document.getElementById('form').className='cf-turnstile'</script>")
    assert reader(lambda _: html(gate)).browse(HOST).status == "blocked"


@pytest.mark.parametrize("extra", [
    "<script src='/never-seen-before/verify-captcha.js'></script>",
    "<script>window.thirdParty = {name: 'challenge-form', prompt: '去验证'}</script>",
    "<template><div class='h-captcha'></div></template>",
    "<div hidden><iframe src='/captcha/start'></iframe></div>",
    "<form action='/login'><input type='password'></form>",
])
def test_passive_security_widgets_and_sidebar_do_not_erase_visible_article(extra):
    raw = extra + "<article>" + BODY + "短文也可以讨论 CAPTCHA 或安全验证。</article>"
    page = reader(lambda _: html(raw)).read(HOST)
    assert page.status == "ok" and BODY in page.text


def test_parallel_optional_requests_fail_individually_in_real_browser():
    require_chromium()
    # Blocking the first two responses proves actual route concurrency, independent of wall clock.
    gates = threading.Barrier(3, timeout=2)
    lock = threading.Lock()
    seen = []
    active = peak = 0

    def serve(req):
        nonlocal active, peak
        path = req.url.path
        if path == "/post":
            return html('<body>main<script src="https://analytics.example/tracker.js"></script>'
                        '<img src="/not-needed.png">' +
                        "".join(f'<script defer src="/{n}.js"></script>' for n in range(6)) + "</body>")
        with lock:
            seen.append(path)
            batch = len(seen)
            active += 1
            peak = max(peak, active)
        try:
            if batch <= 3:
                gates.wait()
            if path == "/0.js":
                raise httpx.ReadTimeout("test")
            if path in ("/1.js", "/2.js"):
                return httpx.Response(403 if path == "/1.js" else 429)
            return httpx.Response(200, text=f'document.body.append("{path}");',
                                  headers={"content-type": "application/javascript"})
        finally:
            with lock:
                active -= 1

    view = reader(serve).browse(HOST)
    assert view.status == "ok" and not active and peak == 3
    assert sorted(seen) == [f"/{i}.js" for i in range(6)]
    assert "main" in view.text and all(f"/{i}.js" in view.text for i in (3, 4, 5))


def test_optional_timeout_does_not_relax_document_security_or_byte_ceiling(monkeypatch):
    def serve(req):
        if req.url.path == "/slow":
            assert req.extensions["timeout"]["read"] <= port.SUBRESOURCE_S
            raise httpx.ReadTimeout("deadline")
        return html(BODY)

    task = broker(reader(serve))
    assert task.fetch("document", HOST)
    assert task.fetch("image", HOST.replace("/post", "/slow")) is None
    assert task.fetch("font", HOST) is None
    assert task.total == len(BODY.encode()) and task.count == 2
    monkeypatch.setattr(port, "MAX_TOTAL", task.total)
    with pytest.raises(port.Stop, match="media_too_large"):
        task.fetch("fetch", HOST)
