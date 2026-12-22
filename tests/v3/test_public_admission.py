"""Offline egress tests. Search vocabulary is free, inputs and destinations are scoped."""

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.policy.egress import Egress, destination
from wechat_agent.v3.web.http import Unsafe

from .native_support import ARTICLE, result, run, tools
from .support import deliver


@pytest.mark.parametrize(
    "query",
    [
        "上海科技馆 儿童票",
        "Shanghai Science and Technology Museum tickets",
        "博物馆 儿童免票政策",
        "HTTP/2 stream reset",
        "std::vector iterator",
        "LibDemo 2.1 ReadTimeout",
        "planet visibility Beijing Friday",
        "A17 official retail MSRP",
        "site:bilibili.com/video/1",
        'intitle:"上海博物馆" after:2026-12-01',
        "CPU A/B 20261222 size=8 50%",
        "v3.1.6.0 密码学",
        "release 8aca26050ee99d4970a9e06adabc1e12",
        "C++ std::mutex / pthread / 8*16=128",
    ],
)
def test_free_queries_after_observation(query):
    assert Egress.bind("按材料查公开信息").release(query) == query


@pytest.mark.parametrize(
    "value",
    [
        "private@example.org",
        "wxid_test",
        "ｗｘｉｄ＿test",
        "api_key=test-only",
        "Bearer ABcd_123456",
        "138 0000 0000",
        "１３８００００００００",
        "138%200000%200000",
        "a%2540example.org",
        "11010120000101003X",
        "6222-0000-0000-0000",
        "192.168.1.22",
        "machine.internal",
        "file:///home/private",
        "secret:123",
        "sk-dummy-sentinel",
        "c:\\Users\\local",
        "x\u200dy",
        "site:internal",
        "a\nb",
        "群聊原话",
        "token=secret",
        "sessionid=sample",
        "我的密码",
        "auth:demo",
        "https://example.org/",
        "已隐藏",
    ],
)
def test_private_information_is_rejected_after_normalization(value):
    with pytest.raises(Rejected, match="invalid_query"):
        Egress.bind("查公开文档").release(value)


@pytest.mark.parametrize(
    "raw",
    [
        "http://127.0.0.1/a",
        "https://user:pass@example.com",
        "https://example.com/?token=redacted",
        "https://example.com/secret%3Dprivate",
        "https://example.com/?q=wx%2569d_test",
        "https://example.com/#fragment\n",
        "https://example.com/?q=Bearer%20synthetic",
        "https://example.com/?api%255fkey=synthetic",
        "https://example.com/?q=sk-synthetic",
    ],
)
def test_untrusted_destination_is_never_opened(raw):
    with pytest.raises(Unsafe):
        destination(raw)


def test_native_dlp_rejection_then_translation(trial):
    trial.model.replies = [
        tools(("bad", "web_search", {"query": "wxid_synthetic"})),
        tools(("ok", "web_search", {"query": "Beijing planet visibility"})),
        "周五可以看到行星。",
    ]
    trial.web.pages = [[ARTICLE]]
    run(trial, "帮我查一下北京能看到什么行星")
    assert "wxid_synthetic" not in str(trial.model.calls[1])
    assert result(trial.model.calls[1], "bad")["safe_code"] == "invalid_query"
    assert [call[1] for call in trial.web.calls] == ["Beijing planet visibility"]
    assert "周五" in deliver(trial).text


@pytest.mark.parametrize("veto", ["别联网", "仅在本地处理", "禁止对外搜索", "只读原文", "不允许外传"])
def test_whole_request_veto_before_splitting(veto):
    assert not Egress.bind("帮我联网核对上海科技馆周六的票价，另外提醒我发月报，" + veto).search


@pytest.mark.parametrize("restricted", ["Acme Labs", "aCmeLaBs", "３５.００元", "¥35", "035.000"])
def test_protected_cells_stay_local_in_queries_and_destinations(restricted):
    from urllib.parse import quote_plus

    boundary = Egress.bind("查型号", rows=[["型号", "客户", "内价"], ["T35", "ACME LABS", "￥35.00"]])
    assert boundary.release("T35 retail") == "T35 retail"
    with pytest.raises(Rejected, match="invalid_query"):
        boundary.release("T35 " + restricted)
    with pytest.raises(Unsafe):
        boundary.open("https://public.example/search?q=" + quote_plus(restricted))


def test_numeric_public_resource_paths_do_not_need_site_exemptions():
    ref = "2000000000000000301"
    link = f"https://x.com/alice/status/{ref}"
    assert destination(link) == link
    for url in [link + "?q=" + ref, link.replace("x.com", "x.com.example")]:
        assert destination(url) == url
    with pytest.raises(Unsafe):
        destination(link.replace("alice", "wxid_test"))


def test_public_site_search_operator_allows_public_domains_only():
    boundary = Egress.bind("帮我搜个视频")
    assert boundary.release("site:bilibili.com 奶蛙") == "site:bilibili.com 奶蛙"
    assert boundary.release("site:douyin.com 可爱小猫") == "site:douyin.com 可爱小猫"
    for bad in ("site:internal 奶蛙", "site:machine.internal 奶蛙", "site:192.168.1.22 test", "site:localhost/secret"):
        with pytest.raises(Rejected, match="invalid_query"):
            boundary.release(bad)


def test_hex_asset_version_hash_is_not_mistaken_for_bank_card():
    beacon = "https://static.cloudflareinsights.com/beacon.min.js/vce701823e78c4301a35b7e07294d87301792088814092"
    assert destination(beacon) == beacon
    for digits in ("6222000000000000", "13800000000", "11010120000101003X"):
        url = "https://example.com/v3.1.6.0/?id=" + digits
        assert destination(url) == url
        with pytest.raises(Rejected, match="invalid_query"):
            Egress.bind("公开搜图").release(digits)
