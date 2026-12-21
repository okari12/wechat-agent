"""Synthetic public pages based on the project's existing supported response formats."""
import json

import httpx
import pytest

from wechat_agent.v3.sites import configured

from .test_public_reader import BODY
from .test_public_reader import reader as base_reader

SITES = configured(("bilibili", "xiaohongshu"))

ID = "a"*24
NOTE = "https://www.xiaohongshu.com/explore/"+ID
BV = "BV1234567890"
VIDEO = "https://www.bilibili.com/video/"+BV
CDN = "https://demo.bilivideo.com/post.mp4?sig=rotating"


def reader(handler, **kw):
    return base_reader(handler, sites=SITES, **kw)


def note_html(data):
    return "<script>window.__INITIAL_STATE__="+json.dumps(data, ensure_ascii=False)+";</script>"


def test_read_only_correct_note_and_its_public_media_no_executable_script():
    clip = "https://video.xhscdn.com/demo.mp4"
    note = {"noteId": ID, "title": "评测", "desc": BODY, "type": "video",
            "video": {"media": {"stream": {"h264": [{"masterUrl": clip}]}}}}
    raw = note_html({"note": {"noteDetailMap": {
        "b"*24: {"note": {"title": "不相关的推荐"}}, ID: {"note": note}}}})
    page = reader(lambda _: httpx.Response(200, html=raw)).read(NOTE)
    assert page.title == "评测" and page.text == BODY and page.video == clip and page.status == "ok"
    for url in [NOTE.replace(ID, "b"*23+"c"), NOTE.replace(".com/", ".com.example/")]:
        assert reader(lambda _: httpx.Response(200, html=raw)).read(url).status == "unreadable"


def test_xhs_mobile_page_respects_access_walls_and_short_description():
    note = {"noteId": ID, "title": "夏季鞋履", "desc": "一双鞋。",
            "imageList": [{"urlDefault":"https://sns.xhscdn.com/1.png"},
                          {"infoList":[{"url":"https://sns.xhscdn.com/2.jpeg"}]}]}
    raw = note_html({"noteData": {"data": {"noteData": note}}})
    page = reader(lambda _: httpx.Response(200, html=raw)).read(NOTE)
    assert page.status == "ok" and len(page.images) == 2 and "一双鞋" in page.text
    for html in ["<title>请登录后查看</title>"+raw, "请完成验证"+raw, raw.replace("="+ "{", "=run({")]:
        page = reader(lambda _, html=html: httpx.Response(200, html=html)).read(NOTE)
        assert page.status != "ok" and not page.images


def api(calls, *, status=200, code=0, play_code=0):
    def serve(req):
        assert not req.headers.get("authorization") and not req.headers.get("cookie")
        calls.append(req.url.path)
        if req.headers["host"] == "www.bilibili.com":
            return httpx.Response(status, html="<title>播放页</title>")
        assert req.headers["host"] == "api.bilibili.com" and req.url.params["bvid"] == BV
        if req.url.path == "/x/web-interface/view":
            return httpx.Response(200, json={"code":code, "data": {
                "bvid": BV, "title":"读书会","desc":"几种读书方法",
                "pages":[{"page":1,"cid":33,"part":"导言","duration":120},
                         {"page":2,"cid":44,"part":"示例","duration":90}]}})
        assert req.url.path == "/x/player/playurl" and req.url.params["cid"] == "44"
        return httpx.Response(200, json={"code":play_code, "data":{"durl":[{"url":CDN,"size":1200}]}})
    return serve


def test_bilibili_requested_part_only_preserved_in_citation_and_video_lookup():
    calls = []
    url = VIDEO+"?p=2&share_token=private"
    page = reader(api(calls), allow_media=True).read(url)
    assert page.status == "ok" and "示例" in page.title and "导言" not in page.title
    assert SITES.redact(page.url) == VIDEO+"?p=2" and "private" not in page.url
    assert page.duration == 90 and page.video == CDN
    assert len(calls) == 3
    plain = reader(api([])).read(url)
    assert "示例" in plain.title and not plain.video
    assert reader(api([]), allow_media=True).read(VIDEO+"?p=999").status == "unreadable"


@pytest.mark.parametrize("kw", [{"status":403}, {"code":-101}, {"play_code":-10403}])
def test_no_private_or_login_gated_playback(kw):
    calls = []
    page = reader(api(calls, **kw), allow_media=True).read(VIDEO+"?p=2")
    assert not page.video
    if "status" in kw:
        assert len(calls)==1 and page.status == "restricted"
    elif "code" in kw:
        assert page.status == "login_required" and len(calls)==2
    else:
        assert page.status == "partial" and "示例" in page.title


def test_text_request_never_calls_playback_api_even_with_service_media_permission():
    calls = []
    page = reader(api(calls), allow_media=True).read(VIDEO+"?p=2", media=False)
    assert not page.video and len(calls)==2 and "示例" in page.title


def test_no_id_in_direct_mobile_note_cannot_replace_page_with_recommendation():
    raw = note_html({"noteData": {"data": {"noteData": {"title": "推荐的另一篇", "desc": BODY}}}})
    assert reader(lambda _: httpx.Response(200, html=raw)).read(NOTE).status == "unreadable"
