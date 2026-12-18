"""Only local, same-account and same-room merged-forward images may be quoted."""
import base64
import json
from dataclasses import replace
from pathlib import Path

import pytest

from test_raw_silver_and_skills import _make_rt
from wechat_agent.types import InboundEvent, LLMResponse, MediaAttachment, OutboundItem

ROOM = "photos@chatroom"
OTHER = "other@chatroom"
ACCOUNT = "demo-account"


@pytest.fixture
def runtime(tmp_path):
    rt, provider = _make_rt(tmp_path)
    rt.config = replace(rt.config, link_merge_forward=True)
    rt.set_group_enabled(ROOM, True)
    rt.set_group_enabled(OTHER, True)
    yield rt, provider
    rt.drain(3)
    rt.db.close()


def photo(rt, i):
    p = rt.config.media_dir / f"demo_{i}.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0demo-" + str(i).encode())
    return MediaAttachment(kind="image", local_path=str(p), media_id="img_" + str(i))


def quote(rt, *, account=ACCOUNT, room=ROOM, sid="9876", event_id="q", fallback=""):
    xml = ("<msg><appmsg><type>57</type><title>总结图片</title>"
           f"<refermsg><type>49</type><svrid>{sid}</svrid><displayname>Demo</displayname>"
           f"<content><![CDATA[{fallback}]]></content></refermsg></appmsg></msg>")
    return rt.handle_event(InboundEvent(event_id, room, True, "bob", "Bob", "", mentioned=True,
                                        account_id=account, raw_msg_type="card", raw_payload=xml))


def attachments(provider):
    if not provider.calls:
        return []
    parts = provider.calls[-1]["messages"][-1]["content"]
    return [base64.b64decode(p["image_url"]["url"].split(",")[1]) for p in parts
            if isinstance(p, dict) and p.get("type") == "image_url"]


def forward(rt, *, count=3, missing=0, sid="9876", xml_path=""):
    items = (f'<dataitem datatype="2"><path>{xml_path}</path></dataitem>' * count)
    xml = ("<msg><appmsg><type>19</type><title>合并转发</title><recorditem><![CDATA["
           f"<recordinfo><datalist>{items}</datalist></recordinfo>]]></recorditem></appmsg></msg>")
    media = tuple(photo(rt, i) for i in range(count - missing))
    rt.handle_event(InboundEvent("f", ROOM, True, "alice", "Alice", "", account_id=ACCOUNT,
                                 server_msg_id=sid, raw_msg_type="card", raw_payload=xml,
                                 ingest_mode="backfill", media=media))
    return media


def sent(rt, media, *, already_bundled=False):
    items = [dict(kind="image", mediaFile=Path(m.local_path).name,
                  mediaUrl="/wechat/agent/media/" + Path(m.local_path).name) for m in media]
    if already_bundled:
        out = (OutboundItem(kind="forward_bundle", text=json.dumps({"text": "Demo", "items": items})),)
    else:
        out = tuple(OutboundItem(kind="image", media_url=o["mediaUrl"], media_file=o["mediaFile"]) for o in items)
    scope, persona, _ = rt.get_or_create_scope(conversation_id=ROOM, is_group=True)
    with rt.db.transaction() as conn:
        ids = rt._enqueue_outbound_in_tx(conn, conversation_id=ROOM, items=out)
        rt._record_bot_silver_in_tx(conn, scope=scope, event_id="cmd", persona=persona,
                                    text="" if not already_bundled else "Demo", outbound_ids=ids,
                                    outbound_items=out, account_id=ACCOUNT)
    command = rt.poll_next_outbound(0, instance_id="test")
    assert command["kind"] == "forward_bundle"
    assert rt.begin_outbound(command["id"], command["attemptId"], "test")
    return command


