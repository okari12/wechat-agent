"""Platform callbacks are simulated. The server, client, journal and HTTP are real."""
import sqlite3

import httpx
import pytest

from evals.v3.scenarios import MONTHLY
from wechat_agent.v3.contracts import Message, Scope
from wechat_agent.v3.device import Device

from .http_support import event, running_gateway
from .support import ALICE, MONTH, ROOM, ask


def test_inbound_response_lost_reopens_without_duplicate_run(rig, tmp_path):
    directory = tmp_path / "device"
    with running_gateway(rig.app) as http:
        device = Device(directory, http, ROOM, "desk")
        device.stage(Message(**event(rig)))
        real = device.post

        def drop_response(path, data):
            real(path, data)
            raise httpx.ReadTimeout("lost response")

        device.post = drop_response
        with pytest.raises(httpx.ReadTimeout):
            device.upload()
        device.close()
        with Device(directory, http, ROOM, "desk") as recovered:
            assert recovered.upload() == 1
            assert recovered.upload() == 0
            with sqlite3.connect(recovered.path) as db:
                assert db.execute("SELECT count(*) FROM uploads").fetchone()[0] == 0
        rig.model.replies.append(MONTH)
        assert rig.app.work_one()
        assert rig.app.work_one() is None
        assert len(rig.app.jobs(ROOM, ALICE)) == 1


def test_receipt_lost_only_retries_the_receipt(rig, tmp_path):
    directory = tmp_path / "device"
    run = ask(rig, "m", MONTHLY, MONTH)
    sent = []

    def confirmed(payload):
        sent.append(payload)
        return True

    with running_gateway(rig.app) as http:
        with Device(directory, http, ROOM, "desk") as device:
            real = device.post

            def fail(path, data):
                if path.endswith("receipt"):
                    raise httpx.ConnectError("offline")
                return real(path, data)

            device.post = fail
            with pytest.raises(httpx.ConnectError):
                device.poll(lambda: True, confirmed)
        assert len(sent) == 1 and "发月报" in sent[0].text
        with Device(directory, http, ROOM, "desk") as device:
            assert device.poll(lambda: False, confirmed) is None
            assert device.poll(lambda: True, confirmed) is None
        assert len(sent) == 1
        assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["confirmed"]


def test_platform_interruption_and_ambiguous_result_are_not_replayed(rig, tmp_path):
    class DesktopExit(BaseException):
        pass

    def crash(payload):
        raise DesktopExit()

    run = ask(rig, "m", MONTHLY, MONTH)
    with running_gateway(rig.app) as http:
        with Device(tmp_path / "desktop", http, ROOM, "desk") as device:
            with pytest.raises(DesktopExit):
                device.poll(lambda: True, crash)
        with Device(tmp_path / "desktop", http, ROOM, "desk") as recovered:
            assert recovered.poll(lambda: True, crash) is None
        assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["uncertain"]


def test_wrong_binding_is_rejected_before_ingest_or_claim(rig, tmp_path):
    with running_gateway(rig.app) as http:
        with Device(tmp_path / "desktop", http, Scope("account", "group", "other"), "desk") as device:
            device.stage(Message(**event(rig)))
            for fn in (device.upload, lambda: device.poll(lambda: True, lambda p: True)):
                with pytest.raises(httpx.HTTPStatusError) as err:
                    fn()
                assert err.value.response.status_code == 409
    with rig.app.store.read() as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 0


def test_device_no_longer_ready_during_preflight(rig, tmp_path):
    run = ask(rig, "m", MONTHLY, MONTH)
    readiness = iter([True, False])
    with running_gateway(rig.app) as http:
        with Device(tmp_path / "desktop", http, ROOM, "desk") as device:
            assert device.poll(lambda: next(readiness), lambda p: pytest.fail("sent offline")) == "pending"
            rig.now[0] += 1200
            assert device.poll(lambda: True, lambda p: True) == "confirmed"
    assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["confirmed"]


def test_server_requires_authenticated_scope_even_for_claim(rig):
    with running_gateway(rig.app) as http:
        http.headers.pop("X-V3-Binding", None)
        assert http.post("outbox/claim", json={"ready": True}).status_code == 409


def test_conflicting_message_does_not_block_following_events(rig, tmp_path):
    rig.app.receive(ROOM, Message("one", ALICE, "早先收到的事件", rig.now[0]))
    with running_gateway(rig.app) as http:
        with Device(tmp_path / "desktop", http, ROOM, "desk") as device:
            device.stage(Message("one", ALICE, "有冲突的重投", rig.now[0]))
            device.stage(Message("two", ALICE, MONTHLY, rig.now[0], True))
            assert device.upload() == 1
            assert device.blocked() == {"source_conflict": 1}
            assert device.upload() == 0
    rig.model.replies.append(MONTH)
    assert rig.app.work_one()
    assert len(rig.app.jobs(ROOM, ALICE)) == 1


def test_manual_report_flows_through_device_to_verified_png(rig, tmp_path):
    from pathlib import Path
    from wechat_agent.v3.render import FONTS
    from wechat_agent.v3.calendar import stamp
    from evals.v3.scenarios import MONDAY
    pytest.importorskip("PIL.Image")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    received = []

    def confirmed(payload):
        received.append(payload)
        return True

    with running_gateway(rig.app) as http:
        with Device(tmp_path / "desktop", http, ROOM, "desk") as device:
            device.stage(Message("one", "author", "校对完成", stamp(MONDAY)))
            device.stage(Message("two", ALICE, "总结上周做长图", rig.now[0], True))
            assert device.upload() == 2
            rig.model.replies.extend([{"action": "report", "period": "previous_week", "format": "image"}, {}])
            run = rig.app.work_one()
            assert device.poll(lambda: True, confirmed) == "confirmed"
            assert device.poll(lambda: True, confirmed) is None
    image, = received
    assert image.scope == ROOM and not image.text and image.png.startswith(b"\x89PNG")
    assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["confirmed"]


def test_confirmed_native_reply_mapping_is_persistent_and_account_bound(rig, tmp_path):
    from wechat_agent.v3.device import Confirmation
    run = ask(rig, "m", MONTHLY, MONTH)
    journal = tmp_path / "desktop"
    with running_gateway(rig.app) as http:
        with Device(journal, http, ROOM, "desk") as device:
            observed = []

            def submit(packet):
                observed.append(packet.item)
                return Confirmation("source-1")

            assert device.poll(lambda: True, submit) == "confirmed"
            assert rig.app.status(ROOM, ALICE, run)["delivery"] == ["confirmed"]
        with Device(journal, http, ROOM, "desk") as restarted:
            assert restarted.resolve("source-1") == observed[0]
            assert not restarted.resolve("missing")
        with Device(journal, http, Scope("other", ROOM.kind, ROOM.peer), "desk") as other:
            assert not other.resolve("source-1")


def test_one_native_message_cannot_confirm_two_outbound_items(rig, tmp_path):
    from wechat_agent.v3.device import Confirmation
    ask(rig, "m", MONTHLY, MONTH)
    ask(rig, "other", "列表", {"action": "list"})
    with running_gateway(rig.app) as http, Device(tmp_path / "desktop", http, ROOM, "desk") as device:
        assert device.poll(lambda: True, lambda _: Confirmation("native")) == "confirmed"
        assert device.poll(lambda: True, lambda _: Confirmation("native")) == "uncertain"
