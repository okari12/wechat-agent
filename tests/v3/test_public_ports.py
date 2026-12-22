"""All credentialed ports use a synthetic transport. No service account is required."""

import httpx
import pytest

from wechat_agent.v3.sites.services import Sources, Tavily, XPublic

from .native_support import FETCH, result, run, tools
from .support import ALICE, ROOM

STATUS = "https://x.com/alice/status/234?s=tracking"
TOKEN = "not-a-real-token"


def provider(r, values, cap=8, cls=XPublic):
    calls = []

    def respond(request):
        calls.append(request)
        response = values.pop(0)
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)

    service = cls(TOKEN, daily=cap, per_scope=cap, transport=httpx.MockTransport(respond))
    r.web.ports = Sources(**{"x" if cls == XPublic else "tavily": service})
    return calls


@pytest.mark.parametrize(
    "value,code",
    [
        (httpx.ReadTimeout("private"), "result_unknown"),
        (httpx.Response(403), "permission_denied"),
        (httpx.Response(302, headers={"location": "https://example.org"}), "service_unavailable"),
    ],
)
def test_no_blind_paid_replay_or_credential_forwarding(trial, value, code):
    calls = provider(trial, [value])
    trial.model.replies = [FETCH, "我知道"]
    rid = run(trial, "读一下 " + STATUS)
    assert len(calls) == 1 and calls[0].url.host == "api.x.com"
    assert result(trial.model.calls[1], "read")["safe_code"] == code
    assert trial.app.status(ROOM, ALICE, rid)["state"] == "committed" and not trial.web.calls


def test_identical_paid_request_has_one_reservation_even_after_switching_media(trial):
    trial.app.set_video(ROOM, enabled=True, max_images=3)
    trial.app.grant(ROOM, ALICE, {"links.read", "web.search", "links.media"})
    trial.web.allow_media = True
    calls = provider(trial, [httpx.ReadTimeout("private")], cls=Tavily)
    trial.model.replies = [
        tools(("one", "web_search", {"query": "聊天截图"})),
        tools(("two", "web_search", {"query": "聊天截图", "include_media": True})),
        "没读到",
    ]
    rid = run(trial, "搜索 聊天截图")
    assert len(calls) == 1 and result(trial.model.calls[-1], "two")["safe_code"] == "result_unknown"
    with trial.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM external_attempts WHERE run=?", (rid,)).fetchone()[0] == 1


def test_legacy_twitterapi_port_neither_follows_redirect_nor_echoes_key(caplog):
    from wechat_agent.v3.sites.services import TwitterApiIO

    calls = []

    def redirect(req):
        calls.append(req.url.host)
        assert req.headers["X-API-Key"] == TOKEN and TOKEN not in str(req.url)
        return httpx.Response(302, text=TOKEN, headers={"Location": "https://other.example/"})

    api = TwitterApiIO(TOKEN, daily=1, per_scope=1, transport=httpx.MockTransport(redirect))
    reply = api.post("1900000000000000001", 5)
    assert calls == ["api.twitterapi.io"] and not reply.pages
    assert reply.code == "service_unavailable" and TOKEN not in repr(reply) + caplog.text
