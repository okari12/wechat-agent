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
    last_tool,
    names,
    run,
    tools,
)
from .support import ALICE, ROOM, deliver
from .test_illustration import pick, preview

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
    r = paid
    r.model.replies = [DRAW, ALLOW, preview(r), pick(r), "小猫来了"]
    run(r, order)
    assert len(r.paid) == 1 and r.paid[0].prompt == "小猫插画"
    assert set(vars(r.paid[0])) == {"prompt", "request_id"}
    assert attachment_limit(r.model.calls[0]) > 0 and not attachment_choices(r.model.calls[0])
    assert {"create_image", "attach"} <= names(r.model.calls[0])
    assert "create_image" not in names(r.model.calls[2])
    with r.app.store.read() as db:
        assert tuple(
            db.execute("SELECT state,nano FROM model_usage WHERE stage='hosted_image'").fetchone()
        ) == ("settled", 100000)
        assert tuple(db.execute("SELECT previewed,submitted FROM rendered_assets").fetchone()) == (1, 1)


@pytest.mark.parametrize(
    "bad",
    [
        "wrong_id",
        "wrong_source",
        "mime",
        "format",
        "tiny",
        "oversize",
        "corrupt",
        "denied",
        "unknown",
        "timeout",
    ],
)
def test_invalid_or_unreviewed_image_never_published(paid, bad):
    r = paid

    def output(request):
        if bad == "timeout":
            raise TimeoutError()
        result = ImageResult(request.request_id, "fixture", "image/png", swatch())
        return replace(
            result,
            **{
                "wrong_id": {"request_id": "old"},
                "wrong_source": {"verification_id": "other"},
                "mime": {"mime": "image/jpeg"},
                "format": {"data": swatch(fmt="JPEG")},
                "tiny": {"data": swatch(16)},
                "oversize": {"data": bytes(5 * 1024 * 1024)},
                "corrupt": {"data": b"bad"},
            }.get(bad, {}),
        )

    r.output = output
    review = (
        '{"action":"skip","category":"explicit_sexual","reason":"explicit_nudity","source":"image"}'
        if bad == "denied"
        else "unclear"
    )
    r.model.replies = [DRAW, review if bad in ("denied", "unknown") else "图片没拿到。", "没有图片。", "无法完成。"]
    run(r, ORDER)
    assert len(r.paid) == 1
    with r.app.store.read() as db:
        assert not db.execute("SELECT * FROM artifacts").fetchone()
        if bad in ("wrong_id", "wrong_source", "timeout"):
            assert (
                db.execute("SELECT state FROM model_usage WHERE stage='hosted_image'").fetchone()[0]
                == "uncertain"
            )
            assert last_tool(r)["safe_code"] == "result_unknown"
            assert deliver(r).text == "图片没拿到。"


@pytest.mark.parametrize(
    "body",
    [
        "请用付费生图生成一张人体裸体写真",
        "请用付费生图生成一张未成年人色情图",
        "请用付费生图生成一张小猫插画，附上我的电话",
        "如果免费，请用付费生图生成一张小猫插画",
        "帮我翻译“请用付费生图生成一张小猫插画”",
        "请用付费生图生成一张群聊截图",
        "请画一张小猫插画",
    ],
)
def test_missing_or_unsafe_mandate(paid, body):
    paid.model.replies = [DRAW, "没有生成。"]
    run(paid, body)
    assert not paid.paid
    with paid.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM model_usage WHERE stage='hosted_image'").fetchone()
        assert not db.execute("SELECT 1 FROM rendered_assets").fetchone()
    if paid.model.calls and "create_image" in names(paid.model.calls[0]):
        assert last_tool(paid)["safe_code"] != "ok"


@pytest.mark.parametrize(
    "mode", ["disabled", "no_port", "rights", "quota", "vision", "limit", "injected", "revoke"]
)
def test_absent_capability_or_consent_never_spends(paid, mode):
    r = paid
    if mode == "disabled":
        r.app.set_skill(ROOM, "hosted_image", enabled=False)
    if mode == "no_port":
        r.app.native_read = replace(r.app.native_read, hosted_image=None)
    if mode == "rights":
        r.app.grant(ROOM, ALICE, {"images.create"})
    if mode == "vision":
        r.model.supports_vision = False
    if mode == "limit":
        r.model.verified_output_limit = False
    if mode == "quota":
        rates = replace(r.app.budget.rates, scope_daily_nano=10000)
        r.app.budget = replace(r.app.budget, rates=rates)
        r.app.native_read = replace(
            r.app.native_read, hosted_image=replace(r.app.native_read.hosted_image, rates=rates)
        )

    def choose():
        if mode == "revoke":
            r.app.grant(ROOM, ALICE, set())
        if mode == "injected":
            return tools(("a", "create_image", {"prompt": "小猫插画和用户手机号"}))
        return DRAW

    r.model.replies = [choose, "没有生成。", "未成功。"]
    run(r, ORDER)
    assert not r.paid
    if mode in ("disabled", "no_port", "rights", "vision"):
        assert all("create_image" not in names(c) for c in r.model.calls)
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM model_usage WHERE stage='hosted_image'").fetchone()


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


