"""A04. Program-owned pricing, shared reservations and bounded unknowns. All prices are fixtures."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.policy import metering
from wechat_agent.v3.policy.budget import Budget

from .support import ALICE, MONTH, ROOM, ask, deliver, failed_delivery
from .test_operator_commands import OTHER
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture
from .test_operator_preview import preview
from .test_provider_parity import codec as codec  # noqa: PLC0414 - shared pytest fixture
from .test_provider_parity import start


def prices(**kw):
    return metering.Rates(model="sample", input_nano=2000, cached_nano=400, output_nano=8000, **kw)


def totals(r, scope=ROOM, run=None):
    with r.app.store.read() as db:
        return metering.summary(db, scope.key, r.now[0], run=run)


def test_both_codecs_charge_actual_uncached_and_cached_usage_once(codec):
    r = codec
    r.app.budget = Budget(rates=prices())
    r.model.replies = [httpx.ConnectError("temporary"), "收到。"]
    rid = start(r, text="看得到吗")
    assert r.app.work_one() == rid
    m = totals(r, run=rid)
    assert m["settled"] == m["calls"] == 1
    assert m["input"] == 60 and m["cached"] == 12 and m["output"] == 8
    assert m["nano"] == 48 * 2000 + 12 * 400 + 8 * 8000
    assert not m["uncertain"] and not m["held"]
    assert [0.3] == r.delays
    assert start(r, text="看得到吗") == rid and not r.app.work_one()
    assert deliver(r).text == "收到。" and not r.app.delivery.claim(ROOM, "desk")
    assert totals(r) == m


@pytest.mark.parametrize(
    "error,state",
    [
        (httpx.ConnectTimeout("no socket"), "rejected"),
        (httpx.ConnectError("not sent"), "rejected"),
        (httpx.ReadTimeout("response lost"), "uncertain"),
        (httpx.WriteError("partial send"), "uncertain"),
        (httpx.Response(429, text="limit"), "rejected"),
        (httpx.Response(403, text="forbidden"), "rejected"),
        (httpx.Response(503, text="upstream lost"), "uncertain"),
    ],
)
def test_failed_requests_preserve_only_uncertain_reservations(codec, error, state):
    r = codec
    r.app.budget = Budget(rates=prices(), estimate=lambda *args: 200)
    r.model.replies = [error] * 3
    rid = start(r)
    assert r.app.work_one() == rid
    m = totals(r)
    assert m[state] == 1 and m["nano"] == m["settled"] == 0
    assert m["held"] == ((200 * 2000 + 4096 * 8000) if state == "uncertain" else 0)
    assert len(r.requests) == (3 if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)) else 1)
    assert not r.app.jobs(ROOM, ALICE)
    assert totals(r, run=rid) == m


def test_default_no_price_and_cancelled_result_accounted_without_private_payload(codec):
    r = codec
    rid = start(r)

    def cancel():
        assert r.app.cancel(ROOM, ALICE, rid)
        return MONTH

    r.model.replies = [cancel]
    assert r.app.work_one() == rid
    m = totals(r)
    assert m["unpriced"] == m["calls"] == 1 and m["input"] == 60
    assert not m["uncertain"] and not m["settled"] and not r.app.jobs(ROOM, ALICE)
    with r.app.store.read() as db:
        row = dict(db.execute("SELECT * FROM model_usage").fetchone())
        assert "月报" not in str(row) and ALICE not in str(row)


def priced(panel, **kw):
    panel.model.meter_model = "sample"
    panel.model.verified_output_limit = True
    panel.app.budget = Budget(rates=prices(**kw), estimate=lambda *args: 100, reserve=100)


def test_preview_shares_counters_and_group_money_ceiling_with_chat(panel):
    r = panel
    priced(r, scope_daily_nano=1_100_000)
    r.model.replies = ["收到", "第二次"]
    assert preview(r.mac, "你好")["data"]["calls"] == 1
    assert preview(r.mac, "再问一次", "second")["data"]["calls"] == 1
    assert totals(r)["nano"] == 2 * (10 * 2000 + 4 * 8000)
    assert not totals(r, OTHER)["calls"]
    assert r.mac.show()["data"]["monitor"]["metering"] == totals(r)
    assert r.mac.show()["data"]["monitor"]["calls"] == 2
    rid = r.app.receive(ROOM, Message("x", ALICE, "再来", r.now[0], True))
    assert r.app.work_one() == rid
    failed_delivery(r, "cost_limit")
    assert r.app.status(ROOM, ALICE, rid)["model_calls"] == 0
    assert totals(r)["calls"] == 2
    r.now[0] += 86400000
    assert not totals(r)["calls"]
    ask(r, "next", "你好", "你好呀")
    assert totals(r)["calls"] == 1


@pytest.mark.parametrize("cap", [{"global_daily_nano": 1200000}, {"global_daily_calls": 1}])
def test_concurrent_groups_cannot_race_shared_budget(panel, cap):
    r = panel
    priced(r, **cap)
    started, release = Event(), Event()

    def blocked():
        started.set()
        assert release.wait(5)
        return {"action": "list"}

    r.model.replies = [blocked]
    a = r.app.receive(ROOM, Message("a", ALICE, "之前的待办", r.now[0], True))
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(r.app.work_one)
        try:
            assert started.wait(3)
            assert totals(r)["held"] == 1000000
            b = r.app.receive(OTHER, Message("b", ALICE, "帮我查查", r.now[0], True))
            assert r.app.work_one() == b
            assert not totals(r, OTHER)["calls"]
            assert len(r.model.calls) == 1
        finally:
            release.set()
        assert pending.result() == a
    assert totals(r)["nano"] == 52000 and totals(r)["held"] == 0
    assert r.mac.show(OTHER)["data"]["monitor"]["metering"]["nano"] == 0


def test_missing_invalid_or_unexpected_model_usage_keeps_reservation_and_survives_restart(panel):
    r = panel
    priced(r)
    replies = [
        {},
        {"input_tokens": 10, "output_tokens": -2},
        {"input_tokens": 10, "output_tokens": 2, "raw_model": "unknown"},
        {"input_tokens": 10, "output_tokens": 1, "cached_input_tokens": 20},
    ]
    for i, attrs in enumerate(replies):
        r.app.provider = SimpleNamespace(
            meter_model="sample", chat=lambda fields=attrs, **kw: SimpleNamespace(content='{"action":"list"}', **fields)
        )
        rid = r.app.receive(ROOM, Message(str(i), ALICE, "看看日程", r.now[0], True))
        assert r.app.work_one() == rid
        assert totals(r, run=rid)["uncertain"] == 1
    r.app = r.reopen()
    assert totals(r)["held"] == 4_000_000


def test_configuration_rejects_wrong_model_unknown_fields_and_imprecise_prices(tmp_path):
    config = tmp_path / "rates.json"
    config.write_text(
        '{"model":"sample","input_per_million":2,"output_per_million":8,"cached_per_million":0.4,'
        '"scope_daily_yuan":1.1,"global_daily_yuan":4.2,"global_daily_calls":30}'
    )
    assert metering.load(config, "sample") == prices(
        scope_daily_nano=1100000000, global_daily_nano=4200000000, global_daily_calls=30
    )
    with pytest.raises(ValueError):
        metering.load(config, "other")
    for raw in (
        '{"x":1}',
        '{"global_daily_calls":true}',
        '{"global_daily_calls":1,"global_daily_calls":2}',
        '{"global_daily_yuan":0.0000000001}',
        '{"input_per_million":-1}',
        '{"scope_daily_yuan":5}',
        '{"model":"sample","input_per_million":1,"output_per_million":1.0001}',
    ):
        config.write_text(raw)
        with pytest.raises(ValueError):
            metering.load(config, "sample")


def test_operator_supplies_optional_rates_to_existing_service_entrypoint(tmp_path, monkeypatch):
    import sys
    from contextlib import nullcontext

    from wechat_agent.v3 import __main__ as host

    config = tmp_path / "sample-price.json"
    config.write_text('{"model":"sample","input_per_million":2,"output_per_million":8,"cached_per_million":0.4}')
    args = [
        "host",
        "--account",
        ROOM.account,
        "--device",
        "desk",
        "--data",
        str(tmp_path / "instance"),
        "--peer",
        ROOM.peer,
        "--member",
        ALICE,
        "--model",
        "sample",
        "--base-url",
        "https://model.example/",
        "--model-pricing",
        str(config),
    ]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setenv("WECHAT_V3_ADAPTER_TOKEN", "a" * 40)
    monkeypatch.setattr(host, "workers", lambda *a: nullcontext())
    seen = []

    def serve(server, **kw):
        seen.append(server.app.budget.rates)

    monkeypatch.setattr(host.LocalGateway, "serve_forever", serve)
    host.main()
    assert seen == [prices()]
    config.write_text('{"model":"other","input_per_million":2,"output_per_million":8}')
    with pytest.raises(SystemExit):
        host.main()
    assert len(seen) == 1


def test_hot_provider_change_does_not_inherit_another_models_price(panel):
    r = panel
    priced(r)
    r.model.meter_model = "other"
    rid = r.app.receive(ROOM, Message("hot", ALICE, "说说", r.now[0], True))
    assert r.app.work_one() == rid and not r.model.calls
    assert r.app.status(ROOM, ALICE, rid)["reason"] == "unpriced_model"
    assert totals(r)["calls"] == 0


def test_process_exit_after_dispatch_keeps_the_reservation(panel):
    r = panel
    priced(r, scope_daily_nano=1_100_000)

    def interrupted():
        raise SystemExit()

    r.model.replies = [interrupted]
    first = r.app.receive(ROOM, Message("first", ALICE, "问问", r.now[0], True))
    with pytest.raises(SystemExit):
        r.app.work_one()
    r.app = r.reopen()
    priced(r, scope_daily_nano=1_100_000)
    assert totals(r)["held"] == 1000000
    rid = r.app.receive(ROOM, Message("other", "bob", "问问别的", r.now[0], True))
    assert r.app.work_one() is None  # The previous generation lease still owns this room.
    assert r.app.cancel(ROOM, ALICE, first)
    assert totals(r)["held"] == 1000000
    assert r.app.work_one() == rid
    assert r.app.status(ROOM, "bob", rid)["reason"] == "cost_limit"
    assert len(r.model.calls) == 1


@pytest.mark.parametrize("verified", [True, False])
def test_hard_budget_requires_verified_output_limit_before_any_call(panel, verified):
    r = panel
    priced(r, scope_daily_nano=1_100_000)
    r.model.verified_output_limit = verified
    r.model.replies = [{"action":"list"}]
    rid = r.app.receive(ROOM, Message("ceiling", ALICE, "看日程", r.now[0], True))
    assert r.app.work_one() == rid
    if verified:
        assert r.model.calls[0]["max_output_tokens"] == 100
    else:
        assert r.app.status(ROOM, ALICE, rid)["reason"] == "unverified_limit"
        assert not r.model.calls and not totals(r)["calls"]
