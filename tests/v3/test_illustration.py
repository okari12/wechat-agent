"""Local, procedural images must have both an authorized brief and a visible preview."""

from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.illustration.render import Illustrator
from wechat_agent.v3.illustration.scene import Brief, Scene, eligible
from wechat_agent.v3.reporting import render

from .native_support import (
    attachment_choices,
    attachment_limit,
    names,
    result,
    run,
    tools,
)
from .support import ALICE, ROOM, deliver

BODY = "请画一张兔子捧咖啡流眼泪的卡通贴纸，上面写“程序是好的”，下面写“我不太好”。"
ARGS = {
    "animal": "rabbit",
    "scene": "coffee",
    "pose": "teary",
    "palette": "mint",
    "motif": "rain",
    "top": "程序是好的",
    "bottom": "我不太好",
}


@pytest.fixture
def prepared(trial):
    r = trial
    r.app.native_read = replace(r.app.native_read, actions=True)
    r.app.illustrator = Illustrator()
    r.app.set_skill(ROOM, "illustrations", enabled=True)
    r.app.grant(ROOM, ALICE, {"images.create"})
    return r


@pytest.fixture
def art(prepared):
    pytest.importorskip("PIL")
    if not any(Path(p).is_file() for p in render.FONTS):
        pytest.skip("CJK font unavailable")
    return prepared


def draw(key="a", **overrides):
    return tools((key, "create_image", dict(ARGS, **overrides)))


def preview(r, key="a"):
    def invoke():
        call = r.model.calls[-1]
        assert not attachment_choices(call)
        handle = result(call, key)["asset_ids"][0]
        return tools(("preview" + key, "web_fetch", {"target": handle, "cursor": "", "range": [], "focus": "", "include_media": False}))

    return invoke


def pick(r, key="a"):
    def invoke():
        call = r.model.calls[-1]
        assert call["messages"][-1]["content"][-1]["type"] == "image_url"
        handle = result(call, key)["asset_ids"][0]
        return tools(("select" + key, "attach", {"asset_ids": [handle]}))

    return invoke


@pytest.mark.parametrize(
    "msg",
    [
        "下午在工作吗",
        "别做梗图，先聊聊这只猫",
        "讲讲怎么画小狗",
        "画张兔子表情包先不要发",
        "帮我翻译“画小猫”",
        "他说要做一张熊猫表情包",
        "刚才那张画有猫吗？",
        "画猫和狗数量的柱状图",
        "做一张日报长图",
        "把 https://example.org 中的猫画成卡通",
        "去搜索小狗图片",
        "请画只小狗，先别发图",
        "我买了一幅画，猫在睡觉",
        "画一幅小动物贴纸，只要文字描述",
        "画一只小兔，暂时不用发",
    ],
)
def test_mention_quotes_read_requests_and_holds_are_not_drawing_authority(prepared, msg):
    r = prepared
    r.model.replies = ["只讨论，不发送。"] * 2
    run(r, msg)
    assert not r.web.calls and not list(r.app.store.root.glob("*.png"))
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "extra", [{"record": True}, {"parts": [{}]}, {"binding": "reference"}, {"reply_to": "quoted"}]
)
def test_a_bound_request_cannot_launder_chat_content(extra):
    assert not eligible(dict(body=BODY, **extra))


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("off", "feature_disabled"),
        ("permission", "permission_denied"),
        ("engine", "service_unavailable"),
        ("vision", "service_unavailable"),
        ("actions", "service_unavailable"),
    ],
)
def test_renderer_needs_configuration_group_grant_actions_and_preview(prepared, mode, reason):
    r = prepared
    if mode == "off":
        r.app.set_skill(ROOM, "illustrations", enabled=False)
    if mode == "permission":
        r.app.grant(ROOM, ALICE, set())
    if mode == "engine":
        r.app.illustrator = None
    if mode == "vision":
        r.app.native_read = replace(r.app.native_read, image_in=False)
    if mode == "actions":
        r.app.native_read = replace(r.app.native_read, actions=False)
    r.model.replies = [draw(), "本地插画现在用不了。"]
    rid = run(r, BODY)
    assert r.app.status(ROOM, ALICE, rid)["reason"] == reason
    assert "create_image" not in names(r.model.calls[0]) and not r.web.calls
    assert "本地插画" in deliver(r).text
    r.model.replies = ["好呀"]
    run(r, "你好", key="chat")
    assert "create_image" not in names(r.model.calls[-1])


