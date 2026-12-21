"""No hub calls or model dependency. Simulate a local projection and test its SQLite lifetime."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from wechat_agent.v3.contracts import Message, Rejected
from wechat_agent.v3.recollection import indexing, semantic
from wechat_agent.v3.recollection.encoder import _load

from .support import ROOM
from .test_operator_commands import OTHER, PRIVATE
from .test_operator_commands import panel as panel  # noqa: PLC0414
from .test_recollection import add, ask


class Tiny:
    version = "synthetic-v1"
    dimension = 1

    def __init__(self):
        self.calls = []
        self.during = None
        self.fail = False
        self.queries = []

    def encode(self, values):
        self.calls.append(list(values))
        if self.during:
            self.during()
        return [b"x" if "采购" in value else b"n" for value in values]

    def scores(self, query, encoded):
        self.queries.append((query, len(encoded)))
        if self.fail:
            raise TimeoutError()
        return [0.73 if value == b"x" else 0.2 for value in encoded]


@pytest.fixture
def indexed(trial):
    r = trial
    r.app.history_encoder = Tiny()
    return r


def tick(r, batch=24):
    return indexing.advance(r.app.store, ROOM.key, r.app.history_encoder, batch=batch)


def size(r):
    with r.app.store.read() as db:
        return db.execute("SELECT count(*) FROM text_vectors WHERE s=?", (ROOM.key,)).fetchone()[0]


def test_no_index_without_local_service_per_scope_setting_and_archive_access(trial):
    r = trial
    add(r, "a", "采购清单")
    assert tick(r) == "unavailable"
    with pytest.raises(Rejected, match="service_unavailable"):
        r.app.set_history_index(ROOM, mode="all")
    r.app.history_encoder = Tiny()
    assert tick(r) == "off" and size(r) == 0
    r.app.set_skill(ROOM, "archive", enabled=False)
    with pytest.raises(Rejected, match="skill_disabled"):
        r.app.set_history_index(ROOM, mode="new")
    assert not r.app.history_encoder.calls


def test_only_redacted_non_requests_enter_batches_and_semantic_hits_are_leads(indexed):
    r = indexed
    add(r, "a", "采购已盖章，联系人 wxid_example_mock")
    add(r, "b", "同事聚餐")
    r.app.configure(OTHER, enabled=True)
    r.app.backfill(OTHER, [Message("outside", "bob", "跨群材料", r.now[0])])
    r.app.backfill(
        ROOM,
        [
            Message("req", "bob", "请求材料", r.now[0], True),
            Message("photo", "bob", "[图片]", r.now[0], kind="image"),
            Message("blank", "bob", "wxid_excluded_mock", r.now[0]),
        ],
    )
    r.app.set_history_index(ROOM, mode="all")
    assert tick(r) == "batch" and tick(r) == "idle" and size(r) == 2
    assert r.app.history_encoder.calls == [["采购已盖章，联系人 [已隐藏]", "同事聚餐"]]
    reply = ask(r, "买来的设备")
    assert reply["local_index"] == "ready" and reply["items"][0]["relation"] == "semantic_lead"
    assert "盖章" in reply["items"][0]["text"] and "example_mock" not in str(reply)
    assert "语义" in reply["use"] and r.app.history_encoder.queries == [("买来的设备", 2)]


def test_embedding_scope_is_narrowed_before_ranking(indexed):
    r = indexed
    add(r, "a", "采购目标", day=14)
    add(r, "b", "旁观发言", day=15, actor="bob", name="难忘")
    r.app.set_history_index(ROOM, mode="all")
    assert tick(r) == "batch"
    reply = ask(r, "买来的设备", start="2026-12-15", speaker="难忘")
    assert not reply["items"]
    assert r.app.history_encoder.queries == [("买来的设备", 1)]


def test_new_only_will_not_backfill_late_history_and_toggle_clears_index(indexed):
    r = indexed
    add(r, "old", "以前的采购")
    r.app.set_history_index(ROOM, mode="new")
    add(r, "later", "历史补录")
    r.app.receive(ROOM, Message("live", "bob", "新消息", r.now[0]))
    assert tick(r) == "batch" and size(r) == 1
    assert r.app.history_encoder.calls == [["新消息"]]
    r.app.set_history_index(ROOM, mode="all")
    assert size(r) == 0 and tick(r) == "batch" and size(r) == 3
    r.app.set_history_index(ROOM, mode="off")
    assert tick(r) == "off" and size(r) == 0
    assert "以前的采购" in str(ask(r, "以前的采购"))


@pytest.mark.parametrize("action", ["exclude", "group", "skill", "policy", "disable_then_restore"])
def test_inflight_projection_never_resurrects_withdrawn_data(indexed, action):
    r = indexed
    add(r, "a", "采购计划")
    r.app.set_history_index(ROOM, mode="all")

    def revoke():
        if action == "exclude":
            r.app.exclude(ROOM, "a")
        elif action == "group":
            r.app.configure(ROOM, enabled=False)
        elif action == "skill":
            r.app.set_skill(ROOM, "archive", enabled=False)
        else:
            r.app.set_history_index(ROOM, mode="off")
            if action == "disable_then_restore":
                r.app.set_history_index(ROOM, mode="all")

    r.app.history_encoder.during = revoke
    assert tick(r) == ("batch" if action == "exclude" else "changed")
    assert size(r) == 0


@pytest.mark.parametrize("action", ["exclude", "group", "skill", "policy"])
def test_successful_index_is_erased_at_withdrawal_and_not_revived_by_reopen(indexed, action):
    r = indexed
    add(r, "a", "已确认采购")
    r.app.set_history_index(ROOM, mode="all")
    assert tick(r) == "batch" and size(r) == 1
    if action == "group":
        r.app.configure(ROOM, enabled=False)
        r.app.configure(ROOM, enabled=True)
    elif action == "skill":
        r.app.set_skill(ROOM, "archive", enabled=False)
        r.app.set_skill(ROOM, "archive", enabled=True)
    elif action == "exclude":
        r.app.exclude(ROOM, "a")
    else:
        r.app.set_history_index(ROOM, mode="off")
    r.app = r.reopen()
    r.app.history_encoder = Tiny()
    assert size(r) == 0 and tick(r) in {"off", "idle"}


def test_resume_from_watermark_and_restart_when_encoder_version_changes(indexed):
    r = indexed
    add(r, "a", "采购清单")
    add(r, "b", "整理资料")
    r.app.set_history_index(ROOM, mode="all")
    assert tick(r, batch=1) == "batch" and size(r) == 1
    r.app = r.reopen()
    r.app.history_encoder = Tiny()
    assert tick(r, batch=1) == "batch" and tick(r) == "idle"
    assert r.app.history_encoder.calls == [["整理资料"]]
    r.app.history_encoder.version = "synthetic-v2"
    reply = ask(r, "买来的设备")
    assert not reply["items"] and reply["local_index"] == "unindexed"
    assert tick(r) == "batch" and size(r) == 2
    assert r.app.history_encoder.calls[-1] == ["采购清单", "整理资料"]


def test_low_disk_space_skips_encoding_and_writer_contention_defers_commit(indexed, monkeypatch):
    r = indexed
    add(r, "a", "采购说明")
    r.app.set_history_index(ROOM, mode="all")
    with monkeypatch.context() as m:
        m.setattr(indexing.shutil, "disk_usage", lambda *_: SimpleNamespace(free=1))
        assert tick(r) == "low_space" and not r.app.history_encoder.calls
    with r.app.store.write():
        assert tick(r) == "busy"
    assert size(r) == 0 and tick(r) == "batch" and size(r) == 1


def test_encoder_outage_keeps_keyword_results(indexed):
    r = indexed
    add(r, "a", "采购材料")
    r.app.set_history_index(ROOM, mode="all")
    assert tick(r) == "batch"
    r.app.history_encoder.fail = True
    reply = ask(r, "采购 发票")
    assert reply["local_index"] == "unavailable" and "采购材料" in str(reply)


def test_faint_or_repetitive_neighbors_do_not_vote_for_a_fact():
    assert not semantic._choose([(1, 0.54), (2, 0.53)], {1: "模糊", 2: "相近"})
    assert not semantic._choose([(1, 0.42), (2, 0.1)], {1: "模糊", 2: "相近"})
    assert semantic._choose([(1, 0.64), (2, 0.64)], {1: "复读", 2: "复读"}) == (1,)


def test_encoder_files_are_pinned_before_use(tmp_path):
    bad = tmp_path / "model_quantized.onnx"
    bad.write_bytes(b"not an encoder")
    with pytest.raises(ValueError, match="invalid_encoder"):
        _load(tmp_path, bad.name)


def test_owner_and_phone_use_the_same_per_room_controls(panel):
    r = panel
    assert "history_index" not in r.phone.show()["data"]["settings"]
    r.app.history_encoder = Tiny()
    add(r, "a", "采购说明")
    first = r.phone.show()
    assert first["data"]["settings"]["history_index"] == {"mode": "off"}
    r.phone.patch("settext", first["revision"], "history_index", {"mode": "all"})
    assert tick(r) == "batch"
    updated = r.mac.show()
    assert updated["revision"] != first["revision"]
    assert updated["data"]["services"]["history_index"] == {"available": True, "count": 1}
    assert updated["data"]["services"]["model"]["max_calls"] == 12
    assert r.mac.show(OTHER)["data"]["settings"]["history_index"] == {"mode": "off"}
    assert "history_index" not in r.mac.show(PRIVATE)["data"]["settings"]
    r.app.history_encoder = None
    r.mac.patch("stoptext", updated["revision"], "history_index", {"mode": "off"})
    assert size(r) == 0
