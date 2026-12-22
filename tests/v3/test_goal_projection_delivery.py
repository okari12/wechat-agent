"""The same fallback packet may follow very different device or asset checks."""

from types import SimpleNamespace

import pytest

from wechat_agent.v3.activity import diagnostics, projection
from wechat_agent.v3.contracts import encode
from wechat_agent.v3.delivery import devices
from wechat_agent.v3.delivery.gateway import _Channel

from .native_support import run
from .support import ROOM, deliver
from .test_compound_tasks import SCHEDULE, SECOND
from .test_compound_tasks import combined as combined  # noqa: PLC0414
from .test_diagnostics import followup
from .test_goal_projection_commit import private
from .test_read_assets import MEDIA, approved, load
from .test_read_assets import gallery as gallery  # noqa: PLC0414


@pytest.mark.parametrize(
    "cause,phrase",
    [
        ("asset_unavailable", "媒体文件缺失"),
        ("format_unsupported", "不支持这种发送格式"),
        ("device_unverified", "尚未通过"),
        ("proof_unsupported", "无法提供"),
        ("original_proof_mismatch", "未通过，本次未提交"),
    ],
)
def test_device_evidence_is_explained_privately(combined, cause, phrase):
    r = combined
    load(r, 2)
    r.model.replies.extend([approved(r, (1, 0), layout="bundle"), SCHEDULE, "行星周五可见。"])
    rid = run(r, MEDIA + SECOND)
    deliver(r)
    server = SimpleNamespace(app=r.app, scope=ROOM, device="desk", binding="", account=None, decoders=None)
    channel = _Channel(server, "", "", "/v3/outbox/claim")
    lease = devices.heartbeat(
        r.app,
        ROOM,
        "desk",
        dict(protocol=3, instance="a" * 32, read="ok", desktop="ready", **dict.fromkeys(devices.COUNTERS, 0)),
    )["lease"]
    if cause != "device_unverified":
        r.app.verified_original_devices = {(ROOM.key, "desk", "forward_bundle")}
    with r.app.store.read() as db:
        original, checksum = db.execute(
            "SELECT original,sha FROM artifacts WHERE run=? LIMIT 1", (rid,)
        ).fetchone()
    if cause == "asset_unavailable":
        (r.app.store.root / original).unlink()
    formats = [] if cause == "format_unsupported" else ["forward_bundle"]
    packet = channel._claim(True, lease, formats, cause != "proof_unsupported")["packet"]
    if cause == "original_proof_mismatch":
        assert packet["kind"] == "forward_bundle"
        assert not r.app.delivery.begin(
            ROOM,
            "desk",
            packet["attempt"],
            lease=lease,
            originals={},
            verified=r.app.verified_original_devices,
        )
    else:
        assert packet["kind"] == "text"
        assert r.app.delivery.begin(ROOM, "desk", packet["attempt"], lease=lease)
        r.app.delivery.receipt(ROOM, "desk", packet["attempt"], "confirmed")
    info = private(r, rid)
    assert diagnostics.reasons(info)[0] == cause
    answer = projection.explain(followup(r)["last_activity"])
    assert phrase in answer
    assert all(
        value not in answer + encode(info) for value in (original, checksum, lease, rid, "private=", "desk")
    )
    if cause == "asset_unavailable":
        assert "设备" not in answer and "原件未发送" in answer


def test_generated_answer_does_not_claim_lookup_or_verification():
    from wechat_agent.v3.activity import projection

    data = {
        "action": "新建日程",
        "execution": "已完成",
        "goals": [
            {"kind": kind, "result": "completed", "safe_code": "ok", "receipt": "微信已确认"}
            for kind in ("answer", "schedule")
        ],
    }
    text = projection.explain(data)
    assert "回答已生成" in text and "已创建提醒" in text
    assert "查阅" not in text and "已核实" not in text


def test_default_bundle_fallback_does_not_guess_the_reason(gallery):
    r = gallery
    load(r, 2)
    r.model.replies.extend([approved(r, (0, 1), layout="bundle"), "附件已选好"])
    rid = run(r, MEDIA)
    deliver(r)
    bundle = r.app.delivery.claim(ROOM, "desk")
    text = r.app.delivery.downgrade(ROOM, "desk", bundle.attempt, str)
    assert r.app.delivery.begin(ROOM, "desk", text.attempt)
    r.app.delivery.receipt(ROOM, "desk", text.attempt, "confirmed")
    assert "forward_bundle_fallback" in diagnostics.reasons(private(r, rid))
    answer = projection.explain(followup(r)["last_activity"])
    assert "文字" in answer and "不支持" not in answer and "缺失" not in answer
