"""Real reader, native calls, disposable Chromium and FFmpeg. All page bytes are synthetic."""
import json
import time

import httpx
import pytest

from wechat_agent.v3.policy.egress import Egress
from wechat_agent.v3.web import browser as port
from wechat_agent.v3.web import browser_worker, clips
from wechat_agent.v3.web.http import Unsafe
from wechat_agent.v3.web.reader import Page

from .native_support import names, result, run, tools
from .support import ALICE, ROOM, deliver
from .test_controlled_browser import browser_trial, html, require_chromium
from .test_job_tasks import ONCE, change, current, request
from .test_public_reader import BODY, HOST, reader
from .test_read_assets import approved
from .test_read_assets import gallery as gallery  # noqa: PLC0414
from .test_video import movies as movies  # noqa: PLC0414

INDEX = "https://reading.example/videos/drama"
DETAIL = "/episode/42"


def command(key, action, **args):
    return tools((key, "browser", dict(args, action=action)))


def visit(trial, scheduled, prompt):
    if not scheduled:
        run(trial, prompt)
        return
    # An explicit public URL needs page access, not permission to search.
    trial.app.set_web(ROOM, enabled=True, search=False)
    trial.app.grant(ROOM, ALICE, {"links.read", "schedule.agent"}, denied={"web.search"})
    spec = request(trial, ONCE)
    spec["task"].update(objective=prompt + " " + INDEX, evidence="public", output="text")
    change(trial, **spec)
    trial.now[0] = current(trial).next_at
    assert trial.app.register_due() == 1 and trial.app.work_one()
    assert "web_search" not in names(trial.model.calls[0])


@pytest.mark.parametrize("scheduled", [False, True])
def test_first_turn_direct_url_html_index_follow_title_then_detail(trial, scheduled):
    hits = []

    def page(request):
        hits.append(request.url.path)
        assert request.url.host == "93.184.216.34"
        if request.url.path == DETAIL:
            return html("<article>" + BODY + "</article>")
        return html(f"""<title>剧集目录</title><main>
        <a href="javascript:void(0)">不支持</a><a href="/login">登录</a>
        <a href="/watch?token=never-release">不能读</a>
        <a href="{DETAIL}?utm_source=app#1"><b>最新</b>第42集</a>
        <a href="{DETAIL}">重复</a><a hidden href="/hidden">不可见</a>
        <a href="/3"><img alt="第3集封面"></a></main>""" +
                    "".join(f'<a href="/other/{i}">更多{i}</a>' for i in range(40)))

    def follow():
        links = result(trial.model.calls[-1], "toc")["items"][0]["links"]
        assert len(links) == 24 and "第42集" in links[0]["label"]
        assert links[1]["label"] == "第3集封面"
        assert "never-release" not in str(trial.model.calls)
        return tools(("detail", "web_fetch", {"target": links[0]["ref"]}))

    trial.app.web = reader(page)
    trial.model.replies = [tools(("toc", "web_fetch", {"target": INDEX})), follow, "第二页提到双口。"]
    visit(trial, scheduled, "从目录页点进去看看最新的那一集")
    assert hits == ["/videos/drama", DETAIL]
    assert result(trial.model.calls[-1], "detail")["items"][0]["text"] == BODY
    assert "双口" in deliver(trial).text


@pytest.mark.parametrize("scheduled", [False, True])
def test_navigation_only_page_offers_bounded_links_without_mistaking_menu_for_article(trial, scheduled):
    anchors = "".join(f'<a href="/p/{i}"><img alt="分集{i}"></a>' for i in range(40))
    page = f'<nav><a href="/login">登录</a><a hidden href="/private">隐藏</a>{anchors}</nav>'
    trial.app.web = reader(lambda req: html(page))
    trial.model.replies = [tools(("index", "web_fetch", {"target": INDEX})), "共有多个分集。"]
    visit(trial, scheduled, "请看目录")
    item, = result(trial.model.calls[-1], "index")["items"]
    assert not item["text"]
    labels = [link["label"] for link in item["links"]]
    # A navigation-only page offers at most 24 entries, including the discarded login link.
    assert labels == [f"分集{i}" for i in range(23)]


