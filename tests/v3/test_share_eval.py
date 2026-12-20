import json

from .native_support import FETCH
from .support import Model
from .test_shares import ALLOW, OK


def test_share_evaluation_scores_distinct_denials_without_returning_body_or_url():
    from evals.v3.shares import evaluate
    model = Model()
    model.replies = [FETCH, ALLOW, OK["text"]]
    result = evaluate(model)
    assert all(result["checks"].values())
    assert result["calls"] == 3
    assert "减少了等待时间" not in str(result) and "http" not in json.dumps(result)
