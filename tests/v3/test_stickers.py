from io import BytesIO

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.workspace.assets import load_image

from .support import ALICE, ROOM, ask, deliver, enable_tools
from .test_media import OTHER, offer, picture, put
from .test_media import photos as photos  # noqa: PLC0414 - shared pytest fixture


def save(rig, label="开心", **kw):
    rig.app.save_sticker(ROOM, label, "sensitive-event-key-61", **kw)


def test_explicit_source_role_and_room_only_no_paths_or_guessed_files(photos):
    rig = photos
    red = offer(rig, "sensitive-event-key-61")
    with pytest.raises(Rejected):
        save(rig)
    put(rig, red, picture(size=(960, 640)))
    put(rig, offer(rig, "later"), picture("blue"))
    save(rig)
    assert rig.app.stickers(ROOM) == ["开心"] and rig.app.stickers(OTHER) == []
    ask(rig, "a", "你有哪些表情", {"action": "stickers"})
    assert "开心" in deliver(rig).text and "sensitive-event-key-61" not in str(rig.model.calls)
    assert not rig.model.calls
    from .native_support import tools

    enable_tools(rig)
    rig.model.replies = [tools(("approved", "sticker", {"label": "开心"})), "好"]
    run = rig.app.receive(ROOM, Message("b", ALICE, "发个开心表情就好", rig.now[0], True))
    assert rig.app.work_one() == run
    assert "sensitive-event-key" not in str(rig.model.calls) and str(rig.app.store.root) not in str(
        rig.model.calls
    )
    rig.app.native_read = None
    image = deliver(rig)
    assert image.kind == "image"
    from PIL import Image
    with Image.open(BytesIO(load_image(rig.app.store.root, image.asset))) as png:
        assert max(png.size) <= 512 and png.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
    rig.app.set_persona(ROOM, name="新角色", style="简明")
    assert not rig.app.stickers(ROOM)
    ask(rig, "c", "给个开心", {"action": "sticker", "label": "开心"})
    assert deliver(rig).kind == "text"
    rig.app.set_persona(ROOM, name="助手", style="直接")
    assert rig.app.stickers(ROOM) == ["开心"]


@pytest.mark.parametrize("label", ["", "long"*12, "../图", "other\\\\picture", "http://example.test/", "@其他人"])
def test_only_safe_labels_from_approved_source(photos, label):
    rig = photos
    put(rig, offer(rig, "sensitive-event-key-61"), picture())
    with pytest.raises(Rejected):
        save(rig, label)
    with pytest.raises(Rejected):
        rig.app.save_sticker(OTHER, "标签", "sensitive-event-key-61")
    assert not rig.app.stickers(ROOM)


def test_delete_or_exclude_cancels_queued_image_before_submit(photos):
    rig = photos
    put(rig, offer(rig, "sensitive-event-key-61"), picture())
    save(rig)
    send = {"action": "sticker", "label": "开心"}
    ask(rig, "a", "给个表情", send)
    packet = rig.app.delivery.claim(ROOM, "desk")
    assert rig.app.remove_sticker(ROOM, "开心")
    assert not rig.app.delivery.begin(ROOM, "desk", packet.attempt)
    save(rig)
    ask(rig, "b", "发表情", send)
    rig.app.exclude(ROOM, "sensitive-event-key-61")
    assert not rig.app.delivery.claim(ROOM, "desk") and not rig.app.stickers(ROOM)


def test_invalid_user_selected_paths_never_open_any_file(photos):
    rig = photos
    put(rig, offer(rig, "sensitive-event-key-61"), picture())
    save(rig)
    ask(rig, "ask", "发表情", {"action": "sticker", "label": "开心", "path": "input.png"})
    assert deliver(rig).kind == "text"


def test_sticker_is_selected_by_meaning_from_the_active_persona_only(photos):
    from .native_support import names, tools

    r = photos
    put(r, offer(r, "sensitive-event-key-61"), picture())
    save(r, "鼓掌")
    enable_tools(r)
    r.model.replies = [tools(("cheer", "sticker", {"label": "鼓掌"})), "好"]
    rid = r.app.receive(ROOM, Message("congrats", ALICE, "项目过审啦！来个表情", r.now[0], True))
    assert r.app.work_one() == rid
    spec = next(t["function"] for t in r.model.calls[0]["tools"] if t["function"]["name"] == "sticker")
    assert spec["parameters"]["properties"]["label"]["enum"] == ["鼓掌"]
    assert deliver(r).kind == "image" and not r.app.delivery.claim(ROOM, "desk")
    r.app.set_persona(ROOM, name="另一角色", style="简明")
    r.model.replies = ["恭喜你！"]
    rid = r.app.receive(ROOM, Message("again", ALICE, "再来个表情", r.now[0], True))
    assert r.app.work_one() == rid and "sticker" not in names(r.model.calls[-1])
    assert "当前人设无可用表情素材" in r.model.calls[-1]["instructions"]
    assert "无可用表情" not in r.model.calls[0]["instructions"]
    assert deliver(r).text == "恭喜你！"
    r.app.set_skill(ROOM, "stickers", enabled=False)
    r.model.replies = ["好。"]
    rid = r.app.receive(ROOM, Message("plain", ALICE, "你好", r.now[0], True))
    assert r.app.work_one() == rid and "sticker" not in names(r.model.calls[-1])
    assert "无可用表情" not in r.model.calls[-1]["instructions"]
