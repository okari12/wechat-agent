"""Issue #37: sandbox Python drawing must auto-configure CJK fonts on first use."""

from __future__ import annotations

import ast
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core.tools import ToolContext, ToolRegistry
from wechat_agent.memory.service import ScopedMemory
from wechat_agent.storage.db import Database
from wechat_agent.tools import sandbox as sandbox_mod
from wechat_agent.tools.all import register_all_tools
from wechat_agent.tools.sandbox import _SANDBOX_POOL, _h_run_code
from wechat_agent.types import Actor, Scope

REPO_ROOT = Path(__file__).resolve().parent.parent
GROUP_ID = "synth-group-37"
SCOPE_ID = f"group:{GROUP_ID}"
CHINESE_CHART = (
    "import matplotlib.pyplot as plt\n"
    'plt.title("销售趋势")\n'
    "plt.plot([1, 2, 3], [3, 1, 2])\n"
    "plt.show()"
)
CHINESE_DIALOGUE = (
    "from PIL import Image, ImageDraw, ImageFont\n"
    'im = Image.new("RGB", (400, 200), "white")\n'
    "draw = ImageDraw.Draw(im)\n"
    'draw.text((20, 20), "对白：你好，世界！", fill="black", font=ImageFont.load_default())\n'
    'im.save("comic.png")'
)
PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nWQAAAAASUVORK5CYII="
)
ENGLISH_CHART = (
    "import matplotlib.pyplot as plt\n"
    'plt.title("Sales Trend")\n'
    "plt.plot([1, 2, 3], [3, 1, 2])\n"
    "plt.show()"
)


def _make_ctx(tmp_path: Path) -> ToolContext:
    db = Database(tmp_path / "agent.db")
    cfg = AgentConfig(
        data_dir=tmp_path / "data",
        personas_dir=REPO_ROOT / "personas",
        skills_dir=REPO_ROOT / "skills",
        sandbox_bay_url="http://sandbox.local:8114",
        sandbox_bay_token="test-bay-token",
        sandbox_ttl_s=600,
        sandbox_timeout_s=15,
    )
    reg = ToolRegistry()
    register_all_tools(reg, config=cfg)
    scope = Scope("group", SCOPE_ID, GROUP_ID, display_name="合成37群")
    actor = Actor("user", "u_synth_37", "合成用户", is_admin=False)
    return ToolContext(
        scope=scope,
        actor=actor,
        memory=ScopedMemory(db, scope),
        db=db,
        registry=reg,
        source="llm",
        config=cfg,
    )


def test_cjk_font_setup_injected_once_per_sandbox_only_for_chinese_drawing(
    tmp_path: Path,
) -> None:
    _SANDBOX_POOL._entries.clear()
    exec_codes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            return httpx.Response(201, json={"id": "sbx_cjk37", "status": "ready"})
        if request.url.path == "/v1/sandboxes/sbx_cjk37/python/exec":
            body = json.loads(request.content.decode("utf-8"))
            exec_codes.append(body["code"])
            return httpx.Response(200, json={"success": True, "output": "ok\n", "exit_code": 0, "data": {"output": {"images": [PNG_B64]}}})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ctx = _make_ctx(tmp_path)

    r1 = _h_run_code(ctx, {"language": "python", "code": ENGLISH_CHART}, http_client=client)
    assert r1.ok is True
    assert exec_codes[0] == ENGLISH_CHART
    assert "axes.unicode_minus" not in exec_codes[0]
    assert "WECHAT_CJK_FONT_PATH" not in exec_codes[0]

    r2 = _h_run_code(ctx, {"language": "python", "code": CHINESE_CHART}, http_client=client)
    assert r2.ok is True
    assert len(exec_codes) == 2
    injected = exec_codes[1]
    assert CHINESE_CHART in injected
    assert "font.sans-serif" in injected
    assert "axes.unicode_minus" in injected
    assert "WECHAT_CJK_FONT_PATH" in injected
    assert "CJK_FONT_PATH" in injected
    assert "NotoSansCJK" in injected or "wqy" in injected.lower()

    r3 = _h_run_code(ctx, {"language": "python", "code": CHINESE_CHART}, http_client=client)
    assert r3.ok is True
    assert len(exec_codes) == 3
    assert exec_codes[2] == CHINESE_CHART

    r4 = _h_run_code(ctx, {"language": "python", "code": "print('普通计算')"}, http_client=client)
    assert r4.ok is True
    assert exec_codes[3] == "print('普通计算')"


