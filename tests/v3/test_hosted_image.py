"""No real image generation. The transport returns a single synthetic color swatch."""

from dataclasses import replace
from io import BytesIO

import pytest

from wechat_agent.v3.hosted.image_port import ImageResult, VerifiedImage
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.policy.metering import Rates

from .native_support import (
    attachment_choices,
    attachment_limit,
    names,
    result,
    run,
    tools,
)
from .support import ALICE, ROOM, deliver


def preview(r, key="a"):
    def invoke():
        call = r.model.calls[-1]
        assert not attachment_choices(call)
        handle = result(call, key)["asset_ids"][0]
        return tools(("preview" + key, "web_fetch", {"target": handle, "cursor": "", "range": [], "focus": "", "include_media": False}))

    return invoke


def pick(r, key="a"):
    def invoke():
        call = r.model.calls[-1]
        assert call["messages"][-1]["content"][-1]["type"] == "image_url"
        handle = result(call, key)["asset_ids"][0]
        return tools(("select" + key, "attach", {"asset_ids": [handle]}))

    return invoke

ORDER = "请用付费生图生成一张小猫插画"
DRAW = tools(("a", "create_image", {"prompt": "小猫插画"}))
ALLOW = '{"action":"allow","category":"safe","reason":"clear","source":"unknown"}'


def swatch(size=256, fmt="PNG"):
    image = pytest.importorskip("PIL.Image")
    stream = BytesIO()
    image.new("RGB", (size, size), "blue").save(stream, format=fmt)
    return stream.getvalue()


@pytest.fixture
def paid(trial):
    pytest.importorskip("PIL.Image")
    r = trial
    r.paid = []
    r.output = lambda request: ImageResult(request.request_id, "fixture", "image/png", swatch())

    def send(request, timeout):
        r.paid.append(request)
        return r.output(request)

    profile = NativeRead("responses", "sample", True, endpoint="fixture", actions=True)
    rates = Rates("sample", 2, 1, 10, scope_daily_nano=5000000)
    port = VerifiedImage(profile.primary_key, "fixture", rates, 100000, send)
    r.app.native_read = replace(profile, hosted_image=port)
    r.app.budget = replace(r.app.budget, rates=rates)
    r.model.meter_model = "sample"
    r.model.verified_output_limit = True
    r.app.set_skill(ROOM, "hosted_image", enabled=True)
    r.app.grant(ROOM, ALICE, {"images.create", "hosted.image"})
    return r


@pytest.mark.parametrize("order", [ORDER, "我同意付费，画一张小猫插画。"])
def test_paid_image_must_be_reviewed_then_previewed_and_attached(paid, order):
    paid.model.replies = [DRAW, ALLOW, preview(paid), pick(paid), "小猫来了"]
    run(paid, order)
    assert len(paid.paid) == 1 and paid.paid[0].prompt == "小猫插画"
    assert set(vars(paid.paid[0])) == {"prompt", "request_id"}
    assert attachment_limit(paid.model.calls[0]) > 0 and not attachment_choices(paid.model.calls[0])
    assert {"create_image", "attach"} <= names(paid.model.calls[0])
    assert "create_image" not in names(paid.model.calls[2])
    with paid.app.store.read() as db:
        assert tuple(
            db.execute("SELECT state,nano FROM model_usage WHERE stage='hosted_image'").fetchone()
        ) == ("settled", 100000)
        assert tuple(db.execute("SELECT previewed,submitted FROM rendered_assets").fetchone()) == (1, 1)


def test_crash_cannot_replay_paid_generation(paid):
    from wechat_agent.v3.persistence.runtime import NATIVE_LEASE_MS

    from .native_support import receive
    from .test_task_runtime import Crash

    r = paid

    def crash(request):
        raise Crash()

    r.output = crash
    r.model.replies = [DRAW]
    rid = receive(r, ORDER)
    with pytest.raises(Crash):
        r.app.work_one()
    profile, budget = r.app.native_read, r.app.budget
    r.app.close()
    r.now[0] += NATIVE_LEASE_MS
    r.app = r.reopen(profile)
    r.app.budget = budget
    r.model.replies = ["上次结果和计费都没能确认，先不重试了。"]
    assert r.app.work_one() == rid
    assert len(r.paid) == 1
    assert "计费" in deliver(r).text
    with r.app.store.read() as db:
        assert tuple(
            db.execute("SELECT state,reserved FROM model_usage WHERE stage='hosted_image'").fetchone()
        ) == ("uncertain", 100000)
        assert not db.execute("SELECT 1 FROM artifacts").fetchone()
