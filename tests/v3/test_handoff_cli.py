import json

import pytest

from .test_handoff import OLD, ROOM
from .test_handoff import legacy as legacy  # noqa: PLC0414 - shared pytest fixture
from .test_handoff_jobs import seed_deliveries


def test_offline_commands_only_print_aggregate_receipts_and_check_independent_seals(legacy, capsys):
    from wechat_agent.v3.handoff.__main__ import main

    old, source = legacy
    seed_deliveries(source)
    bindings = old.parent / "binding.json"
    bindings.write_text(
        json.dumps(
            {
                "scopes": [dict(vars(ROOM), quotes=[{"number": 1, "source": "b"}])],
                "personas": {"demo": {"name": "示例", "style": "简洁", "voice": "approved"}},
            }
        )
    )
    snap, output = old.parent / "inspection", old.parent / "v2-review"
    assert main(["prepare", str(old), str(snap), "--bindings", str(bindings)]) == 0
    data = capsys.readouterr().out
    assert not any(value in data for value in ("示例", "喜欢", "alice", OLD, str(bindings)))
    prepared = json.loads(data)
    assert prepared["scopes"] == 1 and prepared["uncertain"] == 3
    assert main(["reconcile", str(old), str(snap), str(output), "--expected", prepared["seal"]]) == 0
    returned = json.loads(capsys.readouterr().out)
    assert returned["confirmed"] == 1 and returned["uncertain"] == 3
    assert main(["verify-return", str(output), "--expected", returned["seal"]]) == 0
    assert json.loads(capsys.readouterr().out) == {"scopes": 1, "parent": prepared["seal"], "seal": returned["seal"]}
    assert main(["verify-return", str(output), "--expected", "0" * 64]) == 1
    data = capsys.readouterr()
    assert "return_mismatch" in data.err and str(output) not in data.err


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"scopes": []},
        {"scopes": [{"account": "alice", "other": "x"}]},
        {"scopes": [dict(vars(ROOM), quotes=[{"number": True, "source": "a"}])]},
        {"scopes": [vars(ROOM)], "personas": {"demo": None}},
        {"scopes": [vars(ROOM)], "mistyped": False},
    ],
)
def test_invalid_binding_data_cannot_leak_into_a_receipt(legacy, capsys, config):
    from wechat_agent.v3.handoff.__main__ import main

    old, _ = legacy
    bindings = old.parent / "binding.json"
    bindings.write_text(json.dumps(config))
    target = old.parent / "result"
    assert main(["prepare", str(old), str(target), "--bindings", str(bindings)]) == 1
    err = capsys.readouterr().err
    assert "invalid_binding" in err and "alice" not in err and str(bindings) not in err
    assert not target.exists()