@pytest.mark.parametrize(
    "error_text",
    [
        "RuntimeError: __WECHAT_CJK_FONT_MISSING__: 未找到可用的中文字体（Noto CJK / 文泉驿）",
        "RuntimeError: __WECHAT_CJK_FONT_INIT_FAILED__: 中文字体配置失败，无法绘制中文图片",
        "ValueError: CJK font does not cover Chinese glyphs",
        "未找到可用中文字体，仅检测到 DejaVu Sans",
    ],
)
def test_missing_cjk_font_returns_explicit_error_and_never_ships_image(
    tmp_path: Path, error_text: str
) -> None:
    _SANDBOX_POOL._entries.clear()
    exec_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal exec_count
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            return httpx.Response(201, json={"id": "sbx_nofont37", "status": "ready"})
        if request.url.path == "/v1/sandboxes/sbx_nofont37/python/exec":
            exec_count += 1
            return httpx.Response(
                200,
                json={"success": False, "output": "", "error": error_text, "exit_code": 1},
            )
        if request.url.path.endswith("/filesystem/download"):
            raise AssertionError("missing CJK font must not download or deliver images")
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ctx = _make_ctx(tmp_path)

    res = _h_run_code(ctx, {"language": "python", "code": CHINESE_CHART}, http_client=client)
    assert res.ok is False
    assert res.error == "cjk_font_missing"
    assert res.data["font_missing"] is True
    assert res.data["degraded"] is True
    assert res.outbound_media == ()
    assert "中文字体" in res.display_text
    assert "字体" in res.display_text
    assert "已生成" not in res.display_text
    assert "已成功" not in res.display_text
    assert exec_count == 1

    # Reusing the same sandbox keeps the explicit missing-font failure without rerunning code.
    res2 = _h_run_code(ctx, {"language": "python", "code": CHINESE_CHART}, http_client=client)
    assert res2.ok is False and res2.error == "cjk_font_missing"
    assert exec_count == 1


def test_cjk_drawing_detection_covers_title_dialogue_and_punctuation() -> None:
    assert sandbox_mod._code_needs_cjk_font_setup(CHINESE_CHART) is True
    assert sandbox_mod._code_needs_cjk_font_setup(CHINESE_DIALOGUE) is True
    assert sandbox_mod._code_needs_cjk_font_setup(
        'import matplotlib.pyplot as plt\nplt.xlabel("，。！？：")\nplt.plot([1])\nplt.show()'
    ) is True
    assert sandbox_mod._code_needs_cjk_font_setup(
        'from PIL import Image, ImageDraw\nim=Image.new("RGB",(10,10))\n'
        'ImageDraw.Draw(im).text((0,0),"中文对白")'
    ) is True
    # English charts and non-drawing Chinese text are not affected.
    assert sandbox_mod._code_needs_cjk_font_setup(ENGLISH_CHART) is False
    assert sandbox_mod._code_needs_cjk_font_setup('print("中文标题")') is False
    assert sandbox_mod._code_needs_cjk_font_setup("x = 1 + 2\nprint(x)") is False

    injected = sandbox_mod._inject_cjk_font_bootstrap(CHINESE_DIALOGUE)
    assert CHINESE_DIALOGUE in injected
    assert "font.sans-serif" in injected
    assert "axes.unicode_minus" in injected
    assert "WECHAT_CJK_FONT_PATH" in injected
    assert "CJK_FONT_PATH" in injected
    assert "ImageFont" in injected and "truetype" in injected
    assert "load_default" in injected
    assert "DejaVu" in injected or "dejavu" in injected.lower()


