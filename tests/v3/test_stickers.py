from io import BytesIO

import pytest

from wechat_agent.v3.assets import load_image
from wechat_agent.v3.contracts import Rejected

from .support import ALICE, ROOM, ask, deliver
from .test_media import OTHER, offer, photos, picture, put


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
    ask(rig, "b", "发表情就好", {"action": "sticker", "label": "开心"})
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
