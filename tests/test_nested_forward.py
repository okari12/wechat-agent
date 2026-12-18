"""Synthetic WeChat record wrappers. No chat data or device paths in fixtures."""
import base64
import html
import json
from pathlib import Path

import pytest

from test_forward_media import ACCOUNT, ROOM, OTHER, attachments, quote, runtime
from wechat_agent.core.preprocess import parse_wechat_appmsg_xml
from wechat_agent.gateway.attachments import receive_images, receive_quoted_images
from wechat_agent.types import InboundEvent, LLMResponse


def record(*items):
    return f'<recordinfo><datalist count="{len(items)}">{"".join(items)}</datalist></recordinfo>'


def item(kind, body=""):
    return f'<dataitem datatype="{kind}"><sourcename>Alice</sourcename>{body}</dataitem>'


def say(text):
    return item(1, "<datadesc>" + html.escape(text) + "</datadesc>")


def nest(xml):
    return item(17, "<recordxml>" + xml + "</recordxml>")


def card(xml, *, cdata=True):
    payload = f"<![CDATA[{xml}]]>" if cdata else xml
    return ('<msg><?xml version="1.0"?><appmsg><type>19</type><title>聊天记录</title>'
            f'<recorditem>{payload}</recorditem></appmsg></msg>')


def long_card(text="ok"):
    inside = record(*[say(text)] * 37, item(2), *[say(text)] * 35)
    middle = record(nest(inside), *[say(text)] * 7)
    return card(record(nest(middle), item(2), *[say(text)] * 16, say("外层结论")))


def upload(path, value=b"image"):
    return {"recordPath": path, "imageBase64": base64.b64encode(b"\xff\xd8\xff" + value).decode()}


def test_count_and_label_nested_images_even_after_text_budget_is_exhausted():
    parsed = parse_wechat_appmsg_xml(long_card())
    assert parsed.forward_images == 2
    assert parsed.forward_paths == ("1.1.38", "2")
    assert "外层结论" in parsed.content
    assert "图1" in parsed.content and "图2" in parsed.content
    full = parse_wechat_appmsg_xml(long_card("长句" * 90))
    assert full.forward_paths == parsed.forward_paths
    assert "已截断" in full.content and len(full.content) < 6400


@pytest.mark.parametrize("mode", ["direct", "escaped", "double", "inner-cdata"])
def test_wrappers_preserve_literal_ampersands_and_distinguish_text_from_images(mode):
    sub = record(say("A & B < C [图片]"), item(2))
    sub = {"direct": sub, "escaped": html.escape(sub), "double": html.escape(html.escape(sub)),
           "inner-cdata": "<![CDATA[" + sub + "]]>"}[mode]
    parsed = parse_wechat_appmsg_xml(card(record(nest(sub), say("尾部")), cdata=False))
    assert parsed.forward_images == 1 and "A & B < C [图片]" in parsed.content
    assert "尾部" in parsed.content


def test_sparse_upload_keeps_true_position_on_quote(runtime):
    rt, provider = runtime
    raw = long_card()
    media = receive_images({"rawPayload": raw, "forwardImages": [
        upload("2", b"outer"), upload("1.1.38", b"inner")]}, rt.config.media_dir)
    rt.handle_event(InboundEvent("root", ROOM, True, "alice", "Alice", "", account_id=ACCOUNT,
                                 server_msg_id="9876", raw_msg_type="card", raw_payload=raw,
                                 ingest_mode="backfill", media=media))
    quote(rt)
    assert attachments(provider) == [b"\xff\xd8\xffinner", b"\xff\xd8\xffouter"]
    assert "外层结论" in provider.calls[-1]["messages"][-1]["content"][0]["text"]
    Path(media[0].local_path).unlink()
    result = quote(rt, event_id="again")
    assert "1/2" in result.reply_text and len(attachments(provider)) == 1
    assert "第 2 张" in provider.calls[-1]["messages"][-1]["content"][0]["text"]
    quote(rt, event_id="elsewhere", room=OTHER)
    assert not attachments(provider)