@pytest.mark.parametrize("target", [
    "http://127.0.0.1/private", "http://private.example/p", "https://example.org/?token=synthetic",
    "file:///etc/private", "https://example.org/%2577xid_fixture", "https://user@example.org/",
    "https://example.org/a?xsec_token=synthetic",
])
def test_open_url_never_inherits_registered_share_rights(trial, target):
    trial.app.web = reader(lambda req: pytest.fail("a restricted address reached HTTP"))
    trial.model.replies = [tools(("bad", "web_fetch", {"target": target})), "没有取到资料。"]
    run(trial, "查下公开资料")
    assert result(trial.model.calls[-1], "bad")["safe_code"] in {"invalid_arguments", "egress_denied"}


def test_untrusted_generic_video_cannot_bypass_egress_or_dns():
    web = reader(lambda _: pytest.fail("no transport"), allow_media=True).for_task(
        Egress(True, True, frozenset({"localonly"})))
    from wechat_agent.v3.web.reader import Page
    page = web.with_videos(Page("ok", HOST), ["file:///x", "http://127.0.0.1/clip.mp4", "/v?token=s",
                                               "/localonly/demo.mp4", "https://private.example/v.mp4"])
    assert page.video == "https://private.example/v.mp4"
    with pytest.raises(Unsafe, match="nonpublic"):
        web.download(page.video, None, kind="video", max_bytes=100, timeout_s=3)


def test_browser_snapshot_link_button_and_fresh_refs(trial):
    require_chromium()
    hits = []

    def page(req):
        hits.append(req.url.path)
        if req.url.path == DETAIL:
            return html("""<main><h2>第42集</h2>
                <form><button>提交</button></form><button onclick="this.after('片尾彩蛋')">展开</button></main>""")
        return html(f"""<h1>目录</h1><a href="{DETAIL}">详情</a>
            <a href="http://127.0.0.1/">本机</a><a href="/next?token=do-not-include">跳过</a>""")

    def click(previous, name, key):
        def select():
            tree = result(trial.model.calls[-1], previous)["snapshot"]
            assert "提交" not in str(tree) and "本机" not in str(tree)
            ref = next(n["ref"] for n in tree if n["name"] == name)
            assert ref.startswith("@e")
            return command(key, "click", ref=ref)
        return select

    r = browser_trial(trial, reader(page))
    r.model.replies = [command("start", "open", target=INDEX), click("start", "详情", "detail"),
                       click("detail", "展开", "expand"), command("refresh", "snapshot"),
                       command("stale", "click", ref="@e1"), "片尾有彩蛋。"]
    run(r, "从目录页点进去看详情，再展开")
    assert "browser" in names(r.model.calls[0]) and "do-not-include" not in str(r.model.calls)
    assert hits == ["/videos/drama", DETAIL, DETAIL, DETAIL]
    assert "片尾彩蛋" in result(r.model.calls[-1], "refresh")["items"][0]["text"]
    assert result(r.model.calls[-1], "stale")["safe_code"] == "stale_ref"
    assert "彩蛋" in deliver(r).text


@pytest.mark.parametrize("dynamic", ["src", "fetch"])
def test_discover_dynamic_video_through_broker_on_explicit_request(trial, movies, dynamic):
    require_chromium()
    raw = movies[0].read_bytes()
    hits = []
    js = ('document.querySelector("video").src="/clip.mp4"' if dynamic == "src" else 'fetch("/clip.mp4")')

    def serve(req):
        hits.append(req.url.path)
        if req.url.path == "/clip.mp4":
            return httpx.Response(200, content=raw, headers={"Content-Type": "video/mp4"})
        return html(f"<main>视频演示</main><video></video><script>{js}</script>")

    r = browser_trial(trial, reader(serve, allow_media=True))
    r.model.replies = [
        tools(("media", "web_fetch", {"target": INDEX, "focus": "video"})),
        approved(r, (0,)), "",
    ]
    run(r, "搜一个演示视频，把视频本体发出来")
    assert hits[:2] == ["/videos/drama"] * 2
    assert hits[-1] == "/clip.mp4"
    assert result(r.model.calls[-1], "media")["assets"][0]["mime"] == "video/mp4"
    assert deliver(r).kind == "video"


