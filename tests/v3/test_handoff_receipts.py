"""O02. Rehearse a switch across live local HTTP leases with a simulated desktop."""

from contextlib import contextmanager

import httpx
import pytest

from adapters.windows_wechat.v3.desktop import Desktop
from adapters.windows_wechat.v3.messages import source_key
from evals.v3.desktop_fixture import Window
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Device

from .http_support import running_gateway
from .test_handoff import OLD, ROOM, SEC, T, rows
from .test_handoff import legacy as legacy  # noqa: PLC0414 - shared pytest fixture
from .test_handoff_device import Reader, native
from .test_handoff_jobs import add_job
from .test_handoff_return import freeze, returned, switched
from .test_video import movies as movies  # noqa: PLC0414 - shared pytest fixture


def ready(dev):
    return dev.heartbeat(read="ok", desktop="ready", rejected=0)


@contextmanager
def disconnected(legacy, *, confirmed=True, lost="request"):
    old, source = legacy
    with source.transaction() as db:
        add_job(db, "到点了")
    root = old.parent / "desk"
    chat = Reader()
    window = Window(chat)

    def on_send(msg):
        if confirmed:
            chat.rows.append(dict(native(msg["content"], 4, 281), sender_username=ROOM.account, create_time=SEC + 60))

    window.on_sent = on_send
    desktop = Desktop(
        chat, window, ROOM, chat.name, active=lambda _: True, gate=lambda: None, settle=lambda: None, timeout=0
    )
    with switched(legacy) as (app, now), running_gateway(app, register=False) as http:
        now[0] = T + 60_000
        assert app.register_due() == 1 and app.register_due() == 0
        with Device(root, http, ROOM, "desk") as first, Device(root, http, ROOM, "desk") as second:
            ready(first)
            with pytest.raises(httpx.HTTPStatusError) as ex:
                ready(second)
            assert ex.value.response.json()["error"] == "device_busy"
            post = first.post

            def interrupt(path, data):
                if path == "outbox/receipt":
                    if lost == "response":
                        post(path, data)
                    raise httpx.ReadTimeout("no receipt")
                return post(path, data)

            first.post = interrupt
            with pytest.raises(httpx.ReadTimeout):
                first.poll(desktop.ready, desktop.submit)
            assert window.count == first.counters()["receipts"] == 1
            now[0] += 65000
            ready(second)
            with pytest.raises(httpx.HTTPStatusError) as ex:
                post("outbox/claim", {"ready": True})
            assert ex.value.response.json()["error"] == "stale_device"
            yield app, second, chat, desktop, window


@pytest.mark.parametrize("lost", ["request", "response"])
def test_old_and_new_sender_do_not_overlap_and_late_confirmation_is_accounted_once(legacy, lost):
    old, _ = legacy
    with disconnected(legacy, lost=lost) as (app, second, _chat, desktop, window):
        previous = freeze(app, "before-receipt")
        assert second.poll(desktop.ready, desktop.submit) is None
        assert second.poll(desktop.ready, desktop.submit) is None
        assert not second.counters()["receipts"] and second.resolve(source_key("281"))
        assert window.count == 1 and app.register_due() == 0
        snapshot = freeze(app)
    with returned(old, previous, "stopped") as (_, counts):
        assert counts["uncertain"] == int(lost == "request")
    with returned(old, snapshot) as (db, counts):
        assert (counts["confirmed"], counts["uncertain"]) == (1, 0)
        assert rows(db, "SELECT COUNT(*) FROM handoff_attempts") == [(1,)]
        assert rows(db, "SELECT occurrence FROM handoff_deliveries WHERE scope_id=?", (OLD,)) == [(T + 60000,)]
        assert rows(db, "SELECT result FROM handoff_receipts") == [("confirmed",)]
        assert rows(db, "SELECT status,trigger_at FROM reminders") == [("paused", SEC + 86460)]


def test_no_native_evidence_no_second_submission_after_restart_or_return(legacy):
    with disconnected(legacy, confirmed=False) as (app, second, _chat, desktop, window):
        assert second.poll(desktop.ready, desktop.submit) is None
        assert window.count == 1
        snapshot = freeze(app)
    with returned(legacy[0], snapshot) as (db, counts):
        assert (counts["confirmed"], counts["uncertain"]) == (0, 1)
        assert rows(db, "SELECT result FROM handoff_receipts") == [("uncertain",)]


