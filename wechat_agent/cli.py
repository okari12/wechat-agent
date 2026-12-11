"""Interactive local CLI simulator to test DM, Group A, Group B, and live providers."""

from __future__ import annotations

import argparse
import uuid

from wechat_agent.config import AgentConfig
from wechat_agent.gateway.http_server import build_runtime
from wechat_agent.types import InboundEvent


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactive local CLI for wechat-agent")
    parser.add_argument("--scene", choices=("dm", "group"), default="dm")
    parser.add_argument("--conv", default="wxid_admin_demo")
    parser.add_argument("--sender", default="wxid_admin_demo")
    parser.add_argument("--name", default="user")
    parser.add_argument("--group-name", default="测试群")
    args = parser.parse_args()

    config = AgentConfig.from_env()
    if not config.admin_user_id:
        config = AgentConfig(**{**config.__dict__, "admin_user_id": args.sender})

    runtime = build_runtime(config)
    if args.scene == "group":
        conv_id = args.conv if args.conv.endswith("@chatroom") else f"{args.conv}@chatroom"
        runtime.set_group_enabled(conv_id, True, display_name=args.group_name)
    else:
        conv_id = args.conv

    print(
        f"[wechat-agent cli] provider={config.provider} scene={args.scene} "
        f"conv={conv_id} sender={args.name}({args.sender})"
    )
    print("输入消息开始聊天（/help 查看命令，exit 退出）：")
    try:
        while True:
            try:
                line = input(f"\n[{args.name}]> ").strip()
            except EOFError:
                break
            if not line:
                continue
            if line.lower() in ("exit", "quit"):
                break

            evt = InboundEvent(
                event_id=f"cli-{uuid.uuid4().hex[:12]}",
                conversation_id=conv_id,
                is_group=(args.scene == "group"),
                sender_id=args.sender,
                sender_name=args.name,
                text=line,
                mentioned=(args.scene == "group"),
                group_name=args.group_name if args.scene == "group" else "",
            )
            outcome = runtime.handle_event(evt)
            if outcome.reply_text:
                print(f"\n[Bot] {outcome.reply_text}")
            else:
                print(f"\n[System] ({outcome.reason})")
    finally:
        runtime.db.close()


if __name__ == "__main__":
    main()
