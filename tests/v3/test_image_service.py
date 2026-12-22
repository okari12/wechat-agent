"""Exercise both API shapes through the production image plugin, with synthetic HTTP only."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from wechat_agent.v3.hosted import image_setup
from wechat_agent.v3.hosted.openai_images import BASE
from wechat_agent.v3.hosted.providers import NativeRead

from .native_support import names, run
from .support import ALICE, ROOM

TOPIC = "橘红色的纸船载着松树，漂在雪山脚下的湖面上，手工剪纸风格"
PLAN = {
    "verification_id": "approved-v1",
    "native_model": "sample",
    "image_model": "approved-image",
    "allow_independent": True,
    "per_scope_daily": 1,
    "global_daily": 4,
    "reserve_yuan": 0.2,
}


def native(*items, **extra):
    return {"status": "completed", "model": "sample", "output": list(items), **extra}


def test_no_implicit_credential_reuse_or_automatic_spend(trial, monkeypatch, tmp_path):
    profile = NativeRead("chat", "sample", True, endpoint=BASE + "/", actions=True)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(PLAN))
    transport = httpx.MockTransport(lambda _: pytest.fail("not authorized to spend"))
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "active-connection")
    monkeypatch.delenv("WECHAT_V3_IMAGE_KEY", raising=False)
    for change in ({"endpoint": "https://service.example/v1"}, {"actions": False}, {"image_in": False}, {}):
        if not change:
            monkeypatch.delenv("WECHAT_V3_MODEL_KEY")
        with pytest.raises(ValueError):
            image_setup.configured(replace(profile, **change), trial.app.budget.rates, plan, transport=transport)
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "active-connection")
    trial.app.native_read = image_setup.configured(profile, trial.app.budget.rates, plan, transport=transport)
    trial.app.set_skill(ROOM, "hosted_image", enabled=True)
    trial.app.grant(ROOM, ALICE, {"images.create", "hosted.image"})
    trial.model.replies = ["没有生成。"]
    run(trial, "请画一张小猫插画")
    assert "create_image" in names(trial.model.calls[0])
