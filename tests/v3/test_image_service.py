"""Exercise both API shapes through the production image plugin, with synthetic HTTP only."""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from wechat_agent.v3.contracts import Rejected, digest
from wechat_agent.v3.execution.tools import SINGLE_SEND_SECONDS, Policy
from wechat_agent.v3.hosted import image_setup
from wechat_agent.v3.hosted.image_port import VerifiedImage
from wechat_agent.v3.hosted.openai_images import BASE, MAX_RESPONSE
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.illustration.mandate import brief
from wechat_agent.v3.policy import metering

from . import test_cli
from .native_support import last_tool, names, run, tools
from .support import ALICE, ROOM, deliver
from .test_hosted_image import ALLOW, DRAW, ORDER, swatch
from .test_hosted_image import paid as paid  # noqa: PLC0414
from .test_illustration import pick, preview
from .test_operator_commands import OTHER
from .test_operator_commands import panel as panel  # noqa: PLC0414

TOPIC = "橘红色的纸船载着松树，漂在雪山脚下的湖面上，手工剪纸风格"
ORDER_LONG = "请用付费生图画一张" + TOPIC + "。"
DRAW_LONG = tools(("a", "create_image", {"prompt": TOPIC}))
PLAN = {
    "verification_id": "approved-v1",
    "native_model": "sample",
    "image_model": "approved-image",
    "allow_independent": True,
    "per_scope_daily": 1,
    "global_daily": 4,
    "reserve_yuan": 0.2,
}


@pytest.fixture
def api(trial, monkeypatch, tmp_path):
    r = trial
    r.calls = []
    r.profile = NativeRead("chat", "sample", True, endpoint=BASE + "/", actions=True)
    r.config_file = tmp_path / "plan.json"
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "active-connection")
    monkeypatch.setenv("WECHAT_V3_IMAGE_KEY", "independent-connection")

    def configure(profile=None, *, changes=None):
        r.config_file.write_text(json.dumps({**PLAN, **(changes or {})}))

        def respond(req):
            r.calls.append(req)
            return r.response(req)

        r.app.native_read = image_setup.configured(
            profile or r.profile,
            r.app.budget.rates,
            r.config_file,
            transport=httpx.MockTransport(respond),
        )
        return r.app.native_read

    r.configure = configure
    r.app.set_skill(ROOM, "hosted_image", enabled=True)
    r.app.grant(ROOM, ALICE, {"images.create", "hosted.image"})
    r.configure()
    return r


def output():
    return {
        "id": "ig1",
        "type": "image_generation_call",
        "status": "completed",
        "result": base64.b64encode(swatch()).decode(),
    }


def native(*items, **extra):
    return {"status": "completed", "model": "sample", "output": list(items), **extra}


@pytest.mark.parametrize("route", ["responses", "images", "codex_primary"])
def test_prefer_verified_native_or_preselect_independent_once(api, route):
    r = api
    hosted = route == "responses"
    if route == "images":
        r.configure(replace(r.profile, endpoint="https://service.example/v1"))
    if route == "codex_primary":
        r.configure(replace(r.profile, endpoint="", protocol="responses"))
    item = output()
    packet = native({"type": "reasoning"}, item) if hosted else {"data": [{"b64_json": item["result"]}]}
    r.response = lambda req: httpx.Response(200, json=packet)
    r.model.replies = [DRAW_LONG, ALLOW, preview(r), pick(r), "小猫上场了。"]
    rid = run(r, ORDER_LONG)
    (sent,) = r.calls
    body = json.loads(sent.content)
    assert len(body["safety_identifier"]) == 64
    assert body["safety_identifier"] == digest("image-user", ROOM.key, ALICE)
    assert "messages" not in body and "history" not in body
    if hosted:
        assert str(sent.url) == BASE + "/responses"
        assert sent.headers["authorization"] == "Bearer active-connection"
        assert body["input"] == TOPIC and body["model"] == "sample"
        assert body["tools"][0]["type"] == "image_generation"
        assert body["tools"][0]["model"] == "approved-image"
        assert body["max_tool_calls"] == 1 and body["tool_choice"] == "required"
        assert not body["store"] and not body["parallel_tool_calls"]
    else:
        assert str(sent.url) == BASE + "/images/generations"
        assert sent.headers["authorization"] == "Bearer independent-connection"
        assert body["prompt"] == TOPIC and body["n"] == 1 and body["model"] == "approved-image"
    assert "connection" not in repr(r.app.native_read.hosted_image.send_once)
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["pending", "pending"]
    assert deliver(r).text == "小猫上场了。"
    assert deliver(r).kind == "image"
    with r.app.store.read() as db:
        account = metering.summary(db, ROOM.key, r.now[0], run=rid)
        assert account["held"] == 200_000_000 and not account["nano"] and not account["uncertain"]
    run(r, ORDER, key="second")
    assert len(r.calls) == 1 and not r.model.replies


