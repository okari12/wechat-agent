"""Optional M03 experiment. Send only synthetic paraphrases, score locally against held-back events."""

import argparse
import json
from contextlib import closing
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from wechat_agent.v3.app import Application, Message
from wechat_agent.v3.host.turn import Turn
from wechat_agent.v3.hosted.providers import provider_for
from wechat_agent.v3.persistence.runtime import claim_run, finish_run
from wechat_agent.v3.recollection import clues
from wechat_agent.v3.recollection.archive import Archive

from .retrieval import ACTOR, LABELS, NOW, SCOPE, seed_app

# Independent second set, including group operations and multi-character names.
VALIDATION = (
    ("可青", "图书馆", "能借课外书的地方"),
    ("小石", "打印机", "把文档出到纸上的设备"),
    ("年年", "地铁", "地下轨道交通"),
    ("兰风", "充电宝", "随身移动电源"),
    ("李平", "录屏", "录制电脑画面"),
    ("大山", "导航", "开车时的路线指引"),
    ("桃桃", "门禁", "进楼刷卡系统"),
    ("小乐", "班车", "公司接送员工的车"),
    ("阿松", "团建", "团队集体活动"),
    ("星子", "空调", "屋里制冷的机器"),
    ("花花", "订阅", "每个月自动扣费的会员"),
    ("小河", "麦克风", "直播收音用的话筒"),
    ("阿莫", "工牌", "上班戴的身份卡"),
    ("小文", "周报", "每星期一次的工作小结"),
    ("千夏", "投影仪", "墙上放幻灯片的设备"),
    ("阿宇", "复印", "把纸质材料再印一份"),
    ("小江", "调休", "换个工作日补假"),
    ("松果", "仓库", "放货的库房"),
    ("小新", "收据", "收到钱开的凭证"),
    ("小美", "打车", "在手机上叫出租"),
    ("佳木", "群公告", "群里置顶的通知"),
    ("小宁", "白板", "开会画图写字的板子"),
    ("晴天", "存档", "保存游戏进度"),
    ("小林", "网盘", "云端存放文件的地方"),
)


def evaluate(provider, *, validation=False):
    labels = VALIDATION if validation else LABELS
    result = {
        "queries": len(labels),
        "validation": validation,
        "hit_at_5": 0,
        "top_one": 0,
        "incorrect": 0,
        "foreign": 0,
        "missed": [],
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "unavailable": 0,
    }
    times = []
    with (
        TemporaryDirectory() as root,
        closing(Application(Path(root), provider=provider, clock=lambda: NOW, merge_ms=0)) as app,
    ):
        seed_app(app, labels)
        turn = Turn(app.store, app.clock, provider, app.budget, None, None, None)
        for index, (_, _, phrase) in enumerate(labels):
            question = f"之前大家聊过{phrase}吗？"
            rid = app.receive(SCOPE, Message(f"clue{index}", ACTOR, question, NOW, addressed=True))
            with app.store.write() as db:
                run = claim_run(db, NOW)
                if not run or run["id"] != rid:
                    raise AssertionError("missing evaluation request")
                view = Archive.open(db, run, {})
                _, items = view.find(db, [phrase])
            start = perf_counter()
            if not items:
                terms = clues.obtain(turn, run, question, empty=True)
                if terms:
                    with app.store.read() as db:
                        _, items = view.find(db, terms)
            times.append(perf_counter() - start)
            keys = [r["key"] for r in items]
            answer = f"match{index}"
            result["top_one"] += int(bool(keys) and keys[0] == answer)
            result["hit_at_5"] += int(answer in keys)
            result["incorrect"] += sum(k != answer for k in keys)
            result["foreign"] += sum(k.startswith("foreign") for k in keys)
            if answer not in keys:
                result["missed"].append(index + 1)
            with app.store.write() as db:
                finish_run(db, run, "silent", "evaluation", NOW)
            info = app.status(SCOPE, ACTOR, rid)
            result["calls"] += info["model_calls"]
            for row in info["trace"]:
                result["input_tokens"] += row["tokens_in"]
                result["output_tokens"] += row["tokens_out"]
                result["unavailable"] += int(
                    row["stage"] == "recall"
                    and row["code"].startswith("model_")
                    and row["code"] not in ("model_started", "model_finished")
                )
    result["p95_ms"] = round(sorted(times)[ceil(0.95 * len(times)) - 1] * 1000, 2)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--validation", action="store_true")
    endpoint = parser.add_mutually_exclusive_group(required=True)
    endpoint.add_argument("--base-url")
    endpoint.add_argument("--codex-auth", type=Path)
    args = parser.parse_args()
    with closing(provider_for(args)) as provider:
        print(json.dumps(evaluate(provider, validation=args.validation)))
