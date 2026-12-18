import json
from pathlib import Path

import pytest

from evals.v3.desktop import evaluate
from evals.v3.replay import Script, TOPICS
from wechat_agent.v3.render import FONTS


@pytest.mark.skipif(not any(Path(p).is_file() for p in FONTS), reason="CJK font")
def test_cited_report_from_native_rows_through_http_and_image_receipt(tmp_path):
    pytest.importorskip("PIL.Image")
    model = Script()
    model.responses.extend([
        {"action": "report", "period": "previous_week", "format": "text", "focus": "tasks"},
        {"topics": [*TOPICS[:2], dict(TOPICS[2], kind="todo")], "quotes": [4, 17]},
        {"action": "render", "theme": "paper"},
    ])
    path = tmp_path / "demo.png"
    result = evaluate(model, png=path)
    assert model.stages == ["intent", "analysis", "intent"]
    assert all(result["checks"].values())
    assert result["calls"] == 3 and result["topics"] == 3 and result["messages"] == 18
    assert "导出" not in json.dumps(result, ensure_ascii=False)
    assert path.read_bytes().startswith(b"\x89PNG")
    with pytest.raises(FileExistsError):
        evaluate(model, png=path)


def test_perfect_delivery_cannot_mask_absent_analysis():
    model = Script()
    model.responses = [{"action": "report", "period": "previous_week"}, {}, {"action": "clarify"}]
    result = evaluate(model)
    assert not result["checks"]["topics"] and not result["checks"]["image_reply"]
