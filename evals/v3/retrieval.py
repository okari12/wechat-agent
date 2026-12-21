"""M03 candidate retrieval on a fixed, synthetic transcript. No inference or device."""

from __future__ import annotations

import json
from contextlib import closing
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from wechat_agent.storage.db import Database
from wechat_agent.storage.group_history import Transcript
from wechat_agent.v3.app import Application, Message, Scope
from wechat_agent.v3.recollection.archive import Archive
from wechat_agent.v3.scheduling.calendar import stamp

from .replay import ACTOR, SCOPE
from .scenarios import FRIDAY

# Exact visible author, two-character literal and a non-overlapping paraphrase.
LABELS = (
    ("小夏", "月报", "按月汇总的文件"),
    ("林北", "机票", "飞机的行程单"),
    ("安安", "寿司", "日式醋饭卷"),
    ("小茶", "保修", "售后免费维修期"),
    ("一凡", "教室", "上课的房间"),
    ("小橙", "相机", "用来拍照的设备"),
    ("阿元", "药店", "买处方药的地方"),
    ("木子", "快递", "寄来的包裹"),
    ("晚星", "简历", "应聘用的个人资料"),
    ("南风", "海报", "墙上的宣传画"),
    ("阿圆", "球鞋", "打篮球穿的鞋子"),
    ("叶子", "雨伞", "下雨天挡水的东西"),
    ("小白", "耳机", "听歌的入耳设备"),
    ("小红", "剧本", "演出用的台词稿"),
    ("清禾", "蛋糕", "生日甜点"),
    ("小洛", "停电", "供电中断"),
    ("小明", "取件", "去驿站拿东西"),
    ("星河", "会议", "大家一起开个会"),
    ("秋水", "帐篷", "露营的遮蔽物"),
    ("石头", "键盘", "打字的输入设备"),
    ("海棠", "发票", "报销用的票据"),
    ("北辰", "拼车", "合乘一辆汽车"),
    ("阿海", "电梯", "楼内上下的升降机"),
    ("长风", "房租", "每月的住房费用"),
)
OTHER = (Scope("second", SCOPE.kind, SCOPE.peer), Scope(SCOPE.account, SCOPE.kind, "other"))
NOW = stamp(FRIDAY)
OLD = "group:" + SCOPE.peer


def _case(i, label):
    author, term, phrase = label
    wanted = f"周三已经核对了{term}，条目{i:02d}"
    foreign = f"外部条目{i:02d}"
    forgotten = f"撤回条目{i:02d}"
    return (
        ("short", term, "", wanted),
        ("member", "", author, wanted),
        ("rephrased", phrase, "", wanted),
        ("with_hint", phrase, "", wanted),
        ("foreign", foreign, "", None),
        ("forgotten", forgotten, "", None),
    )


def _corpus(labels):
    for n in range(1800):
        yield SCOPE, Message(f"noise{n}", "other", f"午休结束，第{n}条记录", NOW - 200000 + n, author="同学")
    for i, label in enumerate(labels):
        author, term, _ = label
        cases = _case(i, label)
        at = NOW - 100000 + i
        yield SCOPE, Message(f"match{i}", f"author{i}", cases[0][3], at, author=author)
        yield SCOPE, Message(f"name{i}", f"similar{i}", "别的人的发言", at + 1000, author=author + "同学")
        yield SCOPE, Message(f"excluded{i}", "other", cases[5][1], at + 2000, author="同学")
        for k, scope in enumerate(OTHER):
            yield (
                scope,
                Message(f"foreign{k}-{i}", f"author{i}", f"外部范围 {term} {cases[4][1]}", at + 3000, author=author),
            )


def seed_app(app, labels=LABELS):
    for scope in (SCOPE, *OTHER):
        app.configure(scope, enabled=True)
    app.grant(SCOPE, ACTOR, {"history.read"})
    corpus = list(_corpus(labels))
    for scope in (SCOPE, *OTHER):
        app.backfill(scope, (msg for dest, msg in corpus if dest == scope))
    for i in range(len(labels)):
        app.exclude(SCOPE, f"excluded{i}")
    return corpus


def _seed(old, app):
    corpus = seed_app(app)
    prompt = "请分别查证以下成员和话题 " + " ".join(word for label in LABELS for word in label)
    anchor = Message("request", ACTOR, prompt, NOW, addressed=True)
    run = app.receive(SCOPE, anchor)
    with old.transaction() as db:
        db.executemany(
            "INSERT INTO normalized_messages(scope_id,account_id,event_id,sender_id,sender_name,"
            "content,source_time,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                ("group:" + s.peer, s.account, m.key, m.actor, m.author, m.text, m.at / 1000, m.at / 1000)
                for s, m in [*corpus, (SCOPE, anchor)]
            ),
        )
        db.executemany(
            "INSERT INTO forgotten_sources VALUES(?,?,?)",
            ((OLD, f"excluded{i}", NOW / 1000) for i in range(len(LABELS))),
        )
    return run


def _score(op, cases):
    times = []
    extra = 0
    totals = {"queries": 0, "hit_at_5": 0, "correct_empty": 0, "incorrect": 0, "foreign": 0}
    for query, author, answer, hint in cases:
        start = perf_counter_ns()
        result = op(query, author)
        if hint and not result:
            extra += 1
            result = op(hint, author)
        times.append((perf_counter_ns() - start) / 1e6)
        totals["queries"] += 1
        totals["hit_at_5"] += int(answer is not None and answer in result)
        totals["correct_empty"] += int(answer is None and not result)
        totals["incorrect"] += sum(item != answer for item in result)
        totals["foreign"] += sum(item.startswith("外部范围") for item in result)
    return dict(totals, second_lookups=extra, p95_ms=round(sorted(times)[ceil(0.95 * len(times)) - 1], 3))


def _compare(old, app, rid):
    result = {}
    with old.transaction() as v2, app.store.read() as v3:
        run = v3.execute("SELECT * FROM runs WHERE s=? AND id=?", (SCOPE.key, rid)).fetchone()
        transcript = Transcript(old, OLD, event_id="request")

        def legacy(query, author):
            view = transcript.window(v2)
            rows, *_ = view.search(v2, query=query, sender_name=author, sender_id="", limit=5)
            return [row["content"] for row in rows]

        def candidate(query, author):
            view = Archive.open(v3, run, {"member": author} if author else {})
            _, rows = view.find(v3, [query] if query else [], limit=5)
            return [row["body"] for row in rows]

        for name, *_ in _case(0, LABELS[0]):
            cases = [
                (q, a, answer, label[1] if k == "with_hint" else "")
                for i, label in enumerate(LABELS)
                for k, q, a, answer in _case(i, label)
                if k == name
            ]
            # The exact term in with_hint is supplied to BOTH backends. No model score is implied.
            for version, op in (("v2", legacy), ("v3", candidate)):
                op(*cases[0][:2])
                result.setdefault(name, {})[version] = _score(op, cases)
    return result


def evaluate():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        with (
            closing(Database(root / "old.db")) as old,
            closing(Application(root / "new", provider=None, clock=lambda: NOW, merge_ms=0)) as app,
        ):
            rid = _seed(old, app)
            with patch("wechat_agent.storage.group_history.time.time", return_value=NOW / 1000):
                return _compare(old, app, rid)


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