@pytest.mark.parametrize(
    "body,reason",
    [
        ("请画一幅蓝鲸卡通插画", "illustration_subject"),
        ("做一张猫狗的表情包", "illustration_subject"),
        ("生成一张立体写实的猫照片", "illustration_subject"),
        ("画只狗，写“甲”“乙”“丙”", "illustration_text"),
        ("画只小狗，写“" + "长" * 23 + "”", "illustration_text"),
        ("画只小狗，写“断开的文字", "illustration_text"),
    ],
)
def test_unsupported_brief_is_explained_without_artifacts(prepared, body, reason):
    r = prepared
    invalid = {"animal": "whale"} if reason == "illustration_subject" else {"bottom": "新增文案"}
    r.model.replies = [draw(**invalid), "请核实。", "没有绘制。"]
    run(r, body)
    assert result(r.model.calls[1], "a")["safe_code"] == "invalid_arguments"
    assert deliver(r).text == "没有绘制。" and not list(r.app.store.root.glob("*.png"))


def test_brief_panda_identity_and_copy_are_bound_to_literal_request():
    b = Brief("画一张熊猫，标题“学猫叫”")
    assert "panda" in b.spec()["animal"]["enum"]
    assert b.validate(dict(ARGS, animal="panda", top="学猫叫", bottom="")).animal == "panda"
    for override in (
        {"animal": "whale"},
        {"top": "夹带他人昵称"},
        {"top": "学猫叫", "bottom": "学猫叫"},
        {"palette": "blue"},
        {"pose": []},
        {"private": "hello"},
    ):
        args = dict(ARGS, animal="panda", top="学猫叫", bottom="")
        with pytest.raises(Rejected):
            b.validate(dict(args, **override))


@pytest.mark.parametrize("only", [False, True])
def test_checked_image_in_outbox_matches_brief_without_any_public_tool(art, only):
    from PIL import Image

    r = art
    r.model.replies = [draw(), preview(r), pick(r), "小兔拿到了咖啡。"]
    rid = run(r, ("只发图，" if only else "") + BODY)
    assert attachment_limit(r.model.calls[0]) > 0 and not attachment_choices(r.model.calls[0])
    assert {"create_image", "attach"} <= names(r.model.calls[0]) and not r.web.calls
    assert not attachment_choices(r.model.calls[1])
    assert {"create_image", "web_fetch", "attach"} <= names(r.model.calls[1])
    with r.app.store.read() as db:
        proof = db.execute("SELECT kind,previewed,submitted FROM rendered_assets").fetchone()
        assert tuple(proof) == ("illustration", 1, 1)
    if not only:
        assert deliver(r).text == "小兔拿到了咖啡。"
    packet = deliver(r)
    raw = (r.app.store.root / packet.asset).read_bytes()
    assert packet.kind == "image" and raw == Illustrator().draw(Scene(**ARGS))
    with Image.open(BytesIO(raw)) as im:
        assert im.size == (1080, 1080) and im.format == "PNG"
        im.verify()
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed"] * (1 if only else 2)
    assert not r.app.delivery.claim(ROOM, "desk")


def test_second_draft_invalidates_selection_and_requires_a_fresh_preview(art):
    r = art
    r.model.replies = [
        draw(),
        preview(r),
        pick(r),
        draw("b", palette="peach"),
        preview(r, "b"),
        pick(r, "b"),
        "换了配色。",
    ]
    run(r, BODY)
    assert deliver(r).kind == "text"
    second = deliver(r)
    with r.app.store.read() as db:
        proof = db.execute(
            "SELECT original,previewed,submitted FROM artifacts a JOIN rendered_assets d ON a.s=d.s AND a.id=d.asset ORDER BY ordinal"
        ).fetchall()
    assert [tuple(p)[1:] for p in proof] == [(1, 0), (1, 1)] and proof[1][0] == second.asset


def test_invalid_redraw_cannot_deliver_previous_selection(art):
    r = art
    r.model.replies = [
        draw(),
        preview(r),
        pick(r),
        draw("b", bottom="改写文案"),
        "新图还没画好，上一版先不发。",
        "新图还没画好，上一版先不发。",
    ]
    run(r, BODY)
    assert "invalid_arguments" == result(r.model.calls[4], "b")["safe_code"]
    assert deliver(r).text == "新图还没画好，上一版先不发。"
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM rendered_assets WHERE submitted=1").fetchone()
    assert not r.app.delivery.claim(ROOM, "desk")


def test_preview_is_bound_to_original_png(art):
    r = art

    def swap():
        with r.app.store.read() as db:
            path = r.app.store.root / db.execute("SELECT preview FROM artifacts").fetchone()[0]
        path.write_bytes(Illustrator().draw(Scene(**dict(ARGS, animal="dog"))))
        return preview(r)()

    r.model.replies = [draw(), swap, pick(r), "继续发送"]
    rid = run(r, BODY)
    assert r.app.status(ROOM, ALICE, rid)["reason"] in {"invalid_asset", "media_unavailable"}
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert db.execute("SELECT previewed+submitted FROM rendered_assets").fetchone()[0] == 0


