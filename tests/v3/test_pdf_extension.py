"""Contract for adding one document operation without a new loop, selection, or delivery branch."""
import ast
from io import BytesIO
from pathlib import Path

import pytest

from wechat_agent.v3.app import Scope
from wechat_agent.v3.documents import library
from wechat_agent.v3.host import catalog
from wechat_agent.v3.plugins.pdf_page import Page
from wechat_agent.v3.workspace import assets

from .file_support import GRANTS, info, ingest, pdf, ready
from .native_support import attachment_choices, names, result, run, tools
from .support import ALICE, ROOM, deliver

pytest.importorskip("pydantic_monty")
pytest.importorskip("pypdf")
pytest.importorskip("pypdfium2")


def page(r, n=2, key="render"):
    return tools((key,"render_page",{"asset_id":info(r)[0]["asset_id"],"page":n}))


def test_plugin_contract_guards_against_pdf_dispatch_in_core():
    root = Path(catalog.__file__).resolve().parents[1]
    assert Page in catalog.FILE_PLUGINS
    for name in ("execution/loop", "runner", "workspace/session", "host/catalog", "delivery/outbox",
                 "web/passages", "workspace/selection", "workbench/tool", "workbench/files",
                 "workbench/container", "host/task_goals", "delivery/device", "delivery/gateway",
                 "execution/steps"):
        tree = ast.parse((root / (name + ".py")).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value,str):
                # A capability description may list installed libraries (e.g. pypdf).
                assert "render_page" not in node.value and node.value.lower() not in {"pdf", ".pdf", "application/pdf"}
            if isinstance(node, (ast.If, ast.IfExp, ast.Match, ast.comprehension, ast.Compare, ast.Import, ast.ImportFrom)):
                assert "pdf" not in ast.unparse(node).lower()


def test_unregistering_removes_export_and_preserves_read_access(trial,monkeypatch):
    r = ready(trial)
    monkeypatch.setattr(catalog,"FILE_PLUGINS",())
    ingest(r, ("pdf",pdf()))
    r.model.replies = [lambda:tools(("read","web_fetch",{"target":info(r)[0]["asset_id"],"range":[1,2]})), "第二页"]
    run(r, "阅读第二页", reply_to="material")
    assert result(r.model.calls[1],"read")["data"]["text"].strip() == "Page 2"
    assert all("render_page" not in names(c) for c in r.model.calls)


def test_page_pixels_require_preview_then_exactly_one_image(trial):
    from PIL import Image

    r = ready(trial)
    ingest(r, ("pdf",pdf()))
    asset = {}

    def preview():
        call = r.model.calls[-1]
        assert not attachment_choices(call)
        asset["id"] = result(call,"render")["asset_ids"][0]
        assert asset["id"] != info(r)[0]["asset_id"]
        return tools(("preview","web_fetch",{"target":asset["id"]}))

    def select():
        call = r.model.calls[-1]
        assert attachment_choices(call) == [asset["id"]]
        assert call["messages"][-1]["content"][-1]["type"] == "image_url"
        return tools(("chosen","attach",{"asset_ids":[asset["id"]]}))

    r.model.replies = [lambda:page(r), preview, select, ""]
    rid = run(r,"把第2页导成图，只发图",reply_to="material")
    packet = deliver(r)
    assert packet.kind == "image", r.app.status(ROOM,ALICE,rid)
    with Image.open(BytesIO(assets.load_image(r.app.store.root,packet.asset))) as image:
        assert image.getpixel((100,100))[:3] == (0,0,255)
    assert not r.web.calls and not r.app.delivery.claim(ROOM,"desk")
    with r.app.store.read() as db:
        assert tuple(db.execute("SELECT previewed,submitted FROM rendered_assets WHERE kind='page'").fetchone()) == (1,1)


@pytest.mark.parametrize("bad", ["expired","forged","another_run","page_zero","past_end","no_preview","revoked"])
def test_invalid_input_or_no_preview_cannot_deliver(trial,bad):
    r = ready(trial)
    ingest(r, ("pdf",pdf()))
    old = ""
    if bad == "another_run":
        r.model.replies = ["两页。"]
        run(r, "这份文件多少页",key="first",reply_to="material")
        old = info(r)[0]["asset_id"]
        assert deliver(r).kind == "text"

    def invalid():
        handle = info(r)[0]["asset_id"]
        if bad == "revoked":
            r.app.grant(ROOM,ALICE, GRANTS-{"files.read"})
        if bad == "expired":
            with r.app.store.write() as db:
                db.execute("UPDATE group_files SET expires=?",(r.now[0],))
        if bad == "another_run":
            assert handle != old
            handle = old
        if bad == "forged":
            handle = "0"*32
        return tools(("bad","render_page",{"asset_id":handle,"page":{"page_zero":0,"past_end":3}.get(bad,1)}))

    def bypass():
        assert not attachment_choices(r.model.calls[-1])
        handle = result(r.model.calls[-1],"bad")["asset_ids"][0]
        return tools(("skip","attach",{"asset_ids":[handle]}))

    r.model.replies = [invalid, *([bypass] if bad=="no_preview" else []), "无法交付。", "未发送。"]
    run(r,"把文件第1页转成图",reply_to="material")
    with r.app.store.read() as db:
        assert not db.execute("SELECT 1 FROM outbox WHERE kind!='text'").fetchone()
        assert not db.execute("SELECT 1 FROM rendered_assets WHERE submitted").fetchone()
    assert not r.web.calls


@pytest.mark.parametrize("scenario",["disabled","no_send","other_scope","other_actor","expired"])
def test_no_offer_outside_authorized_inputs(trial,scenario):
    r = ready(trial, GRANTS - ({"files.send"} if scenario == "no_send" else set()))
    scope, actor = ROOM, ALICE
    if scenario == "other_scope":
        scope=Scope(ROOM.account,"group","other")
        r.app.configure(scope,enabled=True)
        r.app.set_skill(scope,"files",enabled=True)
        r.app.grant(scope,actor,GRANTS)
    if scenario == "other_actor":
        actor="bob"
        r.app.grant(scope,actor,GRANTS)
        r.app.grant(ROOM,ALICE,GRANTS-{"history.read"}, denied={"history.read"})
    ingest(r,("pdf",pdf()),scope=scope,actor=actor)
    if scenario == "disabled":
        r.app.set_skill(ROOM,"files",enabled=False)
    if scenario == "expired":
        r.now[0]+=library.TTL+1
    r.model.replies = ["无法导出。","无法导出。"]
    run(r,"导出第2页",reply_to="material")
    assert all("render_page" not in names(c) for c in r.model.calls)
    assert not r.web.calls
