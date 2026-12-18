"""Group report commands, tool mounting, fallbacks and daily publication."""
from dataclasses import replace
from datetime import datetime
import json
from unittest.mock import Mock

import pytest

from test_group_history import ctx, say
from test_group_report_model import PLAN, records, make as analyze
from test_feature_boundaries import ROOM, ask, disabled, member_call
from test_session_hooks import make
from test_daily_digest import rt, deliveries, ROOM as DAILY_ROOM
from wechat_agent.core.scheduler import claim_due_digests
from wechat_agent.tools import analytics
from wechat_agent.types import LLMResponse, OutboundItem, ToolResult

FILE = "gr_" + "e" * 32 + ".png"


@pytest.fixture
def fake_png(monkeypatch):
    def draw(report, directory, font_path):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / FILE
        path.write_bytes(b"png")
        return path

    draw = Mock(side_effect=draw)
    monkeypatch.setattr(analytics, "render_group_report", draw)
    return draw


def add_rows(rt, room=ROOM):
    with rt.db.transaction() as c:
        for i, row in enumerate(records().sample):
            c.execute("INSERT INTO group_messages(scope_id,event_id,sender_id,sender_name,content,created_at)"
                      " VALUES(?,?,?,?,?,?)", ("group:" + room, f"raw-{i}", str(i), row["sender_name"],
                                              row["content"], datetime.now().timestamp()))


@pytest.mark.parametrize("cmd", ["/群报", "/总结 图片", "/总结 今日 图片", "/群报 本周", "/总结 图片 本周"])
def test_direct_image_and_no_saved_turn(make, fake_png, cmd):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    add_rows(rt)
    rt.provider.chat.return_value = LLMResponse(content=json.dumps(PLAN))
    result = ask(rt, "pic", cmd)
    assert result.accepted and len(result.outbound_ids) == 1
    row = deliveries(rt)[0]
    assert (row["kind"], row["media_file"]) == ("image", FILE)
    assert not row["text"] and rt.provider.chat.call_count == 1
    report = fake_png.call_args.args[0]
    assert report.period == ("近7天" if "本周" in cmd else "今日")
    assert report.stats.total == 3
    with rt.db.read() as c:
        assert not c.execute("SELECT 1 FROM turns").fetchone()


def test_tool_is_scoped_and_does_not_bypass_summary_switch(make, fake_png):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    add_rows(rt)
    ask(rt, "ordinary", "你好")
    assert "group_report" not in str(rt.provider.chat.call_args.kwargs["tools"])
    disabled(rt, "总结")
    assert "已关闭" in ask(rt, "blocked", "/群报").reply_text
    result = member_call(rt, "group_report", {}, prompt="生成群报长图")
    assert not result.tool_traces[0].executed
    fake_png.assert_not_called()


def test_missing_font_or_pillow_falls_back_to_one_text_summary(ctx, fake_png):
    say(ctx, "1", "周日去哪里？", -6)
    say(ctx, "2", "东门集合", -3)
    ctx.provider.chat.return_value = LLMResponse(content=json.dumps(PLAN))
    fake_png.side_effect = ImportError("sensitive diagnostic")
    result = analytics._h_summary(ctx, {"format": "image"})
    assert result.ok and "五点" in result.display_text and "sensitive" not in result.display_text
    assert not result.outbound_media and ctx.provider.chat.call_count == 1


def test_empty_group_never_pays_for_model_or_renders(ctx, fake_png):
    result = analytics._h_summary(ctx, {"format": "image"})
    assert not result.ok and not result.outbound_media
    ctx.provider.chat.assert_not_called()
    fake_png.assert_not_called()


@pytest.mark.parametrize("disabled_at_end", [False, True])
def test_daily_digest_sends_single_report_image_and_respects_disable(rt, monkeypatch, fake_png, disabled_at_end):
    add_rows(rt, DAILY_ROOM)
    rt.config = replace(rt.config, link_merge_forward=True, image_batch_enabled=True)

    def reply(**kwargs):
        if disabled_at_end:
            with rt.db.transaction() as c:
                c.execute("UPDATE group_settings SET disabled_tools_json='[\"总结\"]'")
        return LLMResponse(content=json.dumps(PLAN))

    rt.provider.chat = Mock(side_effect=reply)
    args = claim_due_digests(rt.db)[0]
    rt.run_daily_digest(*args)
    rt.run_daily_digest(*args)
    output = deliveries(rt)
    assert [r["kind"] for r in output] == ([] if disabled_at_end else ["image"])
    assert fake_png.call_count == 1
    assert (rt.config.media_dir / FILE).exists() is not disabled_at_end
    assert (FILE in {row["media_file"] for row in output}) is not disabled_at_end


