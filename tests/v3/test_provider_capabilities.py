"""Pure connection contracts and local synthetic admission checks."""

from dataclasses import replace

import pytest

from wechat_agent.v3.hosted.port import VerifiedSearch
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.policy.metering import Rates

from . import test_hosted_search as hosted_cases
from .native_support import receive, run
from .support import deliver, failed_delivery
from .test_hosted_contract import REQUEST

hosted = hosted_cases.hosted


def test_connection_discloses_only_implemented_contracts():
    chat = NativeRead("chat", "vision-code-image")
    assert [c.name for c in chat.capabilities] == ["exchange"]
    (exchange,) = chat.capabilities
    assert "image" not in exchange.inputs and exchange.max_cost_nano is None
    assert exchange.protocol == "chat" and exchange.version and exchange.validator
    assert not exchange.retryable
    assert "image" in replace(chat, image_in=True).capabilities[0].inputs
    assert replace(chat).key == chat.key
    assert replace(chat, verification_id="new-guarantees").key != chat.key


def test_verified_search_bound_to_primary_contract():
    profile = NativeRead("responses", "test", endpoint="fixture")
    port = VerifiedSearch(
        profile.primary_key, "verified", Rates("test", 2, 1, 10), 1000, 4096, lambda *_: None
    )
    active = replace(profile, hosted=port)
    exchange, search = active.capabilities
    assert exchange == profile.capabilities[0]
    assert search.name == "hosted_search" and search.inputs == ("public_query",)
    assert not search.retryable and search.max_cost_nano == 14312
    assert active.primary_key == profile.primary_key and active.key != profile.key
    for change in ({"model": "other"}, {"image_in": True}, {"verification_id": "new"}):
        with pytest.raises(ValueError, match="invalid_hosted_connection"):
            replace(active, **change)
    for change in ({"verification_id": "rotation"}, {"fee_nano": 2000}, {"max_input_tokens": 2048}):
        assert replace(active, hosted=replace(port, **change)).key != active.key


@pytest.mark.parametrize("limit", ["scope_daily_nano", "global_daily_nano"])
def test_insufficient_funds_hide_hosted_before_model(hosted, limit):
    hosted_cases.inject(hosted, rates=Rates("sample", 2, 1, 10, **{limit: 100000}), fee=99000)
    hosted.model.replies = [hosted_cases.FIND]
    run(hosted, REQUEST)
    assert not hosted.model.calls and not hosted.paid
    failed_delivery(hosted, "turn_budget")


@pytest.mark.parametrize("change", [{"model": "different"}, {"verification_id": "new"}, {"image_in": False}])
def test_queued_run_cannot_switch_guarantees(trial, change):
    trial.app.native_read = NativeRead("responses", "sample", image_in=True)
    rid = receive(trial, "你好")
    trial.app.native_read = replace(trial.app.native_read, **change)
    assert trial.app.work_one() == rid
    assert not trial.model.calls


def test_meter_suspension_survives_contract_upgrade(hosted):
    from wechat_agent.v3.contracts import digest

    hosted.send = lambda *_: replace(hosted_cases.RESPONSE, output_tokens=513)
    hosted.model.replies = [hosted_cases.FIND, "未确认。"]
    run(hosted, REQUEST)
    deliver(hosted)
    profile = hosted.app.native_read
    legacy = digest(
        "read-v2",
        profile.protocol,
        profile.model,
        profile.endpoint,
        profile.image_in,
        profile.effort,
        profile.actions,
        profile.chat_continuation,
    )
    with hosted.app.store.write() as db:
        db.execute(
            "UPDATE hosted_suspensions SET verification=?",
            (digest("hosted-verified", legacy, profile.hosted.verification_id),),
        )
    hosted.model.calls.clear()
    run(hosted, REQUEST, "upgraded")
    assert not hosted.model.calls and len(hosted.paid) == 1
    failed_delivery(hosted, "hosted_suspended")
