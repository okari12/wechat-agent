"""Copy missing voice bindings without calling any provider. Defaults to a read-only check."""
import argparse
from dataclasses import replace
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_agent.config import AgentConfig
from wechat_agent.core.voice_bindings import migrate_bindings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="需要迁移的项目根目录")
    parser.add_argument("--apply", action="store_true", help="复制缺失的音色绑定，保留原文件")
    parser.add_argument("--restore-legacy", action="store_true", help="回退前补齐旧版目录")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    config = AgentConfig.from_env(root / ".env")
    config = replace(config, data_dir=root / config.data_dir, personas_dir=root / config.personas_dir)
    try:
        count = migrate_bindings(config, restore_legacy=args.restore_legacy, dry_run=not args.apply)
    except (ValueError, OSError):
        parser.error("绑定校验或复制失败，请检查冲突、目录权限及文件格式")
    print("已复制并验证" if args.apply else "待复制", count)


if __name__ == "__main__":
    main()