@pytest.mark.parametrize("source", ["auto", "model", "inbound"])
def test_forward_binds_all_images_and_omits_binary_from_history(runtime, source):
    rt, provider = runtime
    if source == "inbound":
        media = forward(rt)
    else:
        media = tuple(photo(rt, i) for i in range(3))
        cmd = sent(rt, media, already_bundled=source == "auto")
        assert rt.ack_outbound(cmd["id"], ok=True, attempt_id=cmd["attemptId"], instance_id="test",
                               server_msg_id="9876")
    assert quote(rt).reason == "agent_replied"
    assert attachments(provider) == [Path(m.local_path).read_bytes() for m in media]
    with rt.db.read() as c:
        row = c.execute("SELECT * FROM normalized_messages WHERE event_id='q'").fetchone()
        assert row["refer_event_id"] == ("f" if source == "inbound" else "bot:cmd")
        assert "base64" not in row["refer_summary"] and str(rt.config.media_dir) not in row["refer_summary"]


@pytest.mark.parametrize("room, account, sid", [(OTHER, ACCOUNT, "9876"), (ROOM, "other", "9876"),
                                               (ROOM, ACCOUNT, "999"), (ROOM, "", "9876")])
def test_missing_and_cross_scope_references_do_not_pick_unrelated_recent_images(runtime, room, account, sid):
    rt, provider = runtime
    forward(rt)
    rt.handle_event(InboundEvent("stray", room, True, "bob", "Bob", "[图片]",
                                 media=(photo(rt, 90),), account_id=account, raw_msg_type="image"))
    quote(rt, room=room, account=account, sid=sid)
    assert not attachments(provider)


@pytest.mark.parametrize("missing", [0, 1, 3])
def test_untrusted_xml_never_selects_a_local_file_and_missing_image_is_disclosed(runtime, missing):
    rt, provider = runtime
    secret = photo(rt, 88)
    media = forward(rt, missing=missing, xml_path=secret.local_path)
    if missing == 0:
        Path(media[-1].local_path).unlink()
    provider._responses.append(LLMResponse(content="这本来就是纯图片，文字都在图里。"))
    result = quote(rt)
    assert "引用记录中的图片无法读取" in result.reply_text and "纯图片" not in result.reply_text
    assert len(attachments(provider)) == min(2, 3 - missing)
    assert Path(secret.local_path).read_bytes() not in attachments(provider)


def test_reference_image_bandwidth_caps_and_paths(runtime, tmp_path):
    rt, provider = runtime
    media = forward(rt, count=14)
    path = Path(media[0].local_path)
    path.unlink()
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"secret")
    path.symlink_to(outside)
    with Path(media[1].local_path).open("ab") as stream:
        stream.truncate(9 * 1024 * 1024)
    res = quote(rt)
    images = attachments(provider)
    assert 1 <= len(images) <= 9 and max(map(len, images)) < 8 * 1024 * 1024
    assert b"secret" not in images
    assert "引用记录中的图片无法读取" in res.reply_text


@pytest.mark.parametrize("case", ["malformed", "failure", "foreign", "other-attempt", "conflict"])
def test_bad_or_colliding_receipt_cannot_attach_to_another_message(runtime, case):
    rt, provider = runtime
    if case == "conflict":
        rt.handle_event(InboundEvent("plain", ROOM, True, "bob", "Bob", "txt", account_id=ACCOUNT,
                                     server_msg_id="9876", ingest_mode="backfill"))
    cmd = sent(rt, [photo(rt, 1), photo(rt, 2)])
    rt.ack_outbound(cmd["id"], ok=case != "failure", attempt_id="stale" if case == "other-attempt" else cmd["attemptId"],
                    instance_id="another" if case == "foreign" else "test",
                    server_msg_id="x!" if case == "malformed" else "9876")
    quote(rt)
    assert not attachments(provider)


def test_xml_text_that_mentions_picture_is_not_a_picture():
    from wechat_agent.core.preprocess import parse_wechat_appmsg_xml
    card = '<dataitem datatype="1"><datadesc>文本 [图片]</datadesc></dataitem>'
    record = '<recordinfo><datalist>' + card + '</datalist></recordinfo>'
    result = parse_wechat_appmsg_xml("<msg><appmsg><type>19</type><recorditem><![CDATA[" +
                                     record + "]]></recorditem></appmsg></msg>")
    assert result.forward_images == 0


