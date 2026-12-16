"""按会话、版本输出匿名汇总，使用只读数据库连接。"""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_agent.config import AgentConfig
from wechat_agent.observability import TraceReader


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="已有的数据目录，默认读取本项目配置")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--scope", help="精确的会话标识")
    target.add_argument("--enabled-groups", action="store_true", help="分别汇总启用的群聊，不输出标识")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--limit", type=int, default=5000)
    fields = ("version", "kind", "route", "adapter", "model", "policy")
    for name in fields:
        parser.add_argument("--" + name, default="")
    args = parser.parse_args(argv)
    config = AgentConfig.from_env(ROOT / ".env")
    reader = TraceReader(replace(config, data_dir=args.data_dir or ROOT / config.data_dir))
    try:
        if args.enabled_groups:
            with reader.snapshot() as conn:
                scopes = [r[0] for r in conn.execute(
                    "SELECT scope_id FROM scopes WHERE scope_type='group' AND enabled=1 ORDER BY scope_id"
                )]
        else:
            scopes = [args.scope]
        filters = {field: getattr(args, field) for field in fields}
        reports = [reader.compare(s, hours=args.hours, limit=args.limit, **filters) for s in scopes]
    except (sqlite3.Error, OSError, ValueError):
        parser.error("无法读取报表，请检查数据目录、观察时长及筛选条件。")
    print(json.dumps(reports, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