def test_withdrawal_after_selection_prevents_commit(art):
    r = art

    def revoke():
        r.app.grant(ROOM, ALICE, set())
        return "已完成"

    r.model.replies = [draw(), preview(r), pick(r), revoke]
    rid = run(r, BODY)
    assert r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert not r.app.delivery.claim(ROOM, "desk")
    with r.app.store.read() as db:
        assert db.execute("SELECT submitted FROM rendered_assets").fetchone()[0] == 0


def test_invalid_subject_can_be_repaired_once(art):
    r = art
    r.model.replies = [draw(animal="whale"), draw("b"), preview(r, "b"), pick(r, "b"), "小兔来了"]
    run(r, BODY)
    assert result(r.model.calls[1], "a")["safe_code"] == "invalid_arguments"
    assert "create_image" not in names(r.model.calls[2])
    assert deliver(r).kind == "text" and deliver(r).kind == "image"


@pytest.mark.parametrize(
    "text",
    [
        "做一个猫窝要多少钱？",
        "来一只小兔需要准备什么？",
        "来个狗狗的名字。",
        "画只猫，只能私聊发给我，等我确认再发。",
        "画一张小兔的贴纸，我点头以后再发",
        "画个猫的草稿，下次发",
        "画一只猫，晚点发给我",
        "画张狗的表情包，等我确认再发",
        "画只兔子，发给小王",
        "帮我画一只猫，先给我过目",
    ],
)
@pytest.mark.parametrize("enabled", [True, False])
def test_drawing_must_not_hijack_chat_or_send_to_a_different_audience(prepared, enabled, text):
    r = prepared
    if not enabled:
        r.app.set_skill(ROOM, "illustrations", enabled=False)
    r.model.replies = ["普通聊天。"]
    run(r, text)
    if not enabled or not eligible({"body": text}):
        assert "create_image" not in names(r.model.calls[0])
    assert not r.web.calls
    assert not attachment_choices(r.model.calls[0])
    assert deliver(r).kind == "text" and not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize(
    "request_text,top,bottom",
    [
        ("画只猫，写‘下班’，别写‘加班’", "下班", ""),
        ("画只猫，别写‘加班’，下方写‘下班’", "", "下班"),
        ("画只猫，下面写“放假”，上方写“明天”", "明天", "放假"),
        ("画只猫，去掉‘加班’", "", ""),
        ("画只猫，纯画面，原来写的‘上班’去掉", "", ""),
    ],
)
def test_explicit_copy_positions_and_exclusions(request_text, top, bottom):
    brief = Brief(request_text)
    args = dict(ARGS, animal="cat", top=top, bottom=bottom)
    assert brief.validate(args) == Scene(**args)
    with pytest.raises(Rejected):
        brief.validate(dict(args, bottom="加班"))


@pytest.mark.parametrize("mode", ["image", "text", "truncated", "interrupted"])
def test_verified_stop_allows_blank_caption_without_attachment_only_keywords(art, mode):
    from wechat_agent.types import LLMResponse

    r = art
    done = LLMResponse(
        "", finish_reason={"truncated": "length", "interrupted": "cancelled"}.get(mode, "stop")
    )
    r.model.replies = [draw(), preview(r), pick(r), done]
    rid = run(r, ("" if mode == "text" else "只发图，") + BODY)
    completed = mode in ("image", "text")
    assert deliver(r).kind == ("image" if completed else "text")
    assert not r.app.delivery.claim(ROOM, "desk")
    assert (r.app.status(ROOM, ALICE, rid)["reason"] == "answer") == completed


def test_illustration_bootstrap_does_not_enable_reading_other_messages_images(tmp_path, monkeypatch):
    import sqlite3

    from . import test_cli

    pytest.importorskip("PIL")
    if not any(Path(p).is_file() for p in render.FONTS):
        pytest.skip("CJK font unavailable")
    command = test_cli.command
    monkeypatch.setattr(
        test_cli, "command", lambda *a: command(*a) + ["--native-read", "--native-actions", "--illustrations"]
    )
    with test_cli.service(tmp_path, "http://127.0.0.1:1"), sqlite3.connect(tmp_path / "v3.sqlite3") as db:
        grants = {c[0] for c in db.execute("SELECT capability FROM grants")}
        assert "images.create" in grants
        assert "media.read" not in grants
        assert not list(db.execute("SELECT * FROM media_policy"))