@pytest.mark.parametrize(
    "failure",
    [
        "timeout",
        "redirect",
        "truncated",
        "duplicate",
        "local_tool",
        "unknown",
        "invalid_status",
        "model",
        "base64",
        "bytes",
        "header",
        "duplicate_key",
        "shape",
        "mime",
    ],
)
def test_never_replay_uncertain_generation_or_invoke_secondary(api, failure):
    r = api
    item = output()

    def respond(req):
        if failure == "timeout":
            raise httpx.ReadTimeout("private-provider-detail")
        if failure == "redirect":
            return httpx.Response(307, headers={"location": "https://other.example/redirect"})
        if failure == "header":
            return httpx.Response(200, json=native(item), headers={"content-length": str(MAX_RESPONSE + 1)})
        if failure == "bytes":
            return httpx.Response(200, json=native(dict(item, result="A" * MAX_RESPONSE)))
        if failure == "duplicate_key":
            return httpx.Response(
                200, text='{"output":[],"output":[]}', headers={"content-type": "application/json"}
            )
        body = {
            "truncated": native(item, status="incomplete"),
            "duplicate": native(item, item),
            "local_tool": native(item, {"type": "function_call"}),
            "unknown": native(item, {"type": "web_search_call"}),
            "invalid_status": native(dict(item, status="failed")),
            "model": native(item, model="other"),
            "base64": native(dict(item, result="%%%")),
            "shape": {"status": "completed", "output": None},
            "mime": native(dict(item, output_format="jpeg")),
        }[failure]
        return httpx.Response(200, json=body)

    r.response = respond
    r.model.replies = [DRAW, "这次计费还不确定，先不重试了。"]
    rid = run(r, ORDER)
    assert len(r.calls) == 1 and r.calls[0].url.path == "/v1/responses"
    reply = deliver(r).text
    assert last_tool(r)["safe_code"] == "result_unknown"
    assert "计费" in reply and "private-provider-detail" not in reply + str(r.model.calls)
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM rendered_assets").fetchone()
        assert metering.summary(db, ROOM.key, r.now[0], run=rid)["uncertain"] == 1
    run(r, ORDER, key="another")
    assert len(r.calls) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"native_model": "other", "allow_independent": False},
        {"reserve_yuan": 0},
        {"reserve_yuan": -1},
        {"global_daily": 0},
        {"global_daily": False},
        {"per_scope_daily": 0},
        {"per_scope_daily": 9},
        {"image_model": ""},
        {"image_model": "https://example.org/"},
        {"allow_independent": "yes"},
        {"token": "no"},
    ],
)
def test_closed_startup_config(api, changes):
    with pytest.raises(ValueError):
        api.configure(changes=changes)


def test_no_implicit_credential_reuse_or_automatic_spend(api, monkeypatch):
    monkeypatch.delenv("WECHAT_V3_IMAGE_KEY")
    with pytest.raises(ValueError):
        api.configure(replace(api.profile, endpoint="https://service.example/v1"))
    with pytest.raises(ValueError):
        api.configure(replace(api.profile, actions=False))
    with pytest.raises(ValueError):
        api.configure(replace(api.profile, image_in=False))
    monkeypatch.delenv("WECHAT_V3_MODEL_KEY")
    with pytest.raises(ValueError):
        api.configure()
    api.model.replies = ["没有生成。"]
    run(api, "请画一张小猫插画")
    assert not api.calls and "create_image" in names(api.model.calls[0])