@pytest.mark.parametrize("confirmed", [True, False])
def test_drained_journal_matches_frozen_attempt_and_original_message(legacy, confirmed):
    from wechat_agent.v3.handoff.device_receipts import audit

    with disconnected(legacy, confirmed=confirmed) as (app, second, chat, _desktop, window):
        snap, seal = freeze(app, "not-finished")
        with pytest.raises(Rejected, match="device_not_drained"):
            audit(snap, second, chat, expected=seal)
        second.reconcile()
        snap, seal = freeze(app)
        result = audit(snap, second, chat, expected=seal)
        assert result == {"seal": seal, "confirmed": int(confirmed), "uncertain": int(not confirmed)}
        assert window.count == 1


@pytest.mark.parametrize(
    "fault",
    [
        "other_sender",
        "wrong_payload",
        "not_text",
        "duplicate",
        "missing_mapping",
        "bad_attempt",
        "stale",
        "wrong_device",
        "wrong_account",
    ],
)
def test_server_status_alone_is_not_device_evidence(legacy, fault):
    from wechat_agent.v3.handoff.device_receipts import audit

    with disconnected(legacy) as (app, second, chat, _desktop, window):
        previous = freeze(app, "previous")
        second.reconcile()
        snap, seal = freeze(app)
        if fault == "other_sender":
            chat.rows[-1]["sender_username"] = "bob"
        elif fault == "wrong_payload":
            chat.rows[-1]["content"] = "不同的提醒"
        elif fault == "not_text":
            chat.rows[-1]["type"] = "图片"
        elif fault == "duplicate":
            chat.rows.append(dict(chat.rows[-1]))
        elif fault == "missing_mapping":
            second.db.execute("DELETE FROM reply_links")
        elif fault == "bad_attempt":
            second.db.execute("UPDATE submissions SET attempt='other'")
        elif fault == "stale":
            snap, seal = previous
        elif fault == "wrong_device":
            second.device = "unrelated"
        elif fault == "wrong_account":
            chat.account = "other"
        with pytest.raises(Rejected):
            audit(snap, second, chat, expected=seal)
        assert window.count == 1


@pytest.mark.parametrize("kind,match", [("image", "图片"), ("voice", "语音"), ("video", "视频")])
def test_offline_native_audit_checks_the_sealed_asset_and_its_in_chat_type(rig, tmp_path, request, kind, match):
    from shutil import copyfile

    from wechat_agent.v3.delivery.device import Confirmation
    from wechat_agent.v3.handoff.device_receipts import audit
    from wechat_agent.v3.workspace import assets

    from .support import MONTH, ask
    from .test_media import picture
    from .test_speech import wav

    root = rig.app.store.root
    if kind == "voice":
        name = assets.render_voice(root, wav(), 30)
    elif kind == "video":
        directory = root / "encode"
        directory.mkdir()
        name = assets.publish_video(root, copyfile(request.getfixturevalue("movies")[0], directory / "clip.mp4"))
    else:
        name = assets.render_share(root, picture())
    run = ask(rig, "packet", "每个月4号提醒发月报", MONTH)
    with rig.app.store.write() as db:
        assert (
            db.execute("UPDATE outbox SET kind=?,asset=? WHERE s=? AND run=?", (kind, name, ROOM.key, run)).rowcount
            == 1
        )
    chat = Reader()
    token = source_key("281")
    chat.rows.append(native("", 4, 281, type=match, sender_username=ROOM.account))
    with running_gateway(rig.app, register=False) as http, Device(tmp_path / "journal", http, ROOM, "desk") as device:
        ready(device)
        assert device.poll(lambda: True, lambda packet: Confirmation(token), formats=("voice", "video")) == "confirmed"
        snap, seal = freeze(rig.app, "with-" + kind)
        assert audit(snap, device, chat, expected=seal)["confirmed"] == 1
        if kind == "voice":
            chat.rows[0]["content"] = '<msg voicelength="16000"/>'
            with pytest.raises(Rejected):
                audit(snap, device, chat, expected=seal)
            chat.rows[0]["content"] = ""
        chat.rows[0]["type"] = "文件/链接/卡片"
        with pytest.raises(Rejected):
            audit(snap, device, chat, expected=seal)
        chat.rows[0]["type"] = match
        (root / name).unlink()
        broken, seal = freeze(rig.app, "missing-" + kind)
        with pytest.raises(Rejected, match="missing_receipt_asset"):
            audit(broken, device, chat, expected=seal)
