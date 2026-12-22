import json
from copy import copy
from pathlib import Path

import pytest

from evals.v3 import desktop
from evals.v3.desktop import evaluate
from evals.v3.replay import TOPICS, Script
from wechat_agent.v3.reporting.render import FONTS

from .support import Application, bind


def service_inputs(monkeypatch, module, select):
    """Pin synthetic evaluator orders without promoting arbitrary model text to a command."""
    class Fixture(Application):
        def receive(self, scope, message, *, guard=None):
            if message.addressed or message.reply_to:
                args = select(self, scope, message)
                if args:
                    bind(self, scope, message.actor, message.key, args)
                    intake = copy(self)
                    intake.native_read = None
                    return Application.receive(intake, scope, message, guard=guard)
            return super().receive(scope, message, guard=guard)

    monkeypatch.setattr(module, "Application", Fixture)


@pytest.mark.skipif(not any(Path(p).is_file() for p in FONTS), reason="CJK font")
def test_cited_report_from_native_rows_through_http_and_image_receipt(tmp_path, monkeypatch):
    pytest.importorskip("PIL.Image")
    model = Script()
    orders = iter(
        [
            {"action": "report", "period": "previous_week", "format": "text", "focus": "tasks"},
            {"action": "render", "theme": "paper"},
        ]
    )
    service_inputs(monkeypatch, desktop, lambda app, scope, message: next(orders))
    model.responses = [{"topics": [*TOPICS[:2], dict(TOPICS[2], kind="todo")], "quotes": [4, 17]}]
    path = tmp_path / "demo.png"
    result = evaluate(model, png=path)
    assert model.stages == ["analysis"]
    assert all(result["checks"].values())
    assert result["calls"] == 1 and result["topics"] == 3 and result["messages"] == 18
    assert "导出" not in json.dumps(result, ensure_ascii=False)
    assert path.read_bytes().startswith(b"\x89PNG")
    with pytest.raises(FileExistsError):
        evaluate(model, png=path)


def test_perfect_delivery_cannot_mask_absent_analysis():
    model = Script()
    model.responses = [{"action": "report", "period": "previous_week"}, {}, {"action": "clarify"}]
    result = evaluate(model)
    assert not result["checks"]["topics"] and not result["checks"]["image_reply"]
