"""The retired provider's protocol is verified only with a fixed, in-process transport."""

import httpx
import pytest

from wechat_agent.v3.sites.services import Sources, TwitterApiIO

from .native_support import FETCH, result, run, tools
from .support import deliver

TOKEN = "fixture-only-value-with-no-access"
OWNER = {"id": "186", "userName": "alice", "isProtected": False}
POST = "1900000000000000001"
DIRECT = "https://mobile.twitter.com/alice/status/" + POST + "?a=1&ref_src=old"
ARTICLE = "https://x.com/i/article/" + POST
PHOTO = "https://pbs.twimg.com/media/fixture.jpg"
VIDEO = "https://video.twimg.com/ext_tw_video/" + POST + "/vid/320x240/film.mp4"


def feed(ident=POST, *, author=OWNER, cursor="", **fields):
    row = {
        "id": ident,
        "author": author,
        "text": "通知更新，周五开幕。",
        "possiblySensitive": True,
    }
    row.update(fields)
    return {"tweets": [row], "next_cursor": cursor, "has_next_page": bool(cursor)}


def service(*responses):
    pending = iter(responses)
    calls = []

    def respond(req):
        assert req.url.host == "api.twitterapi.io" and req.url.scheme == "https"
        assert (
            req.headers["X-API-Key"] == TOKEN
            and "authorization" not in req.headers
            and "cookie" not in req.headers
        )
        assert TOKEN not in str(req.url)
        calls.append(req.url)
        payload = next(pending)
        return (
            payload
            if isinstance(payload, httpx.Response)
            else httpx.Response(200, json=payload)
        )

    return TwitterApiIO(
        TOKEN, daily=9, per_scope=9, transport=httpx.MockTransport(respond)
    ), calls


def test_explicit_configuration_only_no_aliasing_of_official_credentials(monkeypatch):
    monkeypatch.delenv("TWITTERAPI_IO_KEY", raising=False)
    monkeypatch.setenv("WECHAT_V3_X_BEARER", "synthetic-official-source")
    with pytest.raises(ValueError):
        Sources.configured(["twitterapi_io"], 12, 10)
    monkeypatch.setenv("TWITTERAPI_IO_KEY", TOKEN)
    assert not Sources.configured([], 0, 0).x
    assert Sources.configured(["x"], 12, 10).x.name == "x_api"
    ports = Sources.configured(["twitterapi_io"], 12, 10)
    assert ports.x.name == "twitterapi_io" and TOKEN not in repr(ports) + str(
        ports.identity
    )
    with pytest.raises(ValueError):
        Sources.configured(["twitterapi_io", "x"], 10, 5)


def test_explicit_x_post_attribution_and_media_are_not_derived_from_tracking_fields(
    trial,
):
    assets = [
        {"type": "photo", "media_url_https": PHOTO},
        {
            "type": "video",
            "video_info": {
                "duration_millis": 2300,
                "variants": [
                    {"content_type": "video/mp4", "url": VIDEO, "bitrate": 250},
                    {"url": "https://unsafe.example/other.mp4", "bitrate": 400},
                ],
            },
        },
    ]
    x, calls = service(
        feed(extendedEntities={"media": assets}),
        feed(extendedEntities={"media": assets}),
    )
    trial.web.ports = Sources(x=x)
    trial.model.replies = [FETCH, "发布者通知周五开幕。\n[参考来源]"]
    run(trial, "看看这个帖子 " + DIRECT)
    item = result(trial.model.calls[1], "read")["items"][0]
    assert item["citation"] == "https://x.com/alice/status/[已隐藏]"
    reply = deliver(trial).text
    assert "周五" in reply and "https://x.com/alice/status/" + POST in reply
    assert len(calls) == 1 and calls[0].path == "/twitter/tweets"
    assert dict(calls[0].params) == {"tweet_ids": POST}
    assert TOKEN not in str(trial.model.calls)
    page = x.post(POST, 8).pages[0]
    assert page.images == (PHOTO + "?name=orig",) and page.video_candidates == (VIDEO,)
    assert page.duration == 2.3
    assert POST not in page.media_request(VIDEO).screen(VIDEO)


def test_article_blocks_become_primary_evidence_in_one_accounted_read(trial):
    article = {
        "id": POST,
        "title": "新展",
        "author": OWNER,
        "contents": [{"text": "新展周五开幕。"}, "分两场开放。"],
    }
    x, calls = service({"article": article})
    trial.web.ports = Sources(x=x)
    trial.model.replies = [FETCH, "周五开幕，分两场。\n[参考来源]"]
    rid = run(trial, "看看这篇长文 " + ARTICLE)
    assert len(calls) == 1 and calls[0].path == "/twitter/article"
    assert dict(calls[0].params) == {"tweet_id": POST}
    data = result(trial.model.calls[1], "read")
    assert data["items"][0]["citation"] == "https://x.com/i/article/[已隐藏]"
    assert "分两场" in data["items"][0]["text"] and ARTICLE in deliver(trial).text
    assert data["attempts"][0]["provider"] == "twitterapi_io"
    assert not trial.web.calls and TOKEN not in str(trial.model.calls)
    with trial.app.store.read() as db:
        rows = db.execute(
            "SELECT * FROM external_attempts WHERE run=?", (rid,)
        ).fetchall()
        assert len(rows) == 1 and TOKEN not in str(tuple(rows[0]))


