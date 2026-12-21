"""Scope-local numbered quotations. A citation and a custom entry are different data."""
from __future__ import annotations

import re

from ..contracts import Rejected
from ..intake.burst import evidence
from ..persistence.runtime import inputs
from ..persistence.storage import capabilities, invalidate
from ..recollection.archive import authorize
from ..reporting.reports import clean
from ..scheduling.calendar import display


def _collect(db, run, args, event):
    s, ref = run["s"], event["reply_to"]
    if set(args) - {"action", "text"} or ("text" in args and ref):
        raise Rejected("invalid_arguments")
    custom = "text" in args
    if custom:
        value = args["text"]
        if not isinstance(value, str) or value not in event["body"]:
            raise Rejected("invalid_quote")
        key = evidence(event, value)
    else:
        # A missing explicit quote must not accidentally collect a different person's sentence.
        row = db.execute(
            "SELECT key,body FROM events WHERE s=? AND seq<=? AND at<=? AND NOT excluded "
            "AND NOT request AND category='text' AND kind='text' AND (?='' OR key=?) "
            "ORDER BY at DESC,seq DESC LIMIT 1", (s, run["through_seq"], run["anchor"], ref, ref),
        ).fetchone()
        if not row:
            raise Rejected("missing_quote")
        key, value = row
    if not value or clean(value, 240) != value:
        raise Rejected("invalid_quote")
    prior = db.execute("SELECT number FROM quotes WHERE s=? AND source=? AND active", (s, key)).fetchone()
    if prior:
        return f"这句已经收藏过了，编号 {prior[0]}。"
    number = db.execute("SELECT coalesce(max(number),0)+1 FROM quotes WHERE s=?", (s,)).fetchone()[0]
    db.execute("INSERT INTO quotes VALUES(?,?,?,?,1)", (s, number, key, value if custom else ""))
    return ("已收藏自定义文案" if custom else "已收藏原话") + f"，编号 {number}。"


def handle(db, run, args, now):
    action, s, actor = args["action"], run["s"], run["actor"]
    authorize(db, s, actor)
    event = inputs(db, run)[-1]
    if action == "collect":
        return _collect(db, run, args, event)
    if action == "remove_quote":
        number = args.get("number")
        if (set(args) != {"action", "number"} or type(number) is not int or not 0 < number <= 2**63-1
                or str(number) not in re.findall(r"\d+", event["body"]) or "quotes.manage" not in capabilities(db, s, actor)):
            raise Rejected("invalid_arguments")
        if not db.execute("UPDATE quotes SET active=0,custom='' WHERE s=? AND number=? AND active",
                          (s, number)).rowcount:
            raise Rejected("missing_quote")
        invalidate(db, s)
        return f"已删除本群编号 {number} 的金句。"

    base = (" FROM quotes q JOIN events e ON q.s=e.s AND q.source=e.key "
            "WHERE q.s=? AND q.active AND NOT e.excluded AND e.seq<=? AND e.at<=?")
    params = (s, run["through_seq"], run["anchor"])
    if action == "quote_rank" and set(args) == {"action"}:
        rows = db.execute(
            "SELECT author,n FROM (SELECT e.author,count(*) OVER (PARTITION BY e.actor) n,"
            "row_number() OVER (PARTITION BY e.actor ORDER BY e.at DESC,e.seq DESC) rn" +
            base + " AND q.custom='') WHERE rn=1 ORDER BY n DESC,author LIMIT 10", params,
        ).fetchall()
        return "\n".join(f"{i}. {clean(r[0], 16) or '群友'}  {r[1]} 条" for i, r in enumerate(rows, 1)) or "还没有收藏原话。"
    if action != "quotes" or set(args) - {"action", "keyword"}:
        raise Rejected("invalid_arguments")
    word = args.get("keyword", "")
    if not isinstance(word, str) or clean(word, 48) != word or word not in event["body"]:
        raise Rejected("invalid_keyword")
    rows = db.execute(
        "SELECT q.number,q.custom,e.author,e.at,e.body" + base +
        " AND instr(lower(coalesce(nullif(q.custom,''),e.body)),lower(?)) ORDER BY q.number DESC LIMIT 5",
        (*params, word),
    ).fetchall()
    lines = []
    for number, custom, author, at, text in rows:
        label = "自定义文案" if custom else clean(author, 16) or "群友"
        lines.append(f"编号 {number}  {label} · {display(at)}\n{custom or text}")
    return "\n\n".join(lines) or "没有找到相应的金句。"
