# Windows WeChat Adapter (`adapter.py`)

Windows 10/11 desktop bridge client that connects WeChat PC (via `wechatauto`) to the `wechat-agent` HTTP gateway.

## Capabilities

- Real-time DM & whitelisted group message listening (`WeChatDB` + `Listener`)
- Automatic group discovery & `selfNick` sync via `/wechat/agent/heartbeat`
- Image & DM sticker capture (`MediaDownloader` + UIA fallback for DM stickers only, avoiding UIA lock contention in busy groups)
- Share card / appmsg XML parsing (Xiaohongshu, Bilibili, quote replies, forwarded logs)
- Durable delivery journal (`DeliveryJournal`) with idempotent ACK retries
- Tuned `wechatauto.rhythm` (`fast` profile, `24 sends / 60s`) preserving human-like mouse curves and keystroke jitter

## Setup (Windows)

```powershell
python -m venv .venv
.\.venv\Scripts\pip install wechatauto-replica Pillow

$env:WECHAT_BRIDGE_URL  = "http://<your-server-ip>:8787"
$env:WECHAT_AGENT_TOKEN = "your-shared-secret-token"
$env:WECHAT_TARGET      = "wxid_your_admin_wechat_id"

.\.venv\Scripts\python adapter.py
```

> **Security Tip**: Bind `wechat-agent-server` to a private Tailscale / WireGuard IP instead of exposing port `8787` to the public internet.