def test_multi_image_digest_packs_into_single_forward_bundle(rt, monkeypatch, fake_png):
    import wechat_agent.core.digest as digest_mod

    add_rows(rt, DAILY_ROOM)
    rt.config = replace(rt.config, link_merge_forward=True, image_batch_enabled=True)
    rt.provider.chat = Mock(return_value=LLMResponse(content=json.dumps(PLAN)))
    monkeypatch.setattr(digest_mod, "_PARTS", ("group_summary", "group_wordcloud"))

    def cloud(ctx, args):
        return ToolResult(
            ok=True,
            outbound_media=(
                OutboundItem(kind="image", media_file="wc_1234567890ab.png",
                             media_url="/wechat/agent/media/wc_1234567890ab.png"),
            ),
        )

    spec = rt.registry.get("group_wordcloud")
    monkeypatch.setitem(rt.registry._by_name, spec.name, replace(spec, handler=cloud))
    args = claim_due_digests(rt.db)[0]
    rt.run_daily_digest(*args)
    output = deliveries(rt)
    assert [r["kind"] for r in output] == ["forward_bundle"]


def test_optional_png_is_a_tall_verifiable_image(tmp_path):
    image = pytest.importorskip("PIL.Image")
    font = analytics.find_cjk_font()
    if not font:
        pytest.skip("needs local CJK font")
    provider = Mock()
    provider.chat.return_value = LLMResponse(content=json.dumps(PLAN))
    path = analytics.render_group_report(analyze(provider), tmp_path, font)
    assert path.parent == tmp_path and path.name.startswith("gr_") and path.stat().st_size < 4 * 1024**2
    with image.open(path) as im:
        assert im.format == "PNG" and im.width == 1080 and 1800 < im.height < 7500
        im.verify()


@pytest.mark.parametrize("change", ["deactivate", "toggle", "insert", "rollback", "commit"])
def test_generated_files_follow_actual_publication(make, fake_png, change, monkeypatch):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    add_rows(rt)
    file = rt.config.media_dir / FILE

    def response(**kwargs):
        if change == "deactivate":
            rt.set_group_enabled(ROOM, False)
        elif change == "toggle":
            disabled(rt, "group_summary")
        return LLMResponse(content=json.dumps(PLAN))

    rt.provider.chat.side_effect = response
    if change == "insert":
        def fail(*args, **kw):
            raise RuntimeError("queue unavailable")
        monkeypatch.setattr(rt, "_enqueue_outbound_in_tx", fail)
        with pytest.raises(RuntimeError):
            ask(rt, "pic", "/群报")
    elif change in ("rollback", "commit"):
        try:
            with rt.db.transaction():
                ask(rt, "pic", "/群报")
                assert file.is_file()
                if change == "rollback":
                    raise RuntimeError("caller rolls back")
        except RuntimeError:
            assert change == "rollback"
    else:
        ask(rt, "pic", "/群报")
    assert file.exists() == (change == "commit")
    assert any(row["media_file"] == FILE for row in deliveries(rt)) == (change == "commit")


def test_llm_group_report_skill_attaches_a_single_image(make, fake_png):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    add_rows(rt)
    from wechat_agent.types import ToolCall
    rt.provider.chat.side_effect = [
        LLMResponse(tool_calls=(ToolCall("one", "group_report", {}), ToolCall("two", "group_report", {}))),
        LLMResponse(content=json.dumps(PLAN)), LLMResponse(content="群报做好了。"),
    ]
    result = ask(rt, "ask", "给群报长图")
    assert "group_report" in str(rt.provider.chat.call_args_list[0].kwargs["tools"])
    assert result.tool_traces[0].ok and fake_png.call_count == 1
    assert len([r for r in deliveries(rt) if r["kind"] == "image"]) == 1
    assert (rt.config.media_dir / FILE).is_file()


def test_missing_font_and_disable_during_generation_cannot_leak_fallback_text(make, fake_png):
    rt = make()
    rt.set_group_enabled(ROOM, True)
    add_rows(rt)

    def close(**kwargs):
        disabled(rt, "总结")
        return LLMResponse(content=json.dumps(PLAN))

    rt.provider.chat.side_effect = close
    fake_png.side_effect = ImportError("Pillow missing")
    ask(rt, "blocked", "/总结 图片")
    assert not any("五点" in r["text"] for r in deliveries(rt))