def test_timeline_uses_pinned_owner_and_opaque_cursor(trial):
    x, calls = service(
        {"data": OWNER},
        feed(cursor="private-cursor"),
        {"data": feed("555", text="第二场取消")},
    )
    trial.web.ports = Sources(x=x)

    def follow():
        cursor = result(trial.model.calls[1], "read")["cursor"]
        return tools(("page", "web_fetch", {"target": "link1", "cursor": cursor}))

    trial.model.replies = [FETCH, follow, "第二场取消了。"]
    run(trial, "看看这个账号最近发的内容 https://x.com/alice/media")
    assert [req.path for req in calls] == [
        "/twitter/user/info",
        "/twitter/user/last_tweets",
        "/twitter/user/last_tweets",
    ]
    assert dict(calls[0].params) == {"userName": "alice"}
    assert (
        calls[2].params["userId"] == OWNER["id"]
        and calls[2].params["cursor"] == "private-cursor"
    )
    assert "private-cursor" not in str(trial.model.calls)
    assert "第二场取消" in str(trial.model.calls[-1])


def test_search_pagination_and_category_neutral_media():
    x, calls = service(feed(cursor="from-server"), feed("111"))
    result1 = x.search("展览", "", 10, media=True)
    assert result1.code == "ok" and result1.cursor == "from-server"
    assert (
        x.search("展览", result1.cursor, 10, media=True).pages[0].url.endswith("/111")
    )
    assert calls[-1].path == "/twitter/tweet/advanced_search"
    assert dict(calls[-1].params) == {
        "query": "展览 filter:media",
        "queryType": "Latest",
        "cursor": "from-server",
    }


@pytest.mark.parametrize(
    "case",
    [
        feed("999"),
        feed(author=dict(OWNER, protected=True)),
        feed(isPrivate=True),
        feed(author=dict(OWNER, isProtected=True)),
        feed(author={}),
    ],
)
def test_private_or_different_posts_cannot_become_evidence(case):
    x, _ = service(case)
    assert x.post(POST, 5).code == "access_wall"


def test_mismatched_account_timeline_and_article_are_rejected():
    x, _ = service(
        {"data": dict(OWNER, userName="another")},
        feed(author=dict(OWNER, id="999")),
        {"data": {"id": "123", "text": "wrong"}},
    )
    assert (
        x.lookup("alice", 8).code
        == x.timeline("186", "", 8).code
        == x.article(POST, 8).code
        == "access_wall"
    )


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (httpx.Response(429, headers={"retry-after": "6"}), "rate_limited"),
        (httpx.Response(503, text=TOKEN), "upstream_503"),
        (
            httpx.Response(302, headers={"Location": "https://other.example/"}),
            "service_unavailable",
        ),
        (httpx.Response(403, text=TOKEN), "permission_denied"),
        (feed(text=TOKEN), "result_unknown"),
        ({"status": "error", "message": TOKEN}, "result_unknown"),
    ],
)
def test_no_redirect_or_key_echo_in_results(reply, code, caplog):
    x, calls = service(reply)
    result1 = x.post(POST, 5)
    assert result1.code == code and not result1.pages
    assert len(calls) == 1 and TOKEN not in repr(result1) + caplog.text
    if code == "rate_limited":
        assert result1.retry_ms == 6000


def test_cli_allows_new_site_and_source_only_with_explicit_dependencies(
    tmp_path, capsys, monkeypatch
):
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    from wechat_agent.v3 import __main__ as service_module

    args = [
        "wechat_agent.v3",
        "--account",
        "account",
        "--peer",
        "group",
        "--member",
        "alice",
        "--device",
        "desktop",
        "--data",
        str(tmp_path / "isolated"),
        "--model",
        "demo",
        "--base-url",
        "https://example.org/",
        "--web",
        "--site",
        "douyin",
        "--public-source",
        "twitterapi_io",
        "--source-daily",
        "12",
        "--source-per-scope",
        "6",
    ]
    opened = []
    monkeypatch.setenv("WECHAT_V3_ADAPTER_TOKEN", "a" * 40)
    monkeypatch.setenv("TWITTERAPI_IO_KEY", TOKEN)
    monkeypatch.setattr(
        service_module, "provider_for", lambda _: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(service_module, "workers", lambda *args: nullcontext())
    monkeypatch.setattr(
        service_module.LocalGateway,
        "serve_forever",
        lambda srv, **kw: opened.append(srv.app.web),
    )
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit):
        service_module.main()
    assert TOKEN not in capsys.readouterr().err and not opened
    monkeypatch.setattr(sys, "argv", args + ["--native-read", "--search"])
    service_module.main()
    assert opened[0].ports.x.name == "twitterapi_io"
    assert opened[0].sites.find("v.douyin.com").extract