def test_english_chart_remains_unchanged_when_only_latin_fonts_are_available(
    tmp_path: Path,
) -> None:
    _SANDBOX_POOL._entries.clear()
    exec_codes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sandboxes":
            return httpx.Response(201, json={"id": "sbx_latin37"})
        if request.url.path == "/v1/sandboxes/sbx_latin37/python/exec":
            exec_codes.append(json.loads(request.content.decode("utf-8"))["code"])
            return httpx.Response(200, json={"success": True, "output": "chart ok\n", "exit_code": 0, "data": {"output": {"images": [PNG_B64]}}})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ctx = _make_ctx(tmp_path)
    res = _h_run_code(ctx, {"language": "python", "code": ENGLISH_CHART}, http_client=client)
    assert res.ok is True
    assert res.error is None
    assert exec_codes == [ENGLISH_CHART]
    assert "仅检测到 DejaVu" not in res.display_text


def test_code_sandbox_skill_documents_explicit_cjk_font_rules() -> None:
    body = (REPO_ROOT / "skills" / "code_sandbox.md").read_text(encoding="utf-8")
    assert "name: code_sandbox" in body
    assert "tools: [run_code]" in body
    assert "逐字绘制" in body
    assert "中文字体" in body
    assert "WECHAT_CJK_FONT_PATH" in body
    assert "CJK_FONT_PATH" in body
    assert "中英文混排" in body
    assert "严禁" in body and "拉丁" in body
    assert "字体缺失" in body
    # Existing skill contract and numbering used by earlier tests remain intact.
    assert "单次最多回传 9 张图片" in body
    assert any(line.startswith("6. 边界说明") for line in body.splitlines())

def _write_font(path: Path, label: str) -> Path:
    path.write_text(label, encoding="utf-8")
    return path


