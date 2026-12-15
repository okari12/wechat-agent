"""Issue #37: sandbox Python drawing must auto-configure CJK fonts on first use."""

from __future__ import annotations

import json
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
