"""Live limits for the existing reserve/settle path. Keep provider references intact."""
from dataclasses import replace
from decimal import Decimal
import json
import re
import time

from wechat_agent.billing import Billing, YUAN

from .diagnostics import known
from .policies import check_version, version
from .server import PublicError

_KEY = "settings:online_budget"
_PERIODS = ("daily", "monthly")


def _money(n):
    return format((Decimal(n) / YUAN).normalize(), "f")


def _limits(values):
    return {k:_money(n) for k,n in zip(_PERIODS, values) if n is not None}


def _validate(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,9})?", raw) or Decimal(raw) > 10**9:
        raise PublicError("预算须为非负人民币金额，最多九位小数")
    return raw


def _read(rt, c):
    row = c.execute("SELECT value FROM kv_state WHERE key=?", (_KEY,)).fetchone()
    if not row:
        return Billing(rt.db, rt.config).limits, False
    data = json.loads(row[0])
    cfg = replace(rt.config, budget_daily=data["daily"], budget_monthly=data["monthly"],
                  group_budgets=json.dumps(data["groups"]))
    return Billing(rt.db, cfg).limits, True


def restore(rt):
    with rt.db.read() as c:
        limits, overridden = _read(rt, c)
        if overridden:
            rt.billing.limits = limits


def _view(c, limits, overridden):
    groups = {r[0]:_limits(limits[r[0]]) for r in c.execute(
        "SELECT scope_id FROM scopes WHERE scope_type='group'") if r[0] in limits}
    return version(dict(**_limits(limits[""]), groups=groups, overridden=overridden))


def _store(rt, c, args, original):
    if args.keys() == {"revision", "reset"} and args["reset"] is True:
        c.execute("DELETE FROM kv_state WHERE key=?", (_KEY,))
        return
    if args.keys() != {"revision", "daily", "monthly", "groups"} or not isinstance(args["groups"], dict):
        raise PublicError("请提交完整的预算设置")
    # Preserve configured groups not yet synchronized to the current desktop.
    visible = {r[0] for r in c.execute("SELECT scope_id FROM scopes WHERE scope_type='group'")}
    groups = {k[6:]:_limits(v) for k,v in original.items() if k.startswith("group:") and k not in visible}
    for key, caps in args["groups"].items():
        row = known(c, key, group=True)
        if not isinstance(caps, dict) or not caps or not caps.keys() <= set(_PERIODS):
            raise PublicError("请检查该群每日或每月的预算")
        groups[row["conversation_id"]] = {k:_validate(v) for k,v in caps.items()}
    data = dict(daily=_validate(args["daily"]), monthly=_validate(args["monthly"]), groups=groups)
    c.execute("INSERT OR REPLACE INTO kv_state(key,value,updated_at) VALUES(?,?,?)",
              (_KEY, json.dumps(data, sort_keys=True), time.time()))


def budget(rt, args):
    # Keep the same DB lock until committed limits are visible to the next reservation.
    with rt.db.read() as c:
        if not args:
            return _view(c, *_read(rt, c))
        if c.in_transaction:
            raise PublicError("请单独提交预算设置")
        with rt.db.transaction():
            original, overridden = _read(rt, c)
            check_version(_view(c, original, overridden), args)
            _store(rt, c, args, original)
            limits, overridden = _read(rt, c)
            result = _view(c, limits, overridden)
        rt.billing.limits = limits
        return result


def report(rt, args):
    period = args.get("period", "今天")
    by = args.get("by", "")
    if period not in ("今天", "本月") or by not in ("", "会话", "人设", "日期", "消息"):
        raise PublicError("请选择可用的费用范围")
    return dict(text=rt.billing.command(f"/费用 {period} {by}"))