def _install_fake_font_stack(
    monkeypatch: pytest.MonkeyPatch,
    font_chars: dict[str, str],
    *,
    fail_matplotlib: bool = False,
    fail_pillow: bool = False,
) -> dict[str, Any]:
    """Install fake fontTools/matplotlib/PIL modules whose glyph coverage is data-driven."""
    calls: dict[str, list[Any]] = {"addfont": [], "truetype": [], "load_default": []}

    class FakeTTFont:
        def __init__(self, path: str, *args: Any, **kwargs: Any) -> None:
            self.path = str(path)

        def getBestCmap(self) -> dict[int, str]:
            return {ord(ch): ch for ch in font_chars.get(self.path, "")}

        def close(self) -> None:
            pass

    fonttools = types.ModuleType("fontTools")
    ttlib = types.ModuleType("fontTools.ttLib")
    ttlib.TTFont = FakeTTFont
    fonttools.ttLib = ttlib
    monkeypatch.setitem(sys.modules, "fontTools", fonttools)
    monkeypatch.setitem(sys.modules, "fontTools.ttLib", ttlib)

    rc: dict[str, Any] = {}

    class FakeFontManager:
        def addfont(self, path: str) -> None:
            if fail_matplotlib:
                raise RuntimeError("addfont failed")
            calls["addfont"].append(str(path))

    class FakeFontProperties:
        def __init__(self, fname: str | None = None, family: str | None = None) -> None:
            self.fname = fname
            self.family = family

        def get_name(self) -> str:
            return "Fake CJK Font" if self.fname else (self.family or "")

    class FakeFace:
        def __init__(self, path: str) -> None:
            self.chars = font_chars.get(str(path), "")

        def get_char_index(self, code: int) -> int:
            return 1 if chr(code) in self.chars else 0

    fm = types.ModuleType("matplotlib.font_manager")
    fm.fontManager = FakeFontManager()
    fm.FontProperties = FakeFontProperties
    fm.get_font = lambda path: FakeFace(path)
    mpl = types.ModuleType("matplotlib")
    mpl.rcParams = rc
    mpl.font_manager = fm
    ft2 = types.ModuleType("matplotlib.ft2font")
    ft2.FT2Font = FakeFace
    monkeypatch.setitem(sys.modules, "matplotlib", mpl)
    monkeypatch.setitem(sys.modules, "matplotlib.font_manager", fm)
    monkeypatch.setitem(sys.modules, "matplotlib.ft2font", ft2)

    class FakePILFont:
        def __init__(self, path: str, size: int = 10) -> None:
            self.path = path
            self.size = size

    def orig_truetype(font: str | None = None, size: int = 10, *args: Any, **kwargs: Any) -> Any:
        if fail_pillow:
            raise RuntimeError("pillow failed")
        calls["truetype"].append((str(font), size))
        return FakePILFont(str(font), size)

    def orig_load_default(*args: Any, **kwargs: Any) -> Any:
        calls["load_default"].append(args)
        return FakePILFont("default", 10)

    image_font = types.ModuleType("PIL.ImageFont")
    image_font.truetype = orig_truetype
    image_font.load_default = orig_load_default
    image_font._wechat_cjk_patched = False
    pil = types.ModuleType("PIL")
    pil.ImageFont = image_font
    monkeypatch.setitem(sys.modules, "PIL", pil)
    monkeypatch.setitem(sys.modules, "PIL.ImageFont", image_font)

    # Do not let host font directories leak into the isolated bootstrap run.
    real_isdir = os.path.isdir
    blocked = {"/usr/share/fonts", "/usr/local/share/fonts", "/opt/fonts"}
    monkeypatch.setattr(os.path, "isdir", lambda p: False if str(p) in blocked else real_isdir(p))
    for env_key in ("WECHAT_CJK_FONT_PATH", "CJK_FONT_PATH"):
        monkeypatch.delenv(env_key, raising=False)
    return {"calls": calls, "rc": rc, "image_font": image_font, "mpl": mpl}


def _exec_injected_bootstrap() -> str:
    return sandbox_mod._inject_cjk_font_bootstrap("user_code_ran = True")


def test_injected_bootstrap_actually_configures_matplotlib_and_pillow_with_cjk_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    latin_noto = _write_font(tmp_path / "NotoSans-Regular.ttf", "LATIN")
    latin_free = _write_font(tmp_path / "FreeSans.ttf", "LATIN")
    cjk_font = _write_font(tmp_path / "CustomHan-Regular.otf", "CJK")
    font_chars = {
        str(latin_noto): "ASCII",
        str(latin_free): "ASCII",
        str(cjk_font): "中文，。！？",
    }
    fake = _install_fake_font_stack(monkeypatch, font_chars)
    # The first existing file is Latin-only: selection must use glyph coverage, not existence/name.
    monkeypatch.setattr(sandbox_mod, "CJK_FONT_CANDIDATES", (str(latin_noto), str(cjk_font)))
    ns: dict[str, Any] = {}
    exec(compile(_exec_injected_bootstrap(), "<injected-bootstrap>", "exec"), ns)

    assert ns["_WECHAT_CJK_FONT_READY"] is True
    assert ns["user_code_ran"] is True
    assert ns["WECHAT_CJK_FONT_PATH"] == str(cjk_font)
    assert ns["CJK_FONT_PATH"] == str(cjk_font)
    assert os.environ["WECHAT_CJK_FONT_PATH"] == str(cjk_font)
    assert fake["calls"]["addfont"] == [str(cjk_font)]
    assert fake["rc"]["font.family"] == "sans-serif"
    assert fake["rc"]["font.sans-serif"][0] == "Fake CJK Font"
    assert "Noto Sans CJK SC" in fake["rc"]["font.sans-serif"]
    assert fake["rc"]["axes.unicode_minus"] is False

    image_font = fake["image_font"]
    assert image_font._wechat_cjk_patched is True
    # Existing Latin font files (including non-blacklisted names) must be replaced by a CJK-covering font.
    for latin_path in (latin_noto, latin_free):
        image_font.truetype(str(latin_path), 18)
        assert fake["calls"]["truetype"][-1][0] == str(cjk_font)
    # An explicit CJK font file is kept.
    image_font.truetype(str(cjk_font), 18)
    assert fake["calls"]["truetype"][-1][0] == str(cjk_font)
    image_font.load_default(size=16)
    assert fake["calls"]["truetype"][-1][0] == str(cjk_font)