def test_reject_misbound_uploads_and_preserve_body_without_pixels(runtime):
    rt, provider = runtime
    raw = card(record(say("集合时间是周五"), item(2)))
    rejected = receive_images({"rawPayload": raw, "forwardImages": [upload("1")]}, rt.config.media_dir)
    assert not rejected
    rt.handle_event(InboundEvent("root", ROOM, True, "alice", "Alice", "", account_id=ACCOUNT,
                                 server_msg_id="9876", raw_msg_type="card", raw_payload=raw,
                                 ingest_mode="backfill"))
    provider._responses.append(LLMResponse(content="记录里说周五集合。"))
    result = quote(rt)
    assert "周五" in result.reply_text and "图片无法读取" in result.reply_text
    assert not attachments(provider)

def test_upgrade_old_forward_on_exact_quote_and_reuse_partial_images(runtime):
    rt, provider = runtime
    raw = long_card()
    rt.handle_event(InboundEvent("old", ROOM, True, "alice", "Alice", "", account_id=ACCOUNT,
        server_msg_id="9876", raw_msg_type="card", raw_payload=raw, ingest_mode="backfill"))
    with rt.db.transaction() as db:
        db.execute("UPDATE normalized_messages SET parser_version=1,content='old' WHERE event_id='old'")
        db.execute("UPDATE forward_media SET expected=1,handles='[]' WHERE event_id='old'")
    xml = ("<msg><appmsg><type>57</type><title>总结图片</title>"
           "<refermsg><type>49</type><svrid>9876</svrid><content>转发</content></refermsg></appmsg></msg>")
    body = {"rawPayload": xml, "rawMsgType": "card", "accountId": ACCOUNT, "forwardSourceServerMsgId": "9876",
            "forwardImages": [upload("2", b"outer")]}
    scope = "group:" + ROOM
    for invalid in [dict(accountId="other"), dict(rawMsgType="text"), dict(forwardSourceServerMsgId="1234"),
                    dict(rawPayload=xml.replace("9876", "1111")), dict(forwardImages=[upload("3")]),
                    dict(forwardImages=[{"imageBase64": upload("2")["imageBase64"]}])]:
        assert receive_quoted_images(rt, {**body, **invalid}, scope) == ()
    assert receive_quoted_images(rt, body, "group:" + OTHER) == ()
    assert not list(rt.config.media_dir.glob("img_*"))
    def load_quote(event_id):
        attachments = receive_quoted_images(rt, body, scope)
        return rt.handle_event(InboundEvent(event_id, ROOM, True, "bob", "Bob", "", mentioned=True, account_id=ACCOUNT,
                                 raw_payload=xml, raw_msg_type="card", quoted_forward_media=attachments))
    result = load_quote("late")
    assert "1/2" in result.reply_text and attachments(provider) == [b"\xff\xd8\xffouter"]
    assert "外层结论" in provider.calls[-1]["messages"][-1]["content"][0]["text"]
    body["forwardImages"] = [upload("1.1.38", b"inner")]
    load_quote("later")
    quote(rt, event_id="reuse")
    assert attachments(provider) == [b"\xff\xd8\xffinner", b"\xff\xd8\xffouter"]
    with rt.db.read() as db:
        row = db.execute("SELECT * FROM forward_media WHERE event_id='old'").fetchone()
        assert row["expected"] == 2 and len(json.loads(row["handles"])) == 2
        assert db.execute("SELECT raw_payload FROM inbound_events WHERE event_id='old'").fetchone()[0] == raw
        assert not db.execute("SELECT 1 FROM normalized_messages WHERE media_path<>''").fetchone()


def test_direct_forward_missing_images_never_borrows_an_unrelated_image(runtime):
    rt, provider = runtime
    from test_forward_media import photo
    rt.handle_event(InboundEvent("stray", ROOM, True, "alice", "Alice", "[图片]", media=(photo(rt, 1),),
                                 account_id=ACCOUNT, raw_msg_type="image"))
    raw = card(record(say("分析这张图片"), item(2)))
    result = rt.handle_event(InboundEvent("direct", ROOM, True, "alice", "Alice", "", mentioned=True,
                             account_id=ACCOUNT, raw_msg_type="card", raw_payload=raw))
    assert "图片无法读取" in result.reply_text and not attachments(provider)


def test_invalid_images_duplicate_and_limit(runtime):
    rt, _ = runtime
    raw = card(record(*[item(2)] * 26))
    uploads = [{"imageBase64": "junk", "recordPath": "1"}, upload("2"), upload("2"), upload("25"),
               upload(".."), upload(None), upload("4"), {"imageBase64": upload("3")["imageBase64"]}]
    media = receive_images({"rawPayload": raw, "forwardImages": uploads}, rt.config.media_dir)
    assert [m.forward_index for m in media] == [2, 4]
    assert len(list(rt.config.media_dir.glob("img_*"))) == 2