def test_restarted_adapter_retains_verified_forward_id_only(tmp_path):
    from adapters.windows_wechat.delivery import DeliveryJournal, verified_forward_id
    from unittest.mock import Mock

    msg = dict(sort_seq=8, local_id=1, type="文件/链接/卡片", sender_id=2)
    db = Mock()
    db.get_messages.return_value = [msg, dict(msg, sender_id=3), dict(msg, sort_seq=3)]
    db.get_message_row.return_value = {"server_id": 9876, "content": "<msg><appmsg><type>19</type></appmsg></msg>"}
    def check():
        return verified_forward_id(db, ROOM, 5, lambda r: r["sender_id"] == 2, str, wait_s=0)

    assert check() == "9876"
    path = tmp_path / "receipts.json"
    DeliveryJournal(path).remember("a", {"serverMsgId": check(), "attemptId": "1", "instanceId": "test",
                                        "rawPayload": "never copy into receipts"})
    assert DeliveryJournal(path).receipt("a") == {"commandId": "a", "ok": True, "serverMsgId": "9876",
                                                  "attemptId": "1", "instanceId": "test"}
    db.get_message_row.return_value = {"server_id": 1234, "content": "<msg><appmsg><type>5</type></appmsg></msg>"}
    assert not check()
    db.get_message_row.return_value = {"server_id": 9876, "content": "<msg><appmsg><type>19</type></appmsg></msg>"}
    db.get_messages.return_value = [msg, dict(msg, local_id=2, sort_seq=12)]
    assert not check()
    db.get_messages.side_effect = ValueError("db not ready")
    assert not check()


def test_gateway_preserves_verified_id_and_verified_local_uploads(runtime):
    import threading
    import time
    import httpx
    from wechat_agent.gateway.http_server import make_http_server

    rt, provider = runtime
    rt.config = replace(rt.config, agent_token="demo-token")
    server = make_http_server(rt, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    cmd = sent(rt, [photo(rt, 4), photo(rt, 5)])
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}/wechat/agent/", trust_env=False,
                          headers={"Authorization": "Bearer demo-token"}) as client:
            payload = {"commandId": cmd["id"], "ok": True, "attemptId": cmd["attemptId"], "instanceId": "test"}
            assert client.post("result", json={**payload, "serverMsgId": "9876"}).json()["ok"]
            assert client.post("result", json={**payload, "serverMsgId": "8999"}).json()["ok"]
            quote(rt)
            assert len(attachments(provider)) == 2
            images = [b"\xff\xd8\xff\xe0sample1", b"\xff\xd8\xff\xe0sample2"]
            items = '<dataitem datatype="2"/>' * 2
            record = ("<msg><appmsg><type>19</type><recorditem><![CDATA[<recordinfo><datalist>" +
                      items + "</datalist></recordinfo>]]></recorditem></appmsg></msg>")
            event = {"eventId": "upload", "serverMsgId": "6543", "accountId": ACCOUNT,
                     "senderId": "bob", "conversationId": ROOM, "isGroup": True,
                     "ingestMode": "backfill", "rawMsgType": "card", "rawPayload": record,
                     "forwardImages": [{"imageBase64": base64.b64encode(raw).decode()} for raw in images]}
            assert client.post("events", json=event).json()["ok"]
            end = time.monotonic() + 1
            while time.monotonic() < end:
                with rt.db.read() as c:
                    if c.execute("SELECT 1 FROM normalized_messages WHERE event_id='upload'").fetchone():
                        break
                time.sleep(0.01)
            quote(rt, sid="6543", event_id="q2")
            assert attachments(provider) == images
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_unresolved_quote_retains_adapter_expansion_without_path_lookup(runtime):
    rt, provider = runtime
    xml = ("<msg><appmsg><type>57</type><title>解释图</title>"
           "<refermsg><type>49</type><svrid>4567</svrid><content>转发</content></refermsg></appmsg></msg>")
    res = rt.handle_event(InboundEvent("expanded", ROOM, True, "alice", "Alice",
                          "解释图\n[引用 甲：[转发聊天记录] 之前的文字 [图片]]", mentioned=True,
                          raw_payload=xml, raw_msg_type="card", account_id=ACCOUNT))
    assert "引用记录中的图片无法读取" in res.reply_text
    assert not attachments(provider)
    with rt.db.read() as c:
        row = c.execute("SELECT refer_summary,refer_svrid FROM normalized_messages WHERE event_id='expanded'").fetchone()
        assert "之前的文字" in row["refer_summary"] and row["refer_svrid"] == "4567"
