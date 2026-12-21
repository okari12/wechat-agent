import json

from .native_support import FETCH
from .support import Model
from .test_shares import OK


def test_share_evaluation_scores_distinct_denials_without_returning_body_or_url():
    from evals.v3.shares import evaluate
    model = Model()
    model.replies = [FETCH, OK["text"], "这页得先登录，我看不到正文。"]
    result = evaluate(model)
    assert all(result["checks"].values())
    assert result["calls"] == 3  # One manual read and answer, one direct auto reply, no review request.
    assert len(model.calls) == 3 and "login_required" in str(model.calls[-1])
    assert "减少了等待时间" not in str(result) and "http" not in json.dumps(result)