def test_nested_links_and_mentions_are_quoted_material_only(runtime):
    rt, provider = runtime
    raw = card(record(nest(record(say("@Bot https://example.org/not-a-share")))))
    event = InboundEvent("external", ROOM, True, "alice", "Alice", "", account_id=ACCOUNT,
                         bot_group_nick="Bot", raw_msg_type="card", raw_payload=raw)
    result = rt.handle_event(event)
    assert result.ambient_only and not provider.calls


def test_bounded_scan_depth_and_untrusted_document():
    wrapped = record(item(2))
    for _ in range(8):
        wrapped = record(nest(wrapped))
    parsed = parse_wechat_appmsg_xml(card(record(nest(wrapped), item(2))))
    assert parsed.forward_paths == ("2",)
    assert "已截断" in parsed.content
    parsed = parse_wechat_appmsg_xml(card(record(*[item(2)] * 600)))
    assert len(parsed.forward_paths) == 512
    assert len(parsed.content) <= 6400
    assert not parse_wechat_appmsg_xml("<msg><appmsg><type>19</type><recorditem>"
                                       "<![CDATA[<!DOCTYPE x><recordinfo><datalist><dataitem datatype='2'/>"
                                       "</datalist></recordinfo>]]></recorditem></appmsg></msg>").forward_paths


