"""Sea-Turtle Soup (/海龟汤) AI-hosted deduction game backed by SQLite."""

from __future__ import annotations

import random
import time
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.memory.context import ContextSection
from wechat_agent.providers.base import LLMProvider
from wechat_agent.storage.db import Database
from wechat_agent.types import ToolResult

TURTLE_SOUP_PUZZLES: tuple[dict[str, str], ...] = (
    {
        "title": "半夜的脚步声",
        "surface": "小陈一个人住顶楼，每天半夜 2 点都会听到楼顶传来哒哒哒的脚步声。搬走前一天，他鼓起勇气上天台看了一眼，结果当场笑出了声。请问发生了什么？",
        "truth": "楼顶水箱上有一只流浪猫，每晚两点定时跳下来抓天台太阳能路灯吸引来的飞蛾，踩在铁皮通风管上发出哒哒声。",
        "hint": "发出声音的不是人，而且声音特别清脆有金属感。",
    },
    {
        "title": "两杯一样的冰茶",
        "surface": "两个朋友去餐厅点了一模一样的冰红茶。甲口渴一口气喝完五杯都没事，乙慢吞吞只喝了一杯却中毒倒下了。为什么？",
        "truth": "毒下在冰块里。甲喝得太快，冰块还没融化就把茶喝光了；乙喝得很慢，冰块融化把毒释放在茶里。",
        "hint": "关键在于两个人“喝的速度”和杯子里的某样东西。",
    },
    {
        "title": "电梯只按到 12 楼",
        "surface": "住在 20 楼的男人每天出门都坐电梯直接到 1 楼，但回家时晴天只按到 12 楼再爬楼梯上去，只有下雨天或电梯里有别人时才会直接坐到 20 楼。为什么？",
        "truth": "他个子很矮，平时只够得着 12 楼的按钮；下雨天可以用雨伞捅 20 楼，有别人时可以请别人帮忙按。",
        "hint": "想想“下雨天手里多带了什么东西”以及“有别人时能做什么”。",
    },
    {
        "title": "照片里的陌生人",
        "surface": "阿林在二手市场买了一台胶片相机，冲印出里面残留的最后一卷胶卷，看到其中一张照片后立刻报了警，但警察查完却说这救了阿林一命。为什么？",
        "truth": "那卷胶卷里最后一张拍的是阿林家阳台上正在冒烟的旧空调外机（对面楼前主人曾随手拍下），警察通知物业排查后发现外机线路老化差点引发火灾。",
        "hint": "照片拍到的不是凶案现场，而是一个正在发生的隐患。",
    },
    {
        "title": "空无一人的生日会",
        "surface": "小周走进昏暗的房间，刚喊了一声“有人吗”，灯突然全亮了，紧接着他却被吓得转身就跑，还把所有人都锁在了里面。请问怎么回事？",
        "truth": "小周其实是个小偷，他潜入别人家偷东西，结果屋主和亲友们正躲在暗处准备给晚归的男主人办惊喜生日派对，灯一亮双方大眼瞪小眼。",
        "hint": "重新想想小周的真实身份，他本来不该出现在这个房间里。",
    },
    {
        "title": "迟到的船票",
        "surface": "男人因为睡过头错过了早班渡轮，气得在码头大骂自己倒霉。两小时后，他却对着手机屏幕长舒一口气，连连感谢昨晚没响的闹钟。为什么？",
        "truth": "新闻推送说那班渡轮在海上遇上了大故障搁浅，全船人被困在海上吹了半天冷风，他阴差阳错躲过一劫。",
        "hint": "两小时后他在手机上看到了关于那班渡轮的新闻。",
    },
)


def get_active_soup(db: Database, scope_id: str) -> dict[str, Any] | None:
    with db.read() as conn:
        row = conn.execute("SELECT * FROM soup_games WHERE scope_id = ?", (scope_id,)).fetchone()
    return dict(row) if row is not None else None


