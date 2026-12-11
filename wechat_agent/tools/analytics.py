"""Group analytics plugin: /总结, /词云 (PNG), /画像 (one-shot, never pollutes long-term memory)."""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.types import OutboundItem, ToolResult

TZ_CN = timezone(timedelta(hours=8))

STOPWORDS_CN = frozenset({
    "的", "了", "是", "在", "我", "你", "他", "她", "它", "们", "就", "都", "也", "还",
    "有", "没有", "不", "没", "很", "太", "真", "好", "啊", "呀", "呢", "吧", "嘛", "哦",
    "哈", "哈哈", "哈哈哈", "哈哈哈哈", "嗯", "额", "诶", "哎", "唉", "哇", "噢", "呗",
    "这个", "那个", "什么", "怎么", "为什么", "可以", "一下", "一个", "不是", "就是",
    "还是", "或者", "但是", "不过", "然后", "所以", "因为", "如果", "虽然", "已经",
    "现在", "今天", "明天", "昨天", "时候", "感觉", "觉得", "知道", "出来", "起来",
    "一点", "有点", "比较", "应该", "可能", "其实", "确实", "真的", "这么", "那么",
    "这样", "那样", "这里", "那里", "自己", "大家", "你们", "我们", "他们",
    "图片", "表情包", "动画表情", "收到", "好的", "行吧", "ok", "http", "https", "www", "com",
})

CJK_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
)

URL_RE = re.compile(r"https?://[^\s<>'\"）)】，。！？]+", re.IGNORECASE)


def find_cjk_font() -> str | None:
    env_font = os.environ.get("WORDCLOUD_FONT_PATH", "").strip()
    if env_font and Path(env_font).is_file():
        return env_font
    for cand in CJK_FONT_CANDIDATES:
        if Path(cand).is_file():
            return cand
    return None


def render_wordcloud_png(
    texts: list[str],
    output_dir: Path,
    title: str = "",
) -> tuple[Path, list[tuple[str, int]]]:
    """Generate a Chinese wordcloud PNG and return `(png_path, top_words)`."""
    import jieba
    from PIL import Image, ImageDraw, ImageFont
    from wordcloud import WordCloud

    font_path = find_cjk_font()
    if not font_path:
        raise RuntimeError("未找到中文字体，请安装 fonts-wqy-microhei 或设置 WORDCLOUD_FONT_PATH")

    counts: Counter[str] = Counter()
    for t in texts:
        cleaned = URL_RE.sub(" ", t or "")
        cleaned = re.sub(r"@[^\s\u2005]+", " ", cleaned)
        cleaned = re.sub(r"\[[^\]]{1,12}\]", " ", cleaned)
        for tok in jieba.cut(cleaned):
            w = tok.strip()
            if len(w) < 2 or w.lower() in STOPWORDS_CN or w in STOPWORDS_CN:
                continue
            if re.fullmatch(r"[\d\W_]+", w):
                continue
            counts[w] += 1

    if not counts:
        raise ValueError("有效中文词汇太少，多聊几句再来生成词云吧！")

    top_words = counts.most_common(10)
    wc = WordCloud(
        font_path=font_path,
        width=1200,
        height=680,
        background_color="#FFFDF8",
        colormap="Set2",
        max_words=120,
        prefer_horizontal=0.85,
        margin=6,
        min_font_size=18,
        max_font_size=130,
        collocations=False,
    ).generate_from_frequencies(dict(counts.most_common(150)))

    wc_img = wc.to_image().convert("RGB")
    header_h = 74 if title else 0
    canvas = Image.new("RGB", (wc_img.width, wc_img.height + header_h), "#FFFDF8")
    if title:
        draw = ImageDraw.Draw(canvas)
        try:
            fnt = ImageFont.truetype(font_path, 34)
        except Exception:
            fnt = ImageFont.load_default()
        draw.text((36, 18), title, fill="#333333", font=fnt)
        draw.line([(32, header_h - 6), (wc_img.width - 32, header_h - 6)], fill="#E8DFD1", width=2)
    canvas.paste(wc_img, (0, header_h))

    output_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{time.time_ns()}:{title}:{len(texts)}".encode("utf-8")).hexdigest()[:12]
    out_path = output_dir / f"wc_{digest}.png"
    canvas.save(out_path, format="PNG", optimize=True)
    return out_path, top_words


