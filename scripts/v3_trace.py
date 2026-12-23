"""Read-only V3 trace. No application startup, database upgrade, model or device access."""
import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechat_agent.v3.activity.diagnostic_codes import DELIVERY_CAUSES, attempt
from wechat_agent.v3.activity.trace_detail import packed
from wechat_agent.v3.context.excerpts import clean
from wechat_agent.v3.contracts import digest
from wechat_agent.v3.policy.egress import SENSITIVE, public_text, redact

RUNS = """SELECT r.*,e.seq,e.author,e.body,e.excluded,d.name FROM runs r
LEFT JOIN events e ON e.s=r.s AND e.key=r.event LEFT JOIN directory_rooms d ON d.s=r.s """
INPUTS = """SELECT s,run,event FROM fragments UNION ALL SELECT s,run,source FROM bound_inputs
UNION ALL SELECT s,run,event FROM amendments"""


def label(raw, limit=40):
    value = public_text(raw or "")
    if SENSITIVE.search(value) or redact(value) != value:
        return "[已隐藏]"
    return "".join(c for c in clean(raw, limit) if c.isprintable())


def show(db, run, verbose):
    s, rid, start = run["s"], run["id"], run["anchor"]
    key = s, rid
    lines = [(start, f"runs {rid} rev={run['revision']}")]
    states = []
    stamps = {}
    for row in db.execute("SELECT * FROM trace WHERE s=? AND run=? ORDER BY seq", key):
        detail = json.loads(dict(row).get("detail") or "{}")
        if "step" in detail:
            stamps[detail.get("revision"), detail["step"]] = row["at"]
        usage = f" tokens={row['tokens_in']}/{row['tokens_out']}" if row["tokens_in"] or row["tokens_out"] else ""
        actor = " [fast_ds]" if detail.get("actor") == "fast_ds" else ""
        lines.append((row["at"], f"trace{actor} {row['stage']}/{row['code']}{usage} " + (packed(detail) if detail else "")))
    for out in db.execute("SELECT id,part,kind,state,fallback_reason FROM outbox WHERE s=? AND run=? ORDER BY part", key):
        part = f"#{out['part']} {out['kind']}"
        reasons = [r for r in out["fallback_reason"].split(",") if r in DELIVERY_CAUSES or r == "device_fallback"]
        states.append(" ".join([part, out["state"], *reasons]))
        for row in db.execute("SELECT * FROM attempts WHERE s=? AND item=? ORDER BY number", (s, out["id"])):
            name = f"attempts {part} try={row['number']}"
            lines.append((row["claimed"], name + " claimed"))
            if row["begun"] is not None:
                lines.append((row["begun"], name + " begun"))
            for result, at in db.execute("SELECT result,received FROM receipts WHERE s=? AND attempt=?", (s, row["id"])):
                lines.append((at, name + " " + result))
    elapsed = max(at for at, _ in lines) - start
    room = label(run["name"]) or s[:10]
    who = label(run["author"] or run["actor"], 20)
    if who == "[已隐藏]":
        who = "#" + digest(s, run["actor"])[:8]
    text = "[已排除]" if run["excluded"] else label(run["body"]) if run["event"] else "[定时]"
    stamp = datetime.fromtimestamp(start / 1000).astimezone().isoformat(" ", timespec="milliseconds")
    print(f"{stamp} {rid[:12]} event={run['seq'] or '-'} {room}/{who} {text} "
          f"{run['state']}/{run['reason']} {elapsed}ms model_calls={run['model_calls']} outbox={', '.join(states) or '-'}")
    if not verbose:
        return
    for row in db.execute("SELECT seq,kind,received FROM events WHERE s=? AND (key=? OR key IN "
                          f"(SELECT event FROM ({INPUTS}) WHERE s=? AND run=?))", (s, run["event"], *key)):
        lines.insert(0, (row["received"], f"events #{row['seq']} {row['kind']}"))
    unstamped = []
    for rev, step, tool, code, raw in db.execute(
        "SELECT revision,step,tool,safe_code,attempts FROM diagnostic_steps WHERE s=? AND run=? ORDER BY revision,step", key
    ):
        attempts = [attempt(a.get("provider"), a.get("detail")) for a in json.loads(raw)]
        summary = " ".join(a["provider"] + "/" + a["detail"] for a in attempts)
        msg = f"diagnostic_steps {rev}.{step} {tool} {code} {summary}"
        if (rev, step) in stamps:
            lines.append((stamps[rev, step], msg))
        else:
            unstamped.append(msg)
    for at, line in sorted(lines, key=lambda pair: pair[0]):
        print(f"{at-start:+8d}ms  {line.rstrip()}")
    for line in unstamped:
        print("      --ms ", line.rstrip())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    pick = parser.add_mutually_exclusive_group()
    pick.add_argument("--last", type=int, default=5)
    pick.add_argument("--run", metavar="PREFIX")
    pick.add_argument("--event", type=int, metavar="SEQ")
    args = parser.parse_args(argv)
    if args.last <= 0 or args.run == "":
        parser.error("请指定有效条数或任务前缀")
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if args.run:
            found = db.execute(RUNS + "WHERE substr(r.id,1,?)=? LIMIT 2", (len(args.run), args.run)).fetchall()
            if len(found) != 1:
                parser.error("没有匹配任务或前缀不唯一")
        elif args.event is not None:
            event = db.execute("SELECT * FROM events WHERE seq=?", (args.event,)).fetchone()
            if not event:
                parser.error("没有匹配的入站事件")
            found = db.execute(RUNS + "WHERE r.s=? AND (r.event=? OR r.id IN "
                               f"(SELECT run FROM ({INPUTS}) WHERE s=? AND event=?))",
                               (event["s"], event["key"]) * 2).fetchall()
            if not found:
                print(f"events #{args.event} {event['kind']} 无关联任务")
        else:
            found = db.execute(RUNS + "ORDER BY r.rowid DESC LIMIT ?", (args.last,))
        for run in found:
            show(db, run, args.run is not None or args.event is not None)


if __name__ == "__main__":
    main()
