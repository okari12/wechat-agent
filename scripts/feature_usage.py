"""汇总已启用群的功能使用量，只读本地数据库，输出匿名总数。"""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_agent.config import AgentConfig
from wechat_agent.observability.feature_usage import report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="已有的数据目录，默认读取本项目配置")
    parser.add_argument("--days", type=int, default=7, help="最近 1 至 30 天，默认 7 天")
    args = parser.parse_args(argv)
    try:
        config = AgentConfig.from_env(ROOT / ".env")
        data = report(replace(config, data_dir=args.data_dir or ROOT / config.data_dir), days=args.days)
    except (sqlite3.Error, OSError, ValueError):
        parser.error("无法读取报表，请检查数据目录和观察天数。")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