def _load_group_messages(
    ctx: ToolContext,
    *,
    since: float | None = None,
    limit: int = 200,
    sender_id: str | None = None,
) -> list[dict[str, Any]]:
    clauses = ["scope_id = ?", "is_bot = 0", "content NOT LIKE '/%'"]
    params: list[Any] = [ctx.scope.scope_id]
    if since is not None:
        clauses.append("created_at >= ?")
        params.append(since)
    if sender_id is not None:
        clauses.append("sender_id = ?")
        params.append(sender_id)
    params.append(max(1, int(limit)))
    sql = (
        "SELECT sender_id, sender_name, content, created_at FROM group_messages WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC, id DESC LIMIT ?"
    )
    with ctx.db.read() as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    rows.reverse()
    return rows


def _period_since(arg: str) -> tuple[float, str]:
    s = arg.strip().lower()
    now = datetime.now(TZ_CN)
    if s in ("本周", "week", "7d", "7天"):
        return (now - timedelta(days=7)).timestamp(), "近7天"
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return today0.timestamp(), "今日"


def _h_wordcloud(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    since, label = _period_since(str(args.get("period") or ctx.raw_args))
    rows = _load_group_messages(ctx, since=since, limit=1500)
    if not rows:
        return ToolResult(ok=False, display_text=f"{label}本群还没有足够的聊天记录生成词云哦～", error="no_data")

    media_dir = ctx.config.media_dir if ctx.config else Path("./data/media")
    gname = ctx.scope.display_name or ctx.scope.conversation_id
    try:
        png_path, top_words = render_wordcloud_png(
            [str(r["content"]) for r in rows],
            output_dir=media_dir,
            title=f"{gname} · {label}词云",
        )
    except ImportError:
        return ToolResult(
            ok=False,
            display_text="词云依赖未安装（请安装 `pip install '.[wordcloud]'`）。",
            error="missing_wordcloud_deps",
        )
    except Exception as exc:
        return ToolResult(ok=False, display_text=f"词云生成失败：{exc}", error=str(exc))

    hot = "、".join(f"{w}({c})" for w, c in top_words[:6])
    media_item = OutboundItem(
        kind="image",
        media_url=f"/wechat/agent/media/{png_path.name}",
        media_file=png_path.name,
    )
    msg = f"☁️ 「{gname}」{label}词云已生成（共 {len(rows)} 条消息）\n高频词：{hot}"
    return ToolResult(
        ok=True,
        data={"file": png_path.name, "top_words": top_words},
        display_text=msg,
        llm_summary=f"已生成{label}词云图片并自动附带发送，高频词：{hot}",
        outbound_media=(media_item,),
    )


def _h_summary(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    if ctx.provider is None:
        return ToolResult(ok=False, display_text="模型后端未就绪。", error="no_provider")
    raw = str(args.get("period") or args.get("count") or ctx.raw_args).strip()
    if raw.isdigit():
        count = min(200, max(10, int(raw)))
        rows = _load_group_messages(ctx, limit=count)
        label = f"最近 {len(rows)} 条"
    else:
        since, label = _period_since(raw)
        rows = _load_group_messages(ctx, since=since, limit=160)

    if len(rows) < 2:
        return ToolResult(ok=False, display_text=f"{label}群里聊天还太少，暂时没法总结～", error="too_few")

    transcript = "\n".join(
        f"[{datetime.fromtimestamp(float(r['created_at']), TZ_CN).strftime('%H:%M')} {r['sender_name']}] {r['content']}"
        for r in rows
    )[-8000:]

    resp = ctx.provider.chat(
        instructions=(
            "你是微信群聊总结助手。请把以下群聊记录提炼成清晰、好玩、简洁的中文要点总结："
            "1) 2-4个核心话题；2) 关键结论或待办；3) 一句简短有趣的结尾。总字数控制在 280 字以内，不要虚构。"
        ),
        messages=[{"role": "user", "content": f"群聊记录（{label}）：\n{transcript}"}],
        tools=(),
        timeout_s=30.0,
    )
    text = resp.content.strip() or "总结生成为空，请稍后再试。"
    gname = ctx.scope.display_name or ctx.scope.conversation_id
    msg = f"📝 「{gname}」{label}群聊总结\n\n{text}"
    return ToolResult(ok=True, display_text=msg, llm_summary=msg)


def _h_profile(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    """One-shot entertaining group-member profile (intentionally does NOT write long-term memory)."""
    if ctx.provider is None:
        return ToolResult(ok=False, display_text="模型后端未就绪。", error="no_provider")
    query = str(args.get("target") or ctx.raw_args).strip()
    if query:
        match, candidates = ctx.memory.resolve_member(query)
        if match is None:
            if len(candidates) > 1:
                names = "、".join(n for _, n in candidates[:5])
                return ToolResult(ok=False, display_text=f"重名群友：{names}，请说更精确的名字。", error="ambiguous")
            return ToolResult(ok=False, display_text=f"本群暂未找到「{query}」的发言记录。", error="not_found")
        uid, name = match
    else:
        uid, name = ctx.actor.user_id, ctx.actor.display_name

    rows = _load_group_messages(ctx, sender_id=uid, limit=80)
    if len(rows) < 2:
        return ToolResult(ok=False, display_text=f"「{name}」在本群发言还太少（{len(rows)}条），多水几句再画吧！", error="too_few")

    samples = "\n".join(f"- {r['content']}" for r in rows)[-4500:]
    resp = ctx.provider.chat(
        instructions=(
            "你是群聊娱乐画像师。根据下面这位群友在本群的历史发言，写一份轻松幽默、友善不冒犯的群友画像："
            "给出 2-3 个有趣头衔 + 一段 100 字以内的发言风格素描。严禁虚构事实，不要攻击或贬低。"
        ),
        messages=[{"role": "user", "content": f"群友「{name}」在本群的发言样本：\n{samples}"}],
        tools=(),
        timeout_s=30.0,
    )
    text = resp.content.strip() or "画像生成为空，稍后再试。"
    msg = f"🪪 群友画像 · {name}\n{text}"
    return ToolResult(ok=True, display_text=msg, llm_summary=msg)


def register_analytics_tools(registry: ToolRegistry) -> None:
    specs = (
        ToolSpec(
            name="group_summary",
            commands=("/总结", "/summary"),
            scopes=("group",),
            expose_to_llm=True,
            expensive=True,
            help_group="群聊",
            help_usage="/总结 [条数|今日|本周]",
            help_desc="AI 提炼本群近期聊天要点",
            description="总结本群今天、本周或最近 N 条聊天记录的核心话题与结论。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "period": {"type": "string", "description": "今日、本周，或条数如 '50'"}
                },
                "additionalProperties": False,
            },
            handler=_h_summary,
        ),
        ToolSpec(
            name="group_wordcloud",
            commands=("/词云", "/wordcloud"),
            scopes=("group",),
            expose_to_llm=True,
            expensive=True,
            help_group="群聊",
            help_usage="/词云 [今日|本周]",
            help_desc="生成本群高频词汇词云图",
            description="生成本群今日或本周高频词词云 PNG 图片并自动附带发送到群里。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "period": {"type": "string", "enum": ["今日", "本周"], "description": "统计周期"}
                },
                "additionalProperties": False,
            },
            handler=_h_wordcloud,
        ),
        ToolSpec(
            name="member_profile",
            commands=("/画像", "/profile"),
            scopes=("group",),
            expose_to_llm=True,
            expensive=True,
            help_group="群聊",
            help_usage="/画像 [群友昵称]",
            help_desc="基于本群发言生成趣味人物画像",
            description="基于某位群友在本群的历史发言生成幽默友善的娱乐画像（留空则画发言人自己）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "可选：要画像的群友昵称"}
                },
                "additionalProperties": False,
            },
            handler=_h_profile,
        ),
    )
    for s in specs:
        registry.register(s)