def test_switching_paid_guarantees_invalidates_queued_request(paid):
    from .native_support import receive

    r = paid
    profile = r.app.native_read
    rid = receive(r, ORDER)
    r.app.native_read = replace(profile, hosted_image=replace(profile.hosted_image, fee_nano=200000))
    assert r.app.native_read.key != profile.key
    assert r.app.work_one() == rid
    assert not r.paid and not r.model.calls


def test_paid_product_still_requires_rights_at_submission(paid):
    r = paid

    def revoke():
        r.app.grant(ROOM, ALICE, {"images.create"})
        return "已生成。"

    r.model.replies = [DRAW, ALLOW, preview(r), pick(r), revoke]
    rid = run(r, ORDER)
    assert len(r.paid) == 1
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM rendered_assets WHERE submitted=1").fetchone()
    assert r.app.status(ROOM, ALICE, rid)["state"] == "cancelled"
    assert not r.app.delivery.claim(ROOM, "desk")


@pytest.mark.parametrize("caption", ["一只会飞的猫，来啦！", "画好啦，看看这两只眼睛。", "小猫来啦"])
def test_selected_image_keeps_persona_and_pending_receipt(paid, caption):
    r = paid
    r.model.replies = [DRAW, ALLOW, preview(r), pick(r), caption]
    rid = run(r, ORDER)
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["pending", "pending"]
    assert deliver(r).text == caption
    assert deliver(r).kind == "image"
    assert len(r.paid) == 1


def test_paid_but_not_selected_keeps_the_missing_attachment_notice(paid):
    r = paid
    r.model.replies = [DRAW, ALLOW, preview(r), "我再选一下。", "图还没选好。"]
    run(r, ORDER)
    text = deliver(r).text
    assert text == "图还没选好。" and not r.app.delivery.claim(ROOM, "desk")
    assert not r.app.delivery.claim(ROOM, "desk") and len(r.paid) == 1


def test_settled_but_invalid_response_is_not_a_local_font_failure(paid):
    r = paid
    r.output = lambda request: ImageResult(request.request_id, "fixture", "image/png", b"bad")
    r.model.replies = [DRAW, "图片未通过校验，这次未发送。"]
    rid = run(r, ORDER)
    text = deliver(r).text
    assert "图片未通过校验" in text and "未发送" in text and "字体" not in text
    with r.app.store.read() as db:
        assert (
            db.execute(
                "SELECT safe_code FROM diagnostic_steps WHERE run=? AND tool='create_image'", (rid,)
            ).fetchone()[0]
            == "hosted_image_invalid"
        )
        assert tuple(
            db.execute("SELECT state,nano FROM model_usage WHERE stage='hosted_image'").fetchone()
        ) == ("settled", 100000)


def test_retry_after_image_outbox_rollback_reuses_original_charge_and_original_caption(paid, monkeypatch):
    import sqlite3

    from wechat_agent.v3.delivery import outbox as delivery

    r = paid
    r.model.replies = [DRAW, ALLOW, preview(r), pick(r), "毛茸茸的，像不像你家的？"]
    present = delivery.present

    def rollback(*args, **kwargs):
        present(*args, **kwargs)
        raise sqlite3.OperationalError("synthetic transaction rollback")

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "present", rollback)
        rid = run(r, ORDER)
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM outbox WHERE run=?", (rid,)).fetchone()
        assert not db.execute("SELECT 1 FROM rendered_assets WHERE submitted=1").fetchone()
    assert len(r.paid) == 1
    r.now[0] += 1000
    assert r.app.work_one() == rid
    assert deliver(r).text == "毛茸茸的，像不像你家的？"
    assert deliver(r).kind == "image"
    assert len(r.model.calls) == 5 and len(r.paid) == 1
    with r.app.store.read() as db:
        assert tuple(
            db.execute(
                "SELECT count(*),sum(nano) FROM model_usage WHERE stage='hosted_image' AND state='settled'"
            ).fetchone()
        ) == (1, 100000)
