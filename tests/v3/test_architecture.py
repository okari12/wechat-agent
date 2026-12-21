"""Prevent the native loop and individual tools from growing host-specific commit paths."""

import pytest

from scripts.v3_boundaries import audit, client_imports, metrics, review, violations


def test_metrics_include_migrated_spans_but_distinguish_formatting_from_intent(tmp_path):
    (tmp_path / "context").mkdir()
    (tmp_path / "intake").mkdir()
    (tmp_path / "context/projection.py").write_text("def albums():\n    pass\n\n# unrelated\n")
    (tmp_path / "intake/burst.py").write_text("import re\nre.match('a', 'a')\nre.search('@', 'b')\n")
    assert metrics(tmp_path) == {"root_files": 0, "files": 2, "lines": 7, "orchestration": 2, "regex_total": 2, "admission": 1}


def test_v3_dependencies_and_commit_ownership():
    assert not list(audit())


@pytest.mark.parametrize(
    "module,snippet",
    [
        ("execution/loop.py", "from ..scheduling import jobs"),
        ("execution/tools.py", "from ..media.voice import available"),
        ("execution/steps.py", "if name == 'schedule':\n    handle()"),
        ("execution/task.py", "import wechat_agent.v3.web.tools as tools"),
        ("execution/task.py", "from ..activity.view import previous"),
        ("activity/view.py", "from ..delivery.outbox import enqueue"),
        ("web/media.py", "review(frames)"),
        ("mcp/__init__.py", "turn.infer(image)"),
        ("sites/new.py", "model.chat(page)"),
        ("runner.py", "from .shares import summarize"),
        ("host/catalog.py", "from ..web import reply_claims"),
        ("service.py", "from . import progress"),
        ("host/failures.py", "MESSAGES = {}"),
        ("activity/lookup.py", "db.execute('UPDATE jobs SET state=?', values)"),
        ("runner.py", "view = loop.session.replies.basket"),
        ("workbench/tool.py", "from ..delivery.outbox import enqueue as push"),
        ("host/catalog.py", "jobs.change(db, *args)"),
        ("execution/loop.py", "from adapters.windows_wechat.v3 import desktop"),
        ("web/reader.py", "from ..delivery import outbox as queue"),
        ("notices/tool.py", "from ..illustration import tool"),
        ("workspace/selection.py", "db.execute('INSERT INTO outbox VALUES (?)', values)"),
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
        ("workspace/session.py", "from ..workbench.tool import Workbench"),
        ("policy/egress.py", "from ..web.tools import PublicTools"),
        ("workspace/selection.py", "from ..recollection.recall import Recall"),
        ("web/tools.py", "from ..workspace.selection import Basket"),
        ("workbench/tool.py", "from ..web.tools import PublicTools"),
        ("host/catalog.py", "bench.comparison = public.comparison"),
        ("host/catalog.py", "basket.bind_sources(sources)"),
        ("workspace/session.py", "queue.enqueue(message)"),
    ],
)
def test_plugins_exchange_handles_without_combining_their_implementations(module, snippet):
    assert list(violations(module, snippet))


def test_import_graph_rejects_missing_modules_and_eager_cycles_only(tmp_path):
    package = tmp_path / "context"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "a.py").write_text("from . import b as helper")
    b = package / "b.py"
    b.write_text("from wechat_agent.v3.context.a import thing")
    assert "成环" in next(audit(tmp_path))
    b.write_text("def f():\n    from . import a")
    assert not list(audit(tmp_path))
    b.write_text("from ..storage import trace")
    assert "storage" in next(audit(tmp_path))


def test_client_modules_cover_embedded_child_programs():
    client = 'from wechat_agent.v3.web import reader\nchild = """\nfrom wechat_agent.v3 import stale_path\n"""'
    [(line, issue)] = client_imports(client, {"web"})
    assert line == 3 and "stale_path" in issue
