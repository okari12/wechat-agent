"""Issue an SSH login ticket or revoke all active web sessions on this host."""
import argparse

from wechat_agent.config import AgentConfig
from .access import Access
from .hosting import issue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("ticket", "revoke"))
    args = parser.parse_args()
    cfg = AgentConfig.from_env()
    if args.action == "ticket":
        print(issue(cfg), flush=True)
    else:
        Access(cfg.data_dir / ".console").revoke_all()


if __name__ == "__main__":
    main()
