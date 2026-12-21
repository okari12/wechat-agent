"""C07/C08. Every addition uses the exact source selected for the active persona."""
from base64 import b64decode

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.media import library as media

from .support import ALICE, ROOM
from .test_media import first_pixel, offer, picture, put
from .test_operator_commands import OTHER
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture
from .test_operator_records import scoped

PATH = "/v3/stickers/" + ROOM.key


def source(r):
    r.app.set_media(ROOM, enabled=True)
    put(r, offer(r, "source-key"), picture(size=(1024, 720)))
    item, = r.mac.request("POST", "/v3/history/"+ROOM.key, {"request_id":"h"})["data"]["items"]
    assert item["images"] == [1] and "source-key" not in str(item)
    return {"seq": item["cursor"], "ordinal": 1}


def test_selected_media_and_role_stay_fixed_even_after_a_new_message(panel):
    r = panel
    chosen = source(r)
    thumb = r.mac.request("POST", PATH+"/thumbnail", dict(request_id="t", **chosen))
    assert first_pixel(b64decode(thumb["data"]["image"])) == (255,0,0)
    put(r, offer(r, "later"), picture("blue"))
    request = dict(request_id="add", revision=thumb["revision"], action="save", label="开心",
                   proof=thumb["data"]["proof"], **chosen)
    with pytest.raises(Rejected):
        r.phone.request("POST", PATH+"/changes", request)
    saved = r.mac.request("POST", PATH+"/changes", request)
    assert saved == r.mac.request("POST", PATH+"/changes", request)
    assert r.app.stickers(ROOM) == ["开心"] and r.phone.show()["data"]["stickers"]["labels"] == ["开心"]
    r.app.set_persona(ROOM, name="新角色", style="简明")
    r.app.save_sticker(ROOM, "开心", "later")
    delete = {"request_id": "del", "action": "remove", "revision": saved["revision"], "label": "开心"}
    with pytest.raises(Rejected, match="stale_revision"):
        r.mac.request("POST", PATH+"/changes", delete)
    r.phone.request("POST", PATH+"/changes", dict(delete, revision=r.phone.show()["revision"]))
    assert not r.app.stickers(ROOM)
    r.app.set_persona(ROOM, name="助手", style="简明")
    assert r.app.stickers(ROOM) == ["开心"]
    with r.app.store.read() as db:
        assert db.execute("SELECT event FROM stickers").fetchone()[0] == "source-key"
        audit = str([tuple(x) for x in db.execute("SELECT * FROM console_operations")])
        assert "source-key" not in audit and "开心" not in audit and thumb["data"]["image"] not in audit


def test_media_and_history_authorization_rechecked_after_thumbnail_generation(panel, monkeypatch):
    r = panel
    args = dict(request_id="t", **source(r))
    r.app.grant(ROOM, ALICE, {"history.read"}, denied={"media.read"})
    for user in (scoped(r, "history"), scoped(r, "stickers"), scoped(r, "stickers", "history")):
        with pytest.raises(Rejected, match="unavailable"):
            user.request("POST", PATH+"/thumbnail", args)
    r.app.grant(ROOM, ALICE, set(), denied=set())
    manager = scoped(r, "stickers", "history")
    with pytest.raises(Rejected):
        manager.request("POST", PATH+"/thumbnail", dict(args,path="user.png"))
    with pytest.raises(Rejected, match="unavailable"):
        manager.request("POST", "/v3/stickers/"+OTHER.key+"/thumbnail", args)
    load = media.load

    def exclude(*a):
        r.app.exclude(ROOM, "source-key")
        return load(*a)

    monkeypatch.setattr(media, "load", exclude)
    with pytest.raises(Rejected):
        manager.request("POST", PATH+"/thumbnail", args)
    assert not r.app.stickers(ROOM)