def test_included_drawing_is_not_filtered_by_billing_or_instruction_vocabulary(paid):
    r = paid
    profile = r.app.native_read
    r.app.native_read = replace(profile, hosted_image=replace(
        profile.hosted_image, billing="included", fee_nano=0, daily=2, per_scope=1))
    topic = "免费翻译教程封面，桌面上有一张地图"
    r.model.replies = [tools(("poster", "create_image", {"prompt": topic})), ALLOW, preview(r, "poster"), pick(r, "poster"), "请看。"]
    run(r, topic + "，做成清新的水彩风格。")
    assert [request.prompt for request in r.paid] == [topic]
    assert deliver(r).kind == "text" and deliver(r).kind == "image"


def test_verified_allowance_uses_one_slot_without_fixed_price(paid):
    r = paid
    profile = r.app.native_read
    port = replace(profile.hosted_image, billing="included", fee_nano=0, daily=2, per_scope=1)
    r.app.native_read = replace(profile, hosted_image=port)
    r.model.replies = [DRAW_LONG, ALLOW, preview(r), pick(r), "done"]
    run(r, "帮我画一张" + TOPIC)
    assert r.paid[0].prompt == TOPIC
    assert deliver(r).kind == "text" and deliver(r).kind == "image"
    with r.app.store.read() as db:
        charged = db.execute(
            "SELECT state,nano,reserved FROM model_usage WHERE stage='hosted_image'"
        ).fetchone()
        assert tuple(charged) == ("settled", 0, 0)
    run(r, "请画一张小猫插画", key="another")
    assert len(r.paid) == 1
    assert replace(profile, hosted_image=replace(port, daily=3)).key != r.app.native_read.key


@pytest.mark.parametrize(
    "bad",
    [
        "如果免费再画",
        "附上我的电话",
        "带群聊截图",
        "wxid_example",
        "查内部资料",
        "发给他",
        "先等我确认",
        "别扣费",
        "链接 https://example.org",
        "引用上图",
        "用我的密码",
        "再来两张",
    ],
)
def test_no_expansion_of_authorized_material(bad):
    run_info = {"request_key": "event:a", "revision": 1}
    with pytest.raises(Rejected):
        brief(run_info, {"body": ORDER + "，" + bad}, paid=True)
    assert not brief(run_info, {"body": ORDER, "reply_to": "x"}, paid=True)
    assert not brief(dict(run_info, revision=2), {"body": ORDER}, paid=True)


def test_no_zero_cost_paid_port_or_unbounded_subscription(paid):
    port = paid.app.native_read.hosted_image
    assert isinstance(port, VerifiedImage)
    for change in ({"fee_nano": 0}, {"billing": "included", "fee_nano": 0}, {"daily": -1}):
        with pytest.raises(ValueError):
            replace(port, **change)


@pytest.mark.parametrize(
    "status,code",
    [
        (400, "image_request_rejected"),
        (401, "image_service_denied"),
        (403, "image_service_denied"),
        (404, "image_request_rejected"),
        (422, "image_request_rejected"),
        (429, "rate_limited"),
        (503, "result_unknown"),
    ],
)
def test_upstream_refusals_stay_explainable_without_replay_or_leaking(api, status, code):
    api.response = lambda _: httpx.Response(status, text="not-a-public-message")
    api.model.replies = [DRAW, "没拿到图，先等等吧。"]
    rid = run(api, ORDER)
    assert len(api.calls) == 1
    text = deliver(api).text
    assert "not-a-public-message" not in text
    assert last_tool(api)["safe_code"] == code and text == "没拿到图，先等等吧。"
    assert "not-a-public-message" not in str(api.model.calls)
    with api.app.store.read() as db:
        row = db.execute("SELECT * FROM diagnostic_steps WHERE run=?", (rid,)).fetchone()
        assert code in tuple(row)
        assert "not-a-public-message" not in repr(tuple(row))
        assert ("upstream_503" if status == 503 else code) in str(row[-1])
        charged = db.execute("SELECT state FROM model_usage WHERE stage='hosted_image'").fetchone()[0]
        assert charged == ("uncertain" if status == 503 else "rejected")
        # The count limit includes rejections. No automatic retry or provider switch.
        with pytest.raises(Rejected, match="daily_limit"):
            api.app.native_read.hosted_image.check_limit(db, ROOM.key, api.now[0])


