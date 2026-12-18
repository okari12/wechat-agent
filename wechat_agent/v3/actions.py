"""Action registry. Slow preparation happens before the short, checked commit."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import charts, cloud, conversation, evidence, features, jobs, media, memory, quotes, share_media, share_sources, shares, speech, stickers, vision, voice
from .agent import Skill
from .assets import render_image
from .calendar import local
from .contracts import Rejected, digest
from .reporting import build_report, require_source
from .storage import capabilities, policy, trace
from .reports import as_text
from .skills import (ARCHIVE, CHARTS, DIALOGUE, FORTUNE, IMAGE_HISTORY, MEMORY, QUOTES, QUOTE_MANAGEMENT, REPORTS,
                     SCHEDULES, SEARCH, SHARED_MEMORY, SHARES, SHARE_MEDIA, SPEAK, STICKERS, TRANSCRIBE, VISION)


@dataclass(frozen=True)
class Reply:
    text: str = ""
    asset: str = ""
    report_id: str = ""
    derived: bool = False
    kind: str | None = None
    attachments: tuple = ()
    on_commit: Callable | None = None


@dataclass(frozen=True)
class Handler:
    skill: Skill
    prepare: Callable | None = None
    change: Callable | None = None
    expand: Callable | None = None
    requires: tuple[str, ...] = ()
    group_only: bool = False
    when: Callable | None = None
    examples: tuple[str, ...] = ()
    enabled_with: tuple[str, ...] = ()


def _illustration(app, draw, text, *, chart=False, report_id=""):
    """Record rendering problems separately from the receipt of the text alternative."""
    try:
        path = render_image(app.store.root, draw(), chart=chart)
    except Rejected:
        raise
    except (OSError, ImportError, ValueError) as exc:
        if isinstance(exc, ImportError):
            code = "missing_renderer"
        elif exc.args == ("missing_font",):
            code = "missing_font"
        elif exc.args in (("report_too_long",), ("chart_too_wide",)):
            code = "render_limit"
        else:
            code = "render_failed"

        def record(db, run, now):
            trace(db, run["s"], run["id"], "render", code, now)

        if report_id:
            text = "长图暂时无法生成，先发文字版。\n" + text
        return Reply(text, report_id=report_id, derived=not report_id, on_commit=record)
    return Reply("" if report_id else text, asset=path, report_id=report_id, derived=not report_id)


def _history(app, run, args):
    if args["action"] == "wordcloud":
        text, draw = cloud.prepare(app, run, args)
        return _illustration(app, draw, text) if draw else Reply(text, derived=True)
    return Reply(evidence.read(app, run, args), derived=True)


def _chart(app, run, args):
    data = charts.prepare(app, run, args)
    return _illustration(app, lambda: charts.draw(data), data.table(), chart=True)


def _transcribe(app, run, args):
    if set(args) != {"action"}:
        raise Rejected("invalid_arguments")
    return Reply("语音转写\n" + speech.transcript(app, run, quote=True), derived=True)


def _sticker(app, run, args):
    text, asset = stickers.read(app, run, args)
    return Reply(text=text, asset=asset, derived=True)


def _share(app, run, args):
    result = shares.read(app, run, args)
    if isinstance(result, str):
        return Reply(result, derived=True)
    return Reply(result.text, derived=True, attachments=result.parts)


def _inspect(app, run, args):
    if args["action"] == "image_history":
        return Reply(vision.history(app, run, args), derived=True)
    text, note = vision.read(app, run, args)
    return Reply(text, derived=True, on_commit=note.save if note else None)


def _report(app, run, args):
    if args["action"] == "render":
        require_source(app, run)
    report, rid = build_report(app.store, app.clock, app.infer, run, args)
    text = as_text(report)
    if report["total"] and (args["action"] == "render" or args.get("format") == "image"):
        return _illustration(app, lambda: app.renderer(report, args.get("theme", "paper")), text, report_id=rid)
    return Reply(text=text, report_id=rid)


def _schedule(db, run, args, now):
    return Reply(jobs.change(db, run["s"], run["actor"], args, now, anchor=run["anchor"]))


def _quotes(db, run, args, now):
    return Reply(quotes.handle(db, run, args, now), derived=args["action"] != "remove_quote")


def _memory(db, run, args, now):
    return Reply(memory.change(db, run, args, now), derived=args["action"] == "memories")


def _fortune(db, run, args, now):
    if set(args) != {"action"}:
        raise Rejected("invalid_arguments")
    day = local(run["anchor"]).date().isoformat()
    value = int(digest(day, run["s"], run["actor"])[:12], 16)
    suggestions = ("散步时留意一棵没见过的树", "和老朋友聊两句", "给自己留十分钟听歌",
                   "给喜欢的书折一张书签", "把想做的小事提前一点", "换条路看看今天的街景")
    return Reply(f"{day} 今日好运值 {value % 100 + 1} / 100。{suggestions[(value//100) % len(suggestions)]}。仅供娱乐。")


def _dialogue(app, run, args):
    if (args["action"] == "answer" and set(args) == {"action", "text"}
            and run["request_key"].startswith("event:")):
        return Reply(args["text"], derived=True)
    if set(args) != {"action"}:
        raise Rejected("invalid_arguments")
    if args["action"] in ("answer", "speak"):
        explicit = args["action"] == "speak"
        direct = run["request_key"].startswith("voice:")
        if explicit or direct:
            text, asset = speech.reply(app, run)
            return Reply(text, asset, derived=True, kind="voice" if asset else None)
        return Reply(conversation.answer(app, run), derived=True)
    return None


def _control(db, run, args, now):
    if args["action"] == "reset":
        return Reply(conversation.reset(db, run))
    raise Rejected("invalid_arguments")


def _can_read(db, s):
    return bool(share_sources.settings(db, s))


def _can_search(db, s):
    web = share_sources.settings(db, s)
    return bool(web and web["search"])


HANDLERS = (
    Handler(FORTUNE, change=_fortune, examples=("今天运气怎么样",)),
    Handler(DIALOGUE, prepare=_dialogue, change=_control, examples=("我们重新聊吧",)),
    Handler(CHARTS, prepare=_chart, requires=("charts.draw",), examples=("按这组数据画折线图，周一 8，周二 3",)),
    Handler(TRANSCRIBE, prepare=_transcribe, when=lambda db, s: voice.enabled(db, s, "input"),
            examples=("把我引用的这条语音转成文字",)),
    Handler(SPEAK, prepare=_dialogue, enabled_with=("dialogue",), when=lambda db, s: voice.enabled(db, s, "output"),
            examples=("用语音和我打个招呼",)),
    Handler(STICKERS, prepare=_sticker, when=media.enabled, examples=("你有哪些表情",)),
    Handler(SHARE_MEDIA, prepare=_share, requires=("links.read", "links.media"),
            when=share_media.enabled, enabled_with=("shares",), examples=("帮我看看这篇分享里的视频画面",)),
    Handler(SHARES, prepare=_share, requires=("links.read",), when=_can_read, examples=("帮我读一下刚才的分享卡片",)),
    Handler(SEARCH, prepare=_share, requires=("web.search",), when=_can_search,
            examples=("公开搜索这个项目的最新发布",)),
    Handler(VISION, prepare=_inspect, requires=("media.read",), when=media.enabled,
            examples=("看看我刚才发的图，或者转发记录第十张",)),
    Handler(IMAGE_HISTORY, prepare=_inspect, requires=("media.read", "history.read"), group_only=True,
            enabled_with=("vision", "archive"), when=media.enabled),
    Handler(REPORTS, prepare=_report, requires=("history.read",), group_only=True,
            examples=("总结上周，最后列待办，再做成长图",)),
    Handler(ARCHIVE, prepare=_history, requires=("history.read",), group_only=True, examples=("再做一张词云",)),
    Handler(QUOTES, change=_quotes, requires=("history.read",), group_only=True, examples=("翻一句关于周会的金句",)),
    Handler(QUOTE_MANAGEMENT, change=_quotes, requires=("history.read", "quotes.manage"), group_only=True,
            enabled_with=("quotes",)),
    Handler(SCHEDULES, change=_schedule, examples=("半小时后提醒我发月报", "看看我的日程")),
    Handler(MEMORY, change=_memory, expand=lambda db, run: memory.candidates(db, run, shared=False),
            examples=("记住我喜欢短回复",)),
    Handler(SHARED_MEMORY, change=_memory, expand=lambda db, run: memory.candidates(db, run, shared=True),
            requires=("memory.manage",), group_only=True, examples=("我们群周三复盘，帮忙记下来",)),
)


class Registry:
    def __init__(self, handlers=HANDLERS, *, availability=None):
        self.availability = availability or {}
        self.skills = tuple(handler.skill for handler in handlers)
        self.handlers = {h.skill.name: h for h in handlers}
        self.actions = {a: h for h in handlers for a in h.skill.actions}
        self.expansions = {h.skill.name: h.expand for h in handlers if h.expand}
        if any(not (h.prepare or h.change) for h in handlers):
            raise ValueError("invalid_handler")

    def _allowed(self, db, s, handler, group, grants, switches):
        names = (handler.skill.name, *handler.enabled_with)
        return (all(switches.get(k, k not in features.OPTIONAL) for k in names)
                and all(self.availability[k]() for k in names if k in self.availability)
                and (not handler.group_only or group)
                and all(k in grants for k in handler.requires)
                and (not handler.when or handler.when(db, s)))

    def visible(self, db, run):
        s = run["s"]
        group = policy(db, s)["kind"] == "group"
        switches = features.flags(db, s)
        grants = capabilities(db, s, run["actor"])
        return {k for k, h in self.handlers.items() if self._allowed(db, s, h, group, grants, switches)}, grants

    def require(self, db, run, action):
        if action == "clarify":
            return
        h = self.actions.get(action)
        s = run["s"]
        grants = capabilities(db, s, run["actor"])
        if share_sources.automatic(run):
            settings = share_sources.settings(db, s)
            if action != "read_share" or not settings or not settings["auto"]:
                raise Rejected("skill_disabled")
            grants.add("links.read")
        if not h or not self._allowed(db, s, h, policy(db, s)["kind"] == "group", grants, features.flags(db, s)):
            raise Rejected("skill_disabled")

    def help(self, db, run):
        visible, grants = self.visible(db, run)
        examples = [line for k, h in self.handlers.items() if k in visible for line in h.examples]
        if "schedules" in visible:
            if "schedule.repeat" in grants:
                examples.append("每个月4号提醒发月报")
            if "group_insights" in visible and "schedule.report" in grants:
                examples.append("每周五晚上九点发本群周报")
        return "\n".join(["可以直接和我聊，也可以这样说", *("· " + line for line in examples)])

    def prepare(self, app, run, args):
        action = args["action"]
        if action == "clarify":
            if not args.get("reason"):
                raise Rejected("clarify")
            return None
        handler = self.actions[action]
        return handler.prepare(app, run, args) if handler.prepare else None

    def apply(self, db, run, args, now, prepared):
        action = args["action"]
        if action == "clarify":
            candidates = jobs.change(db, run["s"], run["actor"], {"action": "list"}, now)
            return Reply("你想改哪一条？可以告诉我编号。\n" + candidates)
        self.require(db, run, action)
        if action == "help":
            return Reply(self.help(db, run))
        reply = prepared or self.actions[action].change(db, run, args, now)
        if reply.on_commit:
            reply.on_commit(db, run, now)
        if reply.report_id:
            db.execute("UPDATE runs SET report_id=? WHERE s=? AND id=?", (reply.report_id, run["s"], run["id"]))
        if reply.derived:
            db.execute("INSERT INTO derived_outputs VALUES(?,?,?)", (run["s"], run["id"], action))
        return reply