def test_no_fallback_on_wall_or_truncated_page(monkeypatch):
    from wechat_agent.v3.web import http

    monkeypatch.setattr(port, "render", lambda *_a, **_k: pytest.fail("no secondary request"))
    monkeypatch.setattr(clips, "embedded", lambda *_a, **_k: pytest.fail("no secondary parser"))
    monkeypatch.setattr(http, "LIMIT", 100)
    for markup in ("<body>请先登录后查看正文</body>", "<p>请完成人机验证</p>", "<main>" + BODY * 6):
        page = reader(lambda _, doc=markup: html(doc), allow_media=True).read(HOST, media=True, browser=True, video=True)
        assert not page.video


def test_launch_denial_has_a_closed_reason_and_no_retry(monkeypatch):
    assert browser_worker._failure(RuntimeError("Chromium sandboxing failed! /path-private")) == {
        "status": "browser_sandbox_denied"
    }
    assert "path-private" not in str(browser_worker._failure(RuntimeError("other /path-private")))
    assert "no-sandbox" not in str(browser_worker.FLAGS)
    monkeypatch.setattr(port, "WORKER", port.WORKER.with_name("missing_worker.py"))
    assert reader(lambda _: html(BODY)).browse(HOST).detail == "worker_missing"


def test_optional_parser_off_by_default_and_missing_install(monkeypatch):
    monkeypatch.delenv("WECHAT_V3_YTDLP", raising=False)
    monkeypatch.setattr(clips.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    assert not clips.embedded(HOST, BODY, time.monotonic()+3)
    monkeypatch.setenv("WECHAT_V3_YTDLP", "1")
    monkeypatch.setattr(clips, "find_spec", lambda name: None)
    assert not clips.embedded(HOST, BODY, time.monotonic()+3)


def test_offline_parser_accepts_html_only_and_cannot_forward_service_secrets(monkeypatch):
    monkeypatch.setenv("WECHAT_V3_YTDLP", "1")
    monkeypatch.setattr(clips, "find_spec", lambda name: True)

    def parse(argv, **kw):
        assert set(kw["env"]) == {"LANG", "HOME", "PATH", "TMPDIR"}
        assert "-I" in argv and "example" not in str(argv)
        assert b"opaque" not in kw["input"] and kw["input"].endswith(BODY.encode())
        return clips.subprocess.CompletedProcess(argv, 0, stdout=json.dumps(["https://cdn.example/a.mp4"]).encode())

    monkeypatch.setattr(clips.subprocess, "run", parse)
    assert clips.embedded(HOST+"?sign=opaque", BODY, time.monotonic()+4) == ["https://cdn.example/a.mp4"]


def test_online_ytdlp_fallback_fetches_generic_video_and_blocks_private_urls(gallery, movies, monkeypatch, tmp_path):
    import shutil
    import time

    from wechat_agent.v3.contracts import Rejected
    from wechat_agent.v3.web import clips

    end = time.monotonic() + 5
    for bad in ("http://127.0.0.1/v.mp4", "https://service.internal/v.mp4", "file:///etc/passwd"):
        with pytest.raises(Rejected, match="egress_denied"):
            clips.fetch_video(bad, tmp_path / "out.mp4", max_bytes=10_000_000, max_duration=60, end=end)

    called = []

    def fake_fetch(url, dest, *, max_bytes, max_duration, end):
        called.append((url, max_bytes, max_duration))
        shutil.copy2(movies[0], dest)

    monkeypatch.setattr(clips, "online_enabled", lambda: True)
    monkeypatch.setattr(clips, "fetch_video", fake_fetch)
    r = gallery
    r.app.set_video(ROOM, enabled=True, max_images=1)
    r.web.pages = [Page("unreadable", "https://video.example/watch?v=abc", "demo", "")]
    r.model.replies = [
        tools(("v", "web_fetch", {"target": "link1", "focus": "video", "purpose": "deliver"})),
        lambda: tools(("a", "attach", {"asset_ids": result(r.model.calls[-1], "v")["asset_ids"]})),
        "视频发给你了。",
    ]
    run(r, "把这个视频发群里 https://video.example/watch?v=abc")
    assert called and called[0][0] == "https://video.example/watch?v=abc"
    assert deliver(r).kind == "text"
    assert deliver(r).kind == "video"