def test_injected_bootstrap_rejects_latin_only_environment_without_marking_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Name deliberately resembles a CJK font, but its glyph map only covers Latin.
    latin_only = _write_font(tmp_path / "NotoSansCJK-Regular.ttc", "LATIN")
    fake = _install_fake_font_stack(monkeypatch, {str(latin_only): "ASCII"})
    monkeypatch.setattr(sandbox_mod, "CJK_FONT_CANDIDATES", (str(latin_only),))
    ns: dict[str, Any] = {}
    with pytest.raises(RuntimeError, match="__WECHAT_CJK_FONT_MISSING__"):
        exec(compile(_exec_injected_bootstrap(), "<injected-bootstrap>", "exec"), ns)

    assert ns.get("_WECHAT_CJK_FONT_READY") is not True
    assert "user_code_ran" not in ns
    assert "WECHAT_CJK_FONT_PATH" not in ns
    assert fake["calls"]["addfont"] == []
    assert "font.sans-serif" not in fake["rc"]
    assert "__WECHAT_CJK_FONT_MISSING__" in capsys.readouterr().out


def test_injected_bootstrap_requires_at_least_one_configured_drawing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cjk_font = _write_font(tmp_path / "cjk.ttf", "CJK")
    font_chars = {str(cjk_font): "中文，。！？"}
    monkeypatch.setattr(sandbox_mod, "CJK_FONT_CANDIDATES", (str(cjk_font),))

    # Matplotlib failure but Pillow succeeds: still ready because at least one path is configured.
    partial = _install_fake_font_stack(monkeypatch, font_chars, fail_matplotlib=True)
    partial_ns: dict[str, Any] = {}
    exec(compile(_exec_injected_bootstrap(), "<injected-bootstrap>", "exec"), partial_ns)
    assert partial_ns["_WECHAT_CJK_FONT_READY"] is True
    assert partial["rc"] == {}
    assert partial["image_font"]._wechat_cjk_patched is True

    # Both drawing paths fail: must raise and must not mark ready.
    both_fail = _install_fake_font_stack(
        monkeypatch, font_chars, fail_matplotlib=True, fail_pillow=True
    )
    fail_ns: dict[str, Any] = {}
    with pytest.raises(RuntimeError, match="__WECHAT_CJK_FONT_INIT_FAILED__"):
        exec(compile(_exec_injected_bootstrap(), "<injected-bootstrap>", "exec"), fail_ns)
    assert fail_ns.get("_WECHAT_CJK_FONT_READY") is not True
    assert "user_code_ran" not in fail_ns
    assert "WECHAT_CJK_FONT_PATH" not in fail_ns
    assert both_fail["image_font"]._wechat_cjk_patched is False
    assert both_fail["calls"]["addfont"] == []


def test_inject_bootstrap_preserves_module_docstring_and_future_import_order() -> None:
    code = (
        '"""Module docstring for Chinese comic."""\n'
        "from __future__ import annotations\n"
        "import matplotlib.pyplot as plt\n"
        'plt.title("中文标题")\n'
        "plt.plot([1, 2], [2, 1])\n"
        "plt.show()\n"
    )
    injected = sandbox_mod._inject_cjk_font_bootstrap(code)
    tree = ast.parse(injected)
    assert isinstance(tree.body[0], ast.Expr)
    assert isinstance(tree.body[0].value, ast.Constant)
    assert "Module docstring" in str(tree.body[0].value.value)
    assert isinstance(tree.body[1], ast.ImportFrom)
    assert tree.body[1].module == "__future__"
    assert (
        injected.index("Module docstring")
        < injected.index("from __future__ import annotations")
        < injected.index("_WECHAT_CJK_FONT_BOOTSTRAP")
        < injected.index("import matplotlib.pyplot as plt")
    )


