"""Trusted fixture runs the actual worker with a fixed program. No Docker isolation is asserted here."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.delivery.device import Device
from wechat_agent.v3.documents import session
from wechat_agent.v3.web.reader import Page
from wechat_agent.v3.workbench import container
from wechat_agent.v3.workspace import assets

from .file_support import GRANTS, info, ingest, ready, xlsx
from .http_support import running_gateway
from .native_support import attachment_choices, result, run, tools
from .support import ALICE, ROOM, deliver

pytest.importorskip("pydantic_monty")
pytest.importorskip("defusedxml")
pytestmark = pytest.mark.skipif(os.name != "posix", reason="Unix workspace runner")
PROGRAM = """
import pandas as pd
import matplotlib.pyplot as plt
df = pd.read_excel(inputs[0])
retail = {p[0]['title']: int(p[0]['text']) for p in sources}
a = int((df['数量'] * df['内价']).sum())
b = int((df['数量'] * df['型号'].map(retail)).sum())
plt.bar(['cost', 'retail'], [a, b])
plt.savefig('/work/out/total.png')
pd.DataFrame({'cost':[a], 'retail':[b], 'delta':[b-a]}).to_csv('/work/out/summary.csv', index=False)
[a,b,b-a]"""
WORKER = Path(__file__).resolve().parents[2] / "deploy/v3-sandbox/worker.py"


def local_fixture(argv, request, timeout, env):
    # Execute only the literal, reviewed synthetic program, never the tool's code argument.
    if request["code"] != PROGRAM or tuple(request["outputs"]) != ("total.png", "summary.csv"):
        raise AssertionError
    stage = Path(env["HOME"])
    out = stage / "out"
    out.mkdir()
    values = dict(request["values"])
    assert values["inputs"][0] == "/work/in/1.xlsx"
    values["inputs"] = [str(stage / "in/1.xlsx"), *values["inputs"][1:]]
    body = {"code": PROGRAM.replace("/work/out/", "./out/"), "values": values, "outputs": request["outputs"]}
    driver = """import runpy, sys, pathlib
