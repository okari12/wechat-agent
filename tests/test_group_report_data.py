"""Statistical facts and attributable quotations must not depend on the model."""
from test_group_history import ctx, say, NOW
from wechat_agent.storage.group_history import GroupHistory, period_since


def normalized(ctx, eid, user, text, offset, *, account="", kind="text", name="星星"):
    with ctx.db.transaction() as c:
        c.execute("INSERT INTO normalized_messages(event_id,scope_id,account_id,sender_id,sender_name,"
                  "msg_type,content,source_time,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                  (eid, ctx.scope.scope_id, account, user, name, kind, text, NOW + offset, NOW + offset))


def snapshot(ctx):
    return GroupHistory.for_request(ctx).report(period_since("今日")[0])


def test_only_eligible_humans_and_same_account_up_to_request(ctx):
    say(ctx, "other", "别的群", -1, group="group:b")
    say(ctx, "old", "昨天", -5401)
    say(ctx, "legacy", "旧副本", -4)
    say(ctx, "bot", "机器人", -1, bot=1)
    say(ctx, "command", "  /提醒 今天", -3)
    normalized(ctx, "legacy", "a", "日出", -4, account="owner")
    normalized(ctx, "card", "a", "行程", -3, account="owner", kind="card", name="新名字")
    normalized(ctx, "media", "b", "[图片]", -2, account="owner", kind="image")
    normalized(ctx, "wrong", "b", "别的账号", -1, account="another")
    normalized(ctx, "emoji", "c", "[表情包]", -5400, account="owner", kind="sticker")
    normalized(ctx, "request", "d", "生成群报", -1, account="owner")
    normalized(ctx, "after", "d", "迟到的一条", -10, account="owner")
    result = snapshot(ctx)
    assert (result.total, result.people, result.characters, result.stickers) == (4, 3, 2, 1)
    assert result.hours == (1, 3) + (0,) * 22
    assert result.formats == (1, 1, 1, 1)
    assert [r["content"] for r in result.sample] == ["日出", "行程"]


def test_deduplicate_mirrors_and_keep_exact_totals_over_sample_cap(ctx):
    for i in range(1701):
        say(ctx, str(i), f"跑步{i}", -2000 + i, user=str(i % 12))
    normalized(ctx, "0", "0", "起点", -2000)
    say(ctx, "skip", " /词云", -8)
    say(ctx, "bot", "不用", -5, bot=1)
    say(ctx, "tomorrow", "未来", 60)
    result = snapshot(ctx)
    assert result.people == 12 and result.total == sum(result.hours) == sum(result.formats) == 1701
    assert result.sample[0]["content"] == "起点" and result.sample[-1]["content"] == "跑步1700"
    assert 100 <= len(result.sample) <= 240


def test_empty_group(ctx):
    report = snapshot(ctx)
    assert report.total == report.people == report.stickers == sum(report.hours) == 0
    assert not report.sample


def test_scheduled_report_has_no_anchor_and_must_not_mix_accounts(ctx):
    ctx.actor.kind = "system"
    ctx.event_id = "digest:a:day:group_summary"
    say(ctx, "unchecked", "旧存档", -6)
    normalized(ctx, "one", "x", "本人帐号消息", -5, account="only")
    assert snapshot(ctx).total == 1
    normalized(ctx, "two", "y", "第二帐号消息", -4, account="second")
    assert snapshot(ctx).total == 0
    assert not GroupHistory.for_request(ctx).recent(since=period_since("今日")[0])
