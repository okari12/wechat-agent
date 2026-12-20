"""Group reports, history, word clouds and data charts share the same rendering fallback."""

import re

from .. import charts, cloud, evidence, reminder_time
from ..assets import render_image
from ..calendar import PERIODS
from ..contracts import Rejected
from ..execution.tools import schema
from ..report_sharing import check_shared
from ..reporting import build_report, require_source
from ..reports import as_text
from ..skills import Handler, Skill
from ..storage import trace
from ..submission import Reply

REPORTS = Skill(
    "group_insights",
    "按时间范围复盘群聊、提取待办或把已有报告做成长图。只处理本次请求。",
    ("report", "render"),
    '总结本群时用 {"action":"report","period":"previous_week","format":"text"}。'
    "period 选 today、yesterday、this_week、previous_week、rolling_week、this_month、previous_month，format 选 text 或 image。"
    '指定最近若干条用 period=recent 加 count（1 到 1000），要求列出待办加 "focus":"tasks"。'
    '复用刚才的报告做长图用 {"action":"render","theme":"paper"}。'
    "上周为完整自然周，本周为从周一到现在，近七天为滚动七天。"
    "只换样式时用 render，可选 paper 或 ink。请求重新统计时用 report。"
    "用户要求定期发群报时不能用一次报告代替。",
)


ARCHIVE = Skill(
    "archive",
    "查本群原话、讨论经过与结论，或做词云、统计和发言画像。",
    ("history", "recall", "stats", "profile", "wordcloud"),
    '查本群具体原话、谁提过某词用 {"action":"history","keyword":"原文词语"}，'
    '问旧事的原因、结论与变化用 {"action":"recall","keyword":"原文词语","related":["相关说法"]}。'
    '指定日期的词云用 {"action":"wordcloud","period":"today"}。按刚才群报再做词云用 {"action":"wordcloud","source":"report"}。'
    '群活跃榜用 {"action":"stats"}，发言画像用 {"action":"profile","member":"昵称"}。'
    "时间同群报，还可指定 previous_month、all 或 date 为 YYYY-MM-DD。"
    "history 与 recall 可以加 member 限定成员。keyword 只填问题中出现的短词。"
    "引用消息查原话时用 history，可不填 keyword，系统只查被引用的消息。"
    "related 是最多三个同义线索。date 和 period 二选一。画像只分析群内表现，不记成偏好。",
)


CHARTS = Skill(
    "charts",
    "用当前消息里的成对数据画条形图或折线图。参数见详情。",
    ("chart",),
    '仅用当前消息自带的数值画新图用 {"action":"chart","kind":"bar","points":[["周一",8],["周二",3]]}。'
    "折线图用 line。可选 title 和 unit 必须逐字来自请求。群报、群统计和已有总结转长图另走群报。"
    "按原文顺序提取 2 至 12 对名称和数值。每对的名称紧挨数值之前。保留正负号，百分比设置 unit 为 %。"
    "无法确定数据或单位时先询问，不编造数字、代码、文件名和目标。",
)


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
    return Reply(
        "" if report_id else text,
        asset=path,
        report_id=report_id,
        derived=not report_id,
    )


def _history(app, run, args):
    if args["action"] == "wordcloud":
        text, draw = cloud.prepare(app, run, args)
        return _illustration(app, draw, text) if draw else Reply(text, derived=True)
    return Reply(evidence.read(app, run, args), derived=True)


def _chart(app, run, args):
    data = charts.prepare(app, run, args)
    return _illustration(app, lambda: charts.draw(data), data.table(), chart=True)


def _report(app, run, args):
    if args["action"] == "render":
        require_source(app, run)
    report, rid = build_report(app.store, app.clock, app.infer, run, args)
    if report is None:
        return Reply(
            report_id=rid,
            shared=True,
            on_commit=lambda db, current, now: check_shared(db, current, rid),
        )
    text = as_text(report)
    if report["total"] and (
        args["action"] == "render" or args.get("format") == "image"
    ):
        return _illustration(
            app,
            lambda: app.renderer(report, args.get("theme", "paper")),
            text,
            report_id=rid,
        )
    return Reply(text=text, report_id=rid)


CHARTS_HANDLER = Handler(
    CHARTS,
    prepare=_chart,
    requires=("charts.draw",),
    examples=("按这组数据画折线图，周一 8，周二 3",),
)


REPORTS_HANDLER = Handler(
    REPORTS,
    prepare=_report,
    requires=("history.read",),
    group_only=True,
    examples=("总结上周，最后列待办，再做成长图",),
)


ARCHIVE_HANDLER = Handler(
    ARCHIVE,
    prepare=_history,
    requires=("history.read",),
    group_only=True,
    examples=("再做一张词云",),
)


def publication(body, data):
    """An explicit audience, calendar window and delivery format constrain a group export."""
    if re.search("其他群|别的群|另一个群|私聊|私信|只发给我|不要发到群里", body):
        raise Rejected("report_audience")
    period = data.get("period")
    if period not in PERIODS:
        raise Rejected("invalid_period")
    windows = {"previous_week": "上周", "this_week": "本周", "previous_month": "上月", "this_month": "本月",
             "today": "今日", "yesterday": "昨日", "rolling_week": "近七天"}
    dated = body.replace("上个月", "上月").replace("今天", "今日").replace("昨天", "昨日")
    if any(w in dated and k != period for k, w in windows.items()):
        raise Rejected("invalid_period")
    if ("词云" in body and data.get("format") != "wordcloud"
            or "长图" in body and data.get("format") != "image"):
        raise Rejected("invalid_arguments")


def spec():
    return schema("group_report", "立即发布本群报告，不能代替未来日程。",
        {"period": {"type": "string", "enum": list(PERIODS)}, "format": {"type": "string", "enum": ["text", "image", "wordcloud"]}})


def output(body, args):
    if any(w in body for w in ("暂停", "取消", "改到", "跳过", "停止")):
        raise Rejected("stale_job")
    publication(body, args)
    if args.keys() != {"period", "format"} or any(not reminder_time._DATE.fullmatch(t) for t in reminder_time._intervals(body)):
        raise Rejected("invalid_arguments")
    if args["format"] == "wordcloud":
        return {"action": "wordcloud", "period": args["period"]}
    if args["format"] not in ("text", "image"):
        raise Rejected("invalid_arguments")
    return dict(args, action="report")
