import json

import pytest

from .support import Model


def test_multimodal_evaluation_excludes_image_content_and_scores_native_followups():
    pytest.importorskip("PIL.Image")
    from evals.v3.vision import evaluate

    model = Model()
    model.replies = [{"action": "inspect"}, {"text": "蓝色正方形"},
                     {"action": "inspect", "ordinal": 10}, {"text": "红色圆形"}]
    result = evaluate(model)
    assert all(result["checks"].values()) and result["calls"] == 4
    raw = json.dumps(result, ensure_ascii=False)
    assert "红色" not in raw and "base64" not in raw and "提醒" not in raw
    assert sum("data:image" in str(c) for c in model.calls) == 2
    assert all("提醒" not in str(c["messages"]) for c in model.calls[:3])
    assert "提醒" in str(model.calls[-1]["messages"])
