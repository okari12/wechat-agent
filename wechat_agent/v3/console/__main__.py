"""Use the existing SSH attach, phone pairing and revocation flow with an isolated V3 store."""
import argparse
import json
import select
import sys
from contextlib import closing, contextmanager
from pathlib import Path

from wechat_agent.console.__main__ import attach, pair
from wechat_agent.console.hosting import _config

from ..persistence.storage import Store
from .auth import Sessions


@contextmanager
def session(root):
    if root.is_symlink() or not (root/"v3.sqlite3").is_file():
        raise ValueError("Missing V3 store")
    _config(root/".console")
    with closing(Store(root)) as store:
        yield Sessions(store)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("ticket", "attach", "pair", "revoke"))
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "pair" and sys.stdout.isatty():
        parser.error("Use the local pairing window")
    with session(args.data) as auth:
        if args.action == "ticket":
            print(auth.ticket(), flush=True)
        elif args.action == "pair":
            print(json.dumps(pair(auth.home)), flush=True)
        elif args.action == "attach":
            attach(auth, lambda value: print(value, flush=True), lambda: bool(select.select([sys.stdin], [], [], 2)[0]))
        else:
            auth.revoke_all()


if __name__ == "__main__":
    main()