@pytest.mark.parametrize("label", ["Today’s sales", "Wait…", "A — B", "“East” and ‘West’"])
def test_english_typography_alone_never_requests_cjk(label):
    assert not sandbox_mod._code_needs_cjk_font_setup(ENGLISH_CHART.replace("Sales Trend", label))


@pytest.mark.parametrize("source,fail_mpl,fail_pil", [
    ("import matplotlib as mpl", True, False),
    ("from PIL import ImageFont", False, True),
    ("from PIL import ImageFont\nimport matplotlib as mpl", True, False),
    ("from PIL import ImageFont\nimport matplotlib as mpl", False, True),
    ("import seaborn as sns", True, False),
])
def test_bootstrap_requires_each_selected_renderer(tmp_path, monkeypatch, source, fail_mpl, fail_pil):
    font = _write_font(tmp_path / "CJK.ttf", "CJK")
    monkeypatch.setattr(sandbox_mod, "CJK_FONT_CANDIDATES", (str(font),))
    _install_fake_font_stack(monkeypatch, {str(font): "中文，。！？"},
                             fail_matplotlib=fail_mpl, fail_pillow=fail_pil)
    ns = {}
    code = sandbox_mod._inject_cjk_font_bootstrap("user_code_ran = True\n" + source + "\nlabel='中文'")
    with pytest.raises(RuntimeError, match="__WECHAT_CJK_FONT_INIT_FAILED__"):
        exec(compile(code, "<check>", "exec"), ns)
    assert not ns.get("user_code_ran")


def test_reused_kernel_cannot_hide_failed_other_renderer(tmp_path, monkeypatch):
    font = _write_font(tmp_path / "CJK.ttf", "CJK")
    monkeypatch.setattr(sandbox_mod, "CJK_FONT_CANDIDATES", (str(font),))
    _install_fake_font_stack(monkeypatch, {str(font): "中文，。！？"}, fail_pillow=True)
    ns = {}
    exec(sandbox_mod._inject_cjk_font_bootstrap("import matplotlib\nlabel='中文'"), ns)
    with pytest.raises(RuntimeError, match="__WECHAT_CJK_FONT_INIT_FAILED__"):
        exec(sandbox_mod._inject_cjk_font_bootstrap("from PIL import ImageFont\nlabel='中文'"), ns)


def test_sandbox_reuse_checks_different_backend_and_does_not_poison_first(tmp_path):
    _SANDBOX_POOL.clear(SCOPE_ID)
    calls = []
    def handler(request):
        if request.url.path == "/v1/sandboxes":
            return httpx.Response(201, json={"id": "renderer", "status": "ready"})
        code = json.loads(request.content)["code"]
        calls.append(code)
        missing = "ImageDraw" in code and "__WECHAT_CJK_FONT_BOOTSTRAP__" in code
        return httpx.Response(200, json={"success": not missing, "exit_code": int(missing),
                "error": "__WECHAT_CJK_FONT_INIT_FAILED__" if missing else "",
                "output": "ok", "data": {"output": {"images": [PNG_B64]}}})

    ctx = _make_ctx(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        def run(src):
            return _h_run_code(ctx, {"language": "python", "code": src}, http_client=client)
        assert run(CHINESE_CHART).ok
        assert run(CHINESE_DIALOGUE).error == "cjk_font_missing"
        assert run(CHINESE_CHART).ok
        assert calls[-1] == CHINESE_CHART
    ctx.db.close()