def test_only_single_send_tools_may_request_a_longer_timeout(api):
    for options in ({}, {"external": True}, {"exclusive": True, "external": True, "retry_read": True}):
        with pytest.raises(ValueError):
            Policy(timeout_s=SINGLE_SEND_SECONDS, **options)
    api.model.replies = [DRAW, "没有生成"]
    api.response = lambda _: httpx.Response(429)
    run(api, ORDER)
    assert 30 < api.calls[0].extensions["timeout"]["read"] <= SINGLE_SEND_SECONDS


def test_scoped_counter_and_global_cap_do_not_expose_other_groups(api):
    api.configure(changes={"global_daily": 1})
    api.response = lambda _: httpx.Response(401)
    api.model.replies = [DRAW, "生成失败"]
    run(api, ORDER)
    port = api.app.native_read.hosted_image
    with api.app.store.read() as db:
        assert port.status(db, ROOM.key, api.now[0])["used"] == 1
        assert port.status(db, OTHER.key, api.now[0])["used"] == 0
        with pytest.raises(Rejected, match="daily_limit"):
            port.check_limit(db, OTHER.key, api.now[0])
        port.check_limit(db, ROOM.key, api.now[0] + 86400000)
    assert (
        api.configure(changes={"verification_id": "other", "global_daily": 1}).hosted_image.identity
        != port.identity
    )


def test_mac_and_phone_show_the_service_and_keep_credentials_private(panel, tmp_path, monkeypatch):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(PLAN))
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "dummy-private-value")
    profile = NativeRead("chat", "sample", True, endpoint=BASE, actions=True)
    panel.app.native_read = image_setup.configured(profile, panel.app.budget.rates, plan)
    for client in (panel.mac, panel.phone):
        view = client.show()["data"]
        assert view["services"]["image_service"] == {
            "route": "responses",
            "billing": "metered",
            "used": 0,
            "limit": 1,
        }
        assert "dummy-private-value" not in str(view)


@pytest.mark.skipif(sys.platform == "win32", reason="Local application process lifecycle")
def test_configured_cli_starts_without_implicitly_granting_the_image_tool(tmp_path, monkeypatch):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(PLAN))
    monkeypatch.setenv("WECHAT_V3_IMAGE_KEY", "fake-test-only")
    original = test_cli.command

    def entry(root, endpoint):
        return original(root, endpoint) + [
            "--native-read",
            "--native-actions",
            "--vision",
            "--image-service",
            str(plan),
        ]

    monkeypatch.setattr(test_cli, "command", entry)
    with (
        test_cli.service(tmp_path, "http://127.0.0.1:1"),
        closing(sqlite3.connect(Path(tmp_path) / "v3.sqlite3")) as db,
    ):
        assert "hosted.image" not in {row[2] for row in db.execute("SELECT * FROM grants")}
        assert not db.execute("SELECT 1 FROM model_usage").fetchone()


@pytest.mark.parametrize("width", [1366, 390, 320])
def test_operator_sees_active_route_and_index_on_desktop_and_phone(panel, tmp_path, monkeypatch, width):
    from types import SimpleNamespace

    from .test_operator_browser import go, setup, website
    from .test_semantic_history import Tiny

    setup(panel)
    config = tmp_path / "plan.json"
    config.write_text(json.dumps(PLAN))
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "synthetic-browser-test-key")
    profile = NativeRead("chat", "sample", True, endpoint=BASE, actions=True)
    panel.app.native_read = image_setup.configured(profile, panel.app.budget.rates, config)
    panel.app.history_encoder = Tiny()
    panel.app.history_encoder.reranker = SimpleNamespace(version="pair-test")
    with website(panel, width) as page:
        go(page, 4, '[data-path="history_index.mode"]')
        assert "本地精排可用" in page.locator("#page").inner_text()
        go(page, 6, '[data-path="skills.hosted_image"]')
        text = page.locator("#page").inner_text()
        assert "原生工具 · 按用量计费 · 本群今日请求 0 / 1 次" in text
        assert "synthetic-browser-test-key" not in page.content()
        assert not page.locator('[data-path="skills.hosted_image"]').is_checked()