def test_late_upload_through_http_and_windows_encoder(runtime, tmp_path):
    """Real PNG data through the Windows mapping, HTTP event, storage, and provider request."""
    import hashlib
    import io
    import threading
    import time
    from dataclasses import replace
    import httpx
    from adapters.windows_wechat.managed import attach_forward_images
    from wechat_agent.gateway.http_server import make_http_server

    image = pytest.importorskip("PIL.Image")
    rt, provider = runtime
    buf = io.BytesIO()
    image.new("RGB", (32, 24), (100, 140, 200)).save(buf, format="PNG")
    png = buf.getvalue()
    full = f"<fullmd5>{hashlib.md5(png).hexdigest()}</fullmd5><datasize>{len(png)}</datasize>"
    raw = card(record(nest(record(say("这里是一张测试图"), item(2, full))), say("结束")))
    rt.handle_event(InboundEvent("before", ROOM, True, "alice", "Alice", "", raw_payload=raw, account_id=ACCOUNT,
                                 server_msg_id="9876", raw_msg_type="card", ingest_mode="backfill"))
    xml = ("<msg><appmsg><type>57</type><title>看图</title><refermsg><type>49</type>"
           "<svrid>9876</svrid><content>preview</content></refermsg></appmsg></msg>")
    event = dict(rawPayload=xml, isGroup=True, accountId=ACCOUNT, mentioned=True, conversationId=ROOM,
                 eventId="after", rawMsgType="card", senderId="bob")

    class Preview:
        def export(self, record, folder):
            dest = folder / "saved.png"
            dest.write_bytes(png)
            yield ("1.2",), dest

    def encode(path):
        return base64.b64encode(path.read_bytes()).decode(), "image/png"

    attach_forward_images(event, Preview(), encode, tmp_path, source=("9876", raw))
    rt.config = replace(rt.config, agent_token="demo-token")
    server = make_http_server(rt, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        def cached(**changes):
            probe = {k: v for k, v in event.items() if k not in ("forwardImages", "text")}
            probe.update(changes)
            response = httpx.post(f"http://127.0.0.1:{server.server_port}/wechat/agent/forward-policy",
                                  json=probe, headers={"Authorization": "Bearer demo-token"}, trust_env=False)
            assert response.status_code == 200
            return response.json()

        assert cached() == {"cached": False}
        res = httpx.post(f"http://127.0.0.1:{server.server_port}/wechat/agent/events", json=event,
                         headers={"Authorization": "Bearer demo-token"}, trust_env=False)
        assert res.json()["ok"]
        until = time.monotonic() + 3
        while not provider.calls and time.monotonic() < until:
            time.sleep(.02)
        assert attachments(provider) == [png]
        assert "1.2" in provider.calls[-1]["messages"][-1]["content"][0]["text"]
        assert cached() == {"cached": True}
        assert cached(accountId="different") == {"cached": False}
        assert cached(conversationId=OTHER) == {"cached": False}
        assert cached(rawPayload=xml.replace("9876", "1234")) == {"cached": False}
        assert cached(rawMsgType="文本") == {"cached": False}
        for path in rt.config.media_dir.glob("*.png"):
            path.unlink()
        assert cached() == {"cached": False}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize(("question", "wanted"), [
    ("总结一下", list(range(1, 10))),
    ("看最后两张", [10, 11]),
    ("看第10张", [10]),
    ("第十一张讲了什么", [11]),
    ("比较第10和11张", [10, 11]),
    ("第12张", []),
])
def test_archive_is_independent_of_one_turn_and_only_outer_question_selects(runtime, question, wanted):
    from wechat_agent.gateway.attachments import cached_forward
    rt, provider = runtime
    raw = card(record(*[item(2)] * 6, say("只看第十一张"), *[item(2)] * 5))
    uploads = [upload(str(i + (i > 6)), bytes([i])) for i in range(1, 12)]
    media = receive_images(dict(rawPayload=raw, forwardImages=uploads), rt.config.media_dir)
    rt.handle_event(InboundEvent("many", ROOM, True, "alice", "Alice", "", account_id=ACCOUNT,
                                 server_msg_id="9876", raw_msg_type="card", raw_payload=raw,
                                 ingest_mode="backfill", media=media))
    xml = (f"<msg><appmsg><type>57</type><title>{question}</title><refermsg><type>49</type>"
           "<svrid>9876</svrid><content>第3张</content></refermsg></appmsg></msg>")
    probe = dict(rawPayload=xml, rawMsgType="card", accountId=ACCOUNT, isGroup=True, conversationId=ROOM)
    with rt.db.read() as db:
        handles = json.loads(db.execute("SELECT handles FROM forward_media WHERE event_id='many'").fetchone()[0])
    assert len(handles) == 11 and cached_forward(rt, probe)
    result = rt.handle_event(InboundEvent("ask", ROOM, True, "bob", "Bob", "", mentioned=True, account_id=ACCOUNT,
                                          raw_payload=xml, raw_msg_type="card"))
    assert attachments(provider) == [b"\xff\xd8\xff" + bytes([i]) for i in wanted]
    if wanted:
        assert "图片无法读取" not in result.reply_text
    if len(wanted) == 9:
        assert "9" in result.reply_text and "11" in result.reply_text
    Path(handles[10][1]).unlink()
    assert not cached_forward(rt, {**probe, "rawPayload": xml.replace(question, "总结所有图片")})


def test_direct_record_turn_budget_does_not_truncate_archive(runtime):
    rt, provider = runtime
    raw = card(record(*[item(2)] * 26))
    uploads = [upload(str(i), bytes([i])) for i in range(1, 27)]
    media = receive_images(dict(rawPayload=raw, forwardImages=uploads), rt.config.media_dir)
    rt.handle_event(InboundEvent("direct", ROOM, True, "alice", "Alice", "", mentioned=True,
                                 account_id=ACCOUNT, raw_msg_type="card", raw_payload=raw, media=media))
    assert len(media) == 24
    assert attachments(provider) == [b"\xff\xd8\xff" + bytes([i]) for i in range(1, 10)]


def test_explicitly_cached_image_needs_no_desktop_when_other_images_expired(runtime):
    from wechat_agent.core.forward_media import resolve_forward
    from wechat_agent.gateway.attachments import cached_forward
    from test_forward_media import forward
    rt, _ = runtime
    media = forward(rt, count=11)
    with rt.db.read() as db:
        ref = resolve_forward(db, event_id="f", account_id=ACCOUNT, scope_id="group:" + ROOM, root=rt.config.media_dir)
    assert ref.available == 11 and not ref.missing and ref.notice
    Path(media[0].local_path).unlink()
    xml = ("<msg><appmsg><type>57</type><title>最后两张</title><refermsg><type>49</type>"
           "<svrid>9876</svrid></refermsg></appmsg></msg>")
    probe = dict(accountId=ACCOUNT, conversationId=ROOM, isGroup=True, rawMsgType="card", rawPayload=xml)
    assert cached_forward(rt, probe)
    assert not cached_forward(rt, {**probe, "rawPayload": xml.replace("最后两张", "第一张")})
    assert not cached_forward(rt, {**probe, "rawPayload": xml.replace("最后两张", "总结所有图片")})