def _judge(provider: LLMProvider, game, sender_name, guess_text) -> tuple[bool, str]:
    """Only the semantic decision needs a model. Never hold a database lock here."""
    resp = provider.chat(
        instructions=(
            "你是海龟汤主持人。根据给定的汤面和汤底判断玩家的提问或猜测。\n"
            "规则：\n"
            "1) 玩家提是非题时，必须明确以「是」「不是」「无关」或「部分正确」开头，并给一句简短俏皮点评，绝不直接剧透汤底。\n"
            "2) 如果玩家已经基本猜出核心真相，请在回复最后单独附带标记 [[SOUP_SOLVED]]，并公布完整汤底恭喜对方。\n"
            "3) 回复控制在 120 字以内。"
        ),
        messages=[
            {
                "role": "user",
                "content": (
                    f"题名：{game['title']}\n汤面：{game['surface']}\n汤底：{game['truth']}\n"
                    f"玩家「{sender_name}」提问/猜测：{guess_text}"
                ),
            }
        ],
        tools=(),
        timeout_s=25.0,
    )
    reply = resp.content.strip() or "主持人走神了，再问一次试试～"
    solved = "[[SOUP_SOLVED]]" in reply
    reply = reply.replace("[[SOUP_SOLVED]]", "").strip()

    return solved, reply


def _h_turtle_soup(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    sub = str(args.get("action") or ctx.raw_args).strip().lower()
    if sub not in ("猜", "guess"):
        if sub not in ("", "开局", "开始", "start", "结束", "揭晓", "答案", "stop", "end", "提示", "hint"):
            return ToolResult(ok=False, error="unknown_action", display_text="可选操作为开局、提示、猜和结束。")
        with ctx.db.transaction():
            if not _allowed(ctx, args):
                return _changed()
            return _game_action(ctx, sub)

    game = get_active_soup(ctx.db, ctx.scope.scope_id)
    if game is None:
        msg = "当前没有进行中的海龟汤哦，想玩的话说一声「开一局海龟汤」就行！"
        return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="no_game")
    if ctx.provider is None:
        return ToolResult(ok=False, display_text="模型未就绪，稍后再猜吧。", error="no_provider")
    question = str(args.get("question") or "").strip()
    if not question:
        return ToolResult(ok=False, display_text="请说出你要猜的是非题哦～", error="empty_question")
    solved, reply = _judge(ctx.provider, game, ctx.actor.display_name, question)
    with ctx.db.transaction() as conn:
        if not _allowed(ctx, args):
            return _changed()
        key = (ctx.scope.scope_id, game["started_at"], game["title"])
        if solved:
            result = conn.execute("DELETE FROM soup_games WHERE scope_id=? AND started_at=? AND title=?", key)
        else:
            result = conn.execute("UPDATE soup_games SET rounds=rounds+1,updated_at=? "
                                  "WHERE scope_id=? AND started_at=? AND title=?", (time.time(), *key))
        if result.rowcount != 1:
            return _changed()
    msg = f"🎉 汤底揭晓 · 《{game['title']}》\n{reply}" if solved else f"🐢 {reply}"
    return ToolResult(ok=True, display_text=msg, llm_summary=msg)


def _allowed(ctx, args):
    peer = ctx.scope.conversation_id
    if ctx.peer_allowed and not ctx.peer_allowed(peer):
        return False
    peers = getattr(ctx.runtime, "allowed_peers", None)
    if peers is not None and peer not in peers:
        return False
    spec = ctx.registry.get("turtle_soup")
    if not spec:
        return False
    with ctx.registry.execution(spec, scope=ctx.scope, actor=ctx.actor, source=ctx.source, db=ctx.db,
                                args=args, mounted_tools=frozenset({spec.name})) as (actor, _):
        return actor is not None


def _changed():
    msg = "本局已结束或设置已变更，这次操作没有生效。"
    return ToolResult(ok=False, error="game_changed", display_text=msg, llm_summary=msg)