fn=runpy.run_path(sys.argv[1])['main']
fn.__globals__['OUT']=pathlib.Path('out')
fn()"""
    run_env = dict(env, MPLCONFIGDIR=str(stage/"matplotlib"), MPLBACKEND="Agg", OPENBLAS_NUM_THREADS="1")
    child = subprocess.run([sys.executable, "-I", "-B", "-c", driver, str(WORKER)], cwd=stage, env=run_env,
                           input=json.dumps(body).encode(), capture_output=True, timeout=timeout, check=False)
    return child.returncode, child.stdout


@pytest.mark.parametrize("supports_files", [True, False])
def test_x04_real_excel_price_computation_plot_and_document_delivery(trial, tmp_path, monkeypatch, supports_files):
    pytest.importorskip("pandas")
    pytest.importorskip("matplotlib")
    pytest.importorskip("PIL")
    from PIL import Image

    r = ready(trial)
    monkeypatch.setattr(container, "_exchange", local_fixture)
    r.app.sandbox = container.DockerBackend(r.app.sandbox, ("/usr/bin/true",), "test", tmp_path/"pool")
    ingest(r, ("xlsx", xlsx()))
    r.web.pages = [[Page("ok","https://prices.example/a","A17","100")],
                   [Page("ok","https://prices.example/b","B24","115")]]
    saved = {}

    def inspect():
        current = r.model.calls[-1]
        tool = next(t["function"] for t in current["tools"] if t["function"]["name"] == "sandbox")
        assert "pandas" in str(tool) and "/work/in" in str(tool)
        saved["file"] = info(r)[0]["asset_id"]
        return tools(("view","web_fetch",{"target": saved["file"]}))

    def calculate():
        call = r.model.calls[-1]
        assert result(call,"view")["data"]["data"][0][:3] == ["A17","2","90"]
        assert result(call, "private")["safe_code"] == "invalid_query"
        assert result(call, "private_name")["safe_code"] == "invalid_query"
        identifiers = [saved["file"], *(result(call,n)["evidence_id"] for n in ("a","b"))]
        return tools(("cost","sandbox", {"inputs":identifiers, "code":PROGRAM,
                     "outputs":{"kind":"files","names":["total.png","summary.csv"]}}))

    def review():
        call = r.model.calls[-1]
        calc = result(call, "cost")
        assert calc["safe_code"] == "ok", calc
        assert calc["value"] == [300,315,15] and not attachment_choices(call)
        saved["products"] = [a["asset_id"] for a in calc["assets"][1:]]
        return tools(*((f"review{i}","web_fetch",{"target":h}) for i,h in enumerate(saved["products"])))

    def select():
        call = r.model.calls[-1]
        assert result(call, "review1")["data"]["data"] == [["300","315","15"]]
        assert set(attachment_choices(call)) == set(saved["products"])
        return tools(("send","attach", {"asset_ids":saved["products"]}))

    r.model.replies = [
        inspect,
        tools(("private","web_search",{"query":"A17 90"}),("private_name","web_search",{"query":"B24 样本乙"}),
              ("a","web_search",{"query":"A17 retail"}), ("b","web_search",{"query":"B24 MSRP"})),
        calculate, review, select, "采购 300，公开 315，差额 15。",
    ]
    rid = run(r, "查这张采购表的公开价，算差额，发图表和汇总文件", reply_to="material")
    assert len(r.model.calls) == 6, r.app.status(ROOM, ALICE, rid)
    assert [c[1] for c in r.web.calls] == ["A17 retail", "B24 MSRP"]
    assert not any(term in str(r.web.calls) for term in ("样本", "90", "120", "客户", "采购表"))
    assert "差额 15" in deliver(r).text
    img = deliver(r)
    assert img.kind == "image"
    with Image.open(BytesIO(assets.load_image(r.app.store.root,img.asset))) as rendered:
        assert rendered.width > 200 and rendered.getcolors(maxcolors=10) is None
    received = []
    with running_gateway(r.app) as http, Device(tmp_path/"device", http, ROOM, "desk") as device:
        def send(payload):
            received.append((payload.document,payload.document.read_bytes() if payload.document else payload.text))
            return True
        assert device.poll(lambda: True, send, formats=("file",) if supports_files else ()) == "confirmed"
    (path, raw), = received
    if supports_files:
        assert path.suffix == ".csv" and not path.exists() and b"300,315,15" in raw
    else:
        assert path is None and "文件未能发送" in raw
        with r.app.store.read() as db:
            last = db.execute("SELECT * FROM outbox WHERE run=? ORDER BY part DESC LIMIT 1", (rid,)).fetchone()
            assert last["kind"] == "text" and "format_unsupported" in last["fallback_reason"]
    assert r.app.status(ROOM, ALICE, rid)["delivery"] == ["confirmed"]*3


def test_monty_only_does_not_advertise_unreadable_inputs(trial):
    r = ready(trial)
    ingest(r, ("csv", b"x,y\na,b"))
    r.model.replies = ["请问要计算哪一项？"]
    run(r, "看看这份表格", reply_to="material")
    tool = next(t["function"] for t in r.model.calls[0]["tools"] if t["function"]["name"] == "sandbox")
    assert info(r)[0]["asset_id"] not in str(tool) and "pandas" not in str(tool)


@pytest.mark.parametrize("grant", ["files.send","files.read","sandbox.run","charts.draw"])
def test_optional_file_outputs_need_capabilities(trial,tmp_path,grant):
    r = ready(trial, GRANTS - {grant})
    r.app.grant(ROOM, ALICE, GRANTS - {grant}, denied={grant})
    r.app.sandbox = container.DockerBackend(r.app.sandbox, ("absent",), "test", tmp_path/"pool")
    r.model.replies = ["说明"]
    run(r,"计算并绘制图表")
    offers = {t["function"]["name"]: str(t) for t in r.model.calls[0]["tools"]}
    if grant == "sandbox.run":
        assert "sandbox" not in offers
    elif grant == "charts.draw":
        assert "、png" not in offers["sandbox"]
    else:
        assert "names" not in offers["sandbox"]


@pytest.mark.parametrize(("ext","raw"), [
    ("png",b"GIF89a"),("jpg",b"not an image"),("csv",b"bad"),("pdf", b"PK\x03\x04"),
    ("xlsx",b"invalid"),("txt",b"password=not-for-export"), ("py",b"print(1)"),
])
def test_untrusted_output_never_published(ext,raw):
    with pytest.raises(Rejected):
        session.checked(ext,raw)


def test_generated_formats_round_trip_and_tamper_rejection(tmp_path):
    from .file_support import docx, pdf

    for ext, raw in (("xlsx", xlsx()), ("pdf", pdf()), ("docx", docx()), ("txt", b"ABC"), ("csv", b"x,y\n3,4")):
        assert session.checked(ext, raw) == (ext, raw, raw)
        name = assets.document(tmp_path, raw, session.formats.MIME[ext])
        assert assets.load_document(tmp_path, name) == (ext, raw)
        (tmp_path / name).write_bytes(b"tampered")
        with pytest.raises(ValueError):
            assets.load_document(tmp_path, name)


def test_jpeg_is_normalized_before_approval():
    from PIL import Image

    blob = BytesIO()
    Image.new("RGB", (50, 60), "blue").save(blob, "JPEG")
    ext, data, preview = session.checked("jpg", blob.getvalue())
    assert ext == "png" and data.startswith(b"\x89PNG") and preview.startswith(b"\x89PNG")
