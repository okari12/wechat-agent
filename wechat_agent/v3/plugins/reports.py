"""Group reports, history, word clouds and data charts share the same rendering fallback."""

import re

from ..context import evidence
from ..contracts import Rejected
from ..execution.submission import Reply
from ..execution.tools import choice, schema
from ..host.skills import Handler, Skill
from ..persistence.storage import trace
from ..reporting import charts, cloud
from ..reporting.reports import as_text
from ..reporting.service import build_report, require_source
from ..reporting.sharing import check_shared
from ..scheduling import reminder_time
from ..scheduling.calendar import PERIODS
from ..workspace.assets import render_image

REPORTS = Skill("group_insights", "群报与待办", ("report", "render"))


ARCHIVE = Skill("archive", "群聊历史与统计", ("history", "recall", "stats", "profile", "wordcloud"))


CHARTS = Skill("charts", "图表", ("chart",))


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
    return schema("group_report", "本次回复发布一份本群报告，返回暂存状态。",
        {"period": choice("统计周期。", PERIODS), "format": choice("文字、长图或词云。", ["text", "image", "wordcloud"])})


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