def _game_action(ctx, sub):
    active = get_active_soup(ctx.db, ctx.scope.scope_id)

    if sub in ("结束", "揭晓", "答案", "stop", "end"):
        if active is None:
            msg = "当前没有进行中的海龟汤哦，想玩的话说一声「开一局海龟汤」就行！"
            return ToolResult(ok=True, display_text=msg, llm_summary=msg)
        with ctx.db.transaction() as conn:
            conn.execute("DELETE FROM soup_games WHERE scope_id = ?", (ctx.scope.scope_id,))
        msg = f"🐢 海龟汤已结束 · 《{active['title']}》\n汤底：{active['truth']}"
        return ToolResult(ok=True, display_text=msg, llm_summary=msg)

    if sub in ("提示", "hint"):
        if active is None:
            msg = "当前还没有开局哦，先说「玩海龟汤」开一局吧！"
            return ToolResult(ok=False, display_text=msg, llm_summary=msg, error="no_game")
        with ctx.db.transaction() as conn:
            conn.execute(
                "UPDATE soup_games SET hint_used = hint_used + 1, updated_at = ? WHERE scope_id = ?",
                (time.time(), ctx.scope.scope_id),
            )
        msg = f"💡 提示：{active['hint']}"
        return ToolResult(ok=True, display_text=msg, llm_summary=msg)

    if active is not None:
        msg = (
            f"🐢 当前正在进行《{active['title']}》（已问 {active['rounds']} 轮）：\n"
            f"{active['surface']}\n"
            "直接提问猜真相，或说「给个提示」/「公布答案」。"
        )
        return ToolResult(ok=True, display_text=msg, llm_summary=msg)

    puzzle = dict(random.choice(TURTLE_SOUP_PUZZLES))
    now = time.time()
    with ctx.db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO soup_games
                (scope_id, title, surface, truth, hint, rounds, hint_used, started_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
            """,
            (
                ctx.scope.scope_id,
                puzzle["title"],
                puzzle["surface"],
                puzzle["truth"],
                puzzle["hint"],
                now,
                now,
            ),
        )
    msg = (
        f"🐢 海龟汤开局 · 《{puzzle['title']}》\n\n"
        f"{puzzle['surface']}\n\n"
        "👉 玩法：直接发是非题猜真相（群里需 @我），我会回答「是 / 不是 / 无关」。\n"
        "卡住了可以说「给个提示」，想看答案说「公布答案」。"
    )
    return ToolResult(ok=True, display_text=msg, llm_summary=msg)


def build_soup_context_section(db: Database, scope_id: str) -> ContextSection | None:
    """Feature-owned context section for an active Sea-Turtle Soup game (keeps context.py game-agnostic)."""
    active = get_active_soup(db, scope_id)
    if not active:
        return None
    title = str(active["title"] or "").strip()
    return ContextSection(
        section_id="active_game_soup",
        priority=55,
        trust="system",
        max_chars=360,
        content=(
            f"当前会话有一局进行中的海龟汤《{title}》："
            "猜汤底调用 turtle_soup(action='guess', question=...)；"
            "要提示调用 action='hint'；要结束/公布答案必须调用 action='end'（不可只口头宣布结束）；"
            "提出设提醒、查资料等无关需求时正常调用对应工具，不要当作猜汤。"
        ),
    )


def register_game_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="turtle_soup",
            commands=("/海龟汤", "/soup"),
            expose_to_llm=True,
            skill_scoped=True,
            help_group="娱乐",
            help_usage="/海龟汤 [提示|结束]",
            help_desc="开启或控制 AI 主持的海龟汤推理游戏",
            description="海龟汤推理游戏工具：开局(start)、判断玩家的猜题提问(guess)、给提示(hint)、结束并公布汤底(end)。注意：仅在用户确实在玩海龟汤或操作游戏时调用；用户提出设提醒、查天气等其他需求时应调用对应工具。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "guess", "hint", "end"],
                        "description": "start=开局/查看题目，guess=裁决玩家针对汤题的是非提问或猜测，hint=给提示，end=结束并公布汤底",
                    },
                    "question": {
                        "type": "string",
                        "description": "当 action='guess' 时必填：玩家的提问或猜测原文",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            handler=_h_turtle_soup,
            active_context=build_soup_context_section,
        )
    )
