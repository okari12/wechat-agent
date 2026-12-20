"""Second-pass relevance can retrieve a lead, never grant access or confirm a fact."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest

from wechat_agent.v3.contracts import Message
from wechat_agent.v3.recollection import encoder, reranker, semantic
from wechat_agent.v3.recollection.encoder import _load

from .support import ROOM
from .test_operator_commands import OTHER
from .test_operator_commands import panel as panel  # noqa: PLC0414
from .test_recollection import add, ask
from .test_semantic_history import Tiny, tick
from .test_semantic_history import indexed as indexed  # noqa: PLC0414


class Local:
    version = "pair-test"

    def __init__(self, result):
        self.pairs = []
        self.result = result

    def scores(self, query, texts):
        self.pairs.append((query, list(texts)))
        return self.result(texts)


def test_top_ten_unique_messages_only_and_not_the_first_stage_threshold():
    model = Local(lambda texts: [-9] * 9 + [5])
    rows = {i: ("复制" if i < 10 else f"目标{i}") for i in range(40)}
    ranked = [(i, 0.39 - i * 0.001) for i in rows]
    assert not semantic._choose(ranked, rows)
    chosen = semantic._choose(ranked, rows, scorer=model, query="口语改写", deadline=monotonic() + 1)
    assert chosen == (18,)
    assert model.pairs == [("口语改写", ["复制", *(f"目标{i}" for i in range(10, 19))])]


def test_same_group_actor_and_day_only_and_reply_keeps_weak_provenance(indexed):
    r = indexed
    add(r, "a", "采购单盖章，联系人 wxid_do_not_publish", day=14)
    add(r, "b", "同群他人的信息", actor="outside", name="乙", day=14)
    add(r, "c", "超出时间的材料", day=15)
    add(r, "d", "先撤回这条", day=14)
    add(r, "e", "木门需要更换", day=14)
    r.app.configure(OTHER, enabled=True)
    r.app.backfill(OTHER, [Message("other", "planning", "另一群材料", r.now[0], author="林禾")])
    r.app.set_history_index(ROOM, mode="all")
    assert tick(r) == "batch"
    r.app.exclude(ROOM, "d")
    fake = Local(lambda texts: [5 if "木门" in t else -8 for t in texts])
    r.app.history_encoder.reranker = fake
    reply = ask(r, "如何修理房间", speaker="林禾", start="2026-12-14", end="2026-12-14")
    [(query, texts)] = fake.pairs
    assert set(texts) == {"采购单盖章，联系人 [已隐藏]", "木门需要更换"}
    assert query == "如何修理房间"
    assert reply["items"][0]["text"] == "木门需要更换"
    assert reply["items"][0]["relation"] == "semantic_lead"
    assert "未命中完整查询" in reply["use"]


@pytest.mark.parametrize("action", ["off", "literal", "numbers", "short"])
def test_skip_scoring_when_inapplicable(indexed, action):
    r = indexed
    add(r, "a", "采购清单完成")
    r.app.history_encoder.reranker = Local(lambda texts: pytest.fail("unexpected scoring"))
    if action != "off":
        r.app.set_history_index(ROOM, mode="all")
        assert tick(r) == "batch"
    query = {"off": "已经买过的东西", "literal": "采购清单", "numbers": "采购第3批", "short": "到货"}[action]
    answer = ask(r, query)
    if action == "literal":
        assert answer["items"][0]["relation"] == "match"
    assert not r.app.history_encoder.reranker.pairs


@pytest.mark.parametrize(
    "failure", [TimeoutError(), OSError(), RuntimeError(), [], [True], ["1"], [float("nan")], [float("inf")]]
)
def test_unavailable_or_invalid_scorer_preserves_legacy_selection(failure):
    def predict(texts):
        if isinstance(failure, Exception):
            raise failure
        return failure

    fake = Local(predict)
    assert semantic._choose(
        [(5, 0.72)], {5: "正常"}, scorer=fake, query="换个说法", deadline=monotonic() + 1
    ) == (5,)
    assert len(fake.pairs) == 1


@pytest.mark.parametrize(
    "dense,pairs,expected",
    [
        ([0.60, 0.45], [-8, -9], ()),
        ([0.70], [-4], (1,)),
        ([0.35], [-4], ()),
        ([0.40, 0.39], [-4, -8], (1,)),
        ([0.40, 0.39], [-8, -4], ()),
        ([0.80, 0.38], [-9, -4], ()),
        ([0.80, 0.38], [-9, -2], (2,)),
        ([0.53, 0.51, 0.50], [-2, -1.2, -2.1], (2, 1)),
    ],
)
def test_score_requires_evidence_without_forcing_a_winner(dense, pairs, expected):
    rows = {i: str(i) for i in range(1, len(dense) + 1)}
    assert (
        semantic._choose(
            list(enumerate(dense, 1)),
            rows,
            scorer=Local(lambda _: pairs),
            query="口语查询",
            deadline=monotonic() + 1,
        )
        == expected
    )


def test_existing_deadline_and_file_pins(tmp_path):
    fake = Local(lambda x: pytest.fail("expired"))
    assert reranker.refine(fake, "换个说法", [(2, 0.7)], {2: "原文"}, deadline=0) is None
    with pytest.raises(ValueError, match="invalid_encoder"):
        _load(tmp_path, "model_quantized.onnx", reranker.FILES)
    (tmp_path / "tokenizer.json").write_bytes(b"not a trusted model")
    with pytest.raises(ValueError, match="invalid_encoder"):
        _load(tmp_path, "tokenizer.json", reranker.FILES)


def test_large_graph_uses_private_verified_bytes_only_during_load(tmp_path, monkeypatch):
    monkeypatch.setattr(encoder, "_INLINE_LIMIT", 1)
    source = tmp_path / "model_quantized.onnx"
    source.write_bytes(b"sample")
    files = {source.name: (6, sha256(b"sample").hexdigest())}
    with pytest.raises(RuntimeError, match="abort"), encoder._graph(tmp_path, files) as graph:
        source.write_bytes(b"change")
        assert Path(graph).read_bytes() == b"sample"
        raise RuntimeError("abort")
    assert not Path(graph).exists()
    with pytest.raises(ValueError, match="invalid_encoder"), encoder._graph(tmp_path, files):
        pytest.fail("a replaced graph must not be loaded")


def test_panel_reports_pair_scoring_only_when_available(panel):
    panel.app.history_encoder = Tiny()
    panel.app.history_encoder.reranker = SimpleNamespace(version="pair-test")
    for client in (panel.mac, panel.phone):
        view = client.show()["data"]
        assert view["services"]["history_index"]["reranker"] is True
        assert view["settings"]["history_index"]["mode"] == "off"


def test_fresh_corpus_has_unseen_positive_and_absent_questions():
    from evals.v3.journeys.recall_benchmark import evaluate

    report = evaluate(fresh=True)
    assert all(x["n"] == 36 for x in report["lexical"]["measures"].values())
    with pytest.raises(ValueError, match="select_one_corpus"):
        evaluate(fresh=True, holdout=True)
