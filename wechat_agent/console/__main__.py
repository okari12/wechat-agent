"""Provide private console login over SSH or revoke all active sessions."""
import argparse
import base64
import json
import select
import sys

from wechat_agent.config import AgentConfig
from .access import Access
from .hosting import _config, issue


def attach(access, send, disconnected):
    ticket = access.ticket()
    try:
        send(ticket)
        while not disconnected() and access.connected(ticket):
            pass
    finally:
        access.detach(ticket)


def pair(home):
    """Owner-only bootstrap over SSH. Never served by either web listener."""
    from . import mobile
    config, _ = _config(home)
    if "mobile" not in config:
        raise ValueError("Mobile console is disabled")
    relay = mobile.load(home, config["mobile"])
    seed = (home / "mobile.key").read_bytes()
    if not 20 <= len(seed) <= 64:
        raise ValueError("Invalid mobile key")
    secret = base64.b32encode(seed).decode("ascii").rstrip("=")
    return dict(url=relay.origin + "/", otp="otpauth://totp/WeChat%20Agent:Owner?secret=" +
                secret + "&issuer=WeChat%20Agent&digits=6&period=30")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("ticket", "attach", "pair", "revoke"))
    args = parser.parse_args()
    cfg = AgentConfig.from_env()
    if args.action == "ticket":
        print(issue(cfg), flush=True)
    elif args.action == "pair":
        if sys.stdout.isatty():
            parser.error("Use the local pairing window")
        print(json.dumps(pair(cfg.data_dir / ".console")), flush=True)
    elif args.action == "attach":
        home = cfg.data_dir / ".console"
        _config(home)
        attach(Access(home), lambda value:print(value, flush=True),
               lambda:bool(select.select([sys.stdin], [], [], 2)[0]))
    else:
        Access(cfg.data_dir / ".console").revoke_all()


if __name__ == "__main__":
    main()
