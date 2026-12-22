"""All public addresses resolve to fixtures. No page, model, device or DNS service is contacted."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import httpx
import pytest

from wechat_agent.v3.policy.egress import Egress
from wechat_agent.v3.web import browser as port
from wechat_agent.v3.web.http import Unsafe

from .native_support import run, tools
from .support import ALICE, ROOM
from .test_public_reader import BODY, HOST, reader, resolve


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
    binary = os.environ.get("WECHAT_V3_CHROMIUM")
    if not binary:
        with runner.sync_playwright() as pw:
            binary = pw.chromium.executable_path
    if not Path(binary).is_file():
        pytest.skip("Install Chromium or set WECHAT_V3_CHROMIUM to a test executable")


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
