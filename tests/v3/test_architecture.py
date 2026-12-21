"""Prevent the native loop and individual tools from growing host-specific commit paths."""

import pytest

from scripts.v3_boundaries import audit, metrics, review, violations


def test_metrics_include_migrated_spans_but_distinguish_formatting_from_intent(tmp_path):
    (tmp_path / "read_projection.py").write_text("def albums():\n    pass\n\n# unrelated\n")
    (tmp_path / "burst.py").write_text("import re\nre.match('a', 'a')\nre.search('@', 'b')\n")
    assert metrics(tmp_path) == {"files": 2, "lines": 7, "orchestration": 2, "regex_total": 2, "admission": 1}


def test_v3_dependencies_and_commit_ownership():
    assert not list(audit())


@pytest.mark.parametrize(
    "module,snippet",
    [
        ("read_loop.py", "from . import jobs"),
        ("execution/tools.py", "from ..voice import available"),
        ("execution/steps.py", "if name == 'schedule':\n    handle()"),
        ("execution/task.py", "import wechat_agent.v3.public_tools"),
        ("execution/task.py", "from ..activity.view import previous"),
        ("activity/view.py", "from ..delivery import enqueue"),
        ("public_media.py", "review(frames)"),
        ("mcp/__init__.py", "turn.infer(image)"),
        ("sites/new.py", "model.chat(page)"),
        ("runner.py", "from .shares import summarize"),
        ("catalog.py", "from . import reply_claims"),
        ("service.py", "from . import progress"),
        ("failures.py", "MESSAGES = {}"),
        ("activity/lookup.py", "db.execute('UPDATE jobs SET state=?', values)"),
        ("runner.py", "view = loop.session.replies.basket"),
        ("workbench/tool.py", "from ..delivery import enqueue as push"),
        # Preserve the frozen invariant ID when testing the replacement host.
        pytest.param("catalog.py", "jobs.change(db, *args)", id="proposals.py-jobs.change(db, *args)"),
        ("read_assets.py", "db.execute('INSERT INTO outbox VALUES (?)', values)"),
    ],
)
def test_violations_are_identified(module, snippet):
    assert len(list(violations(module, snippet))) == 1


def test_line_count_is_an_advisory_for_logic_not_a_release_condition(tmp_path):
    (tmp_path / "large.py").write_text("x = 1\n" * 401)
    (tmp_path / "schema.py").write_text("DDL = '''\n" + "apple\n" * 401 + "'''\n")
    assert not list(audit(tmp_path))
    notes = list(review(tmp_path))
    assert len(notes) == 1 and "large.py" in notes[0]


@pytest.mark.parametrize(
    ("module", "snippet"),
    [
        ("workspace.py", "from .workbench.tool import Workbench"),
        ("egress.py", "from .public_tools import PublicTools"),
        ("read_assets.py", "from .recall_tool import Recall"),
        ("public_tools.py", "from .read_assets import Basket"),
        ("workbench/tool.py", "from ..public_tools import PublicTools"),
        ("catalog.py", "bench.comparison = public.comparison"),
        ("catalog.py", "basket.bind_sources(sources)"),
        ("workspace.py", "queue.enqueue(message)"),
    ],
)
def test_plugins_exchange_handles_without_combining_their_implementations(module, snippet):
    assert list(violations(module, snippet))
