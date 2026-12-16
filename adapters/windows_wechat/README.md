# Windows WeChat Adapter (`adapter.py`)

Windows 10/11 desktop bridge client that connects WeChat PC (via `wechatauto`) to the `wechat-agent` HTTP gateway.

## Capabilities

- Real-time DM & whitelisted group message listening (`WeChatDB` + `Listener`)
- Automatic group discovery & `selfNick` sync via `/wechat/agent/heartbeat`
- Image & DM sticker capture (`MediaDownloader` + UIA fallback for DM stickers only, avoiding UIA lock contention in busy groups)
- Share card / appmsg XML parsing (Xiaohongshu, Bilibili, quote replies, forwarded logs)
- Durable delivery journal (`DeliveryJournal`) with idempotent ACK retries
- Tuned `wechatauto.rhythm` (`fast` profile, `24 sends / 60s`) preserving human-like mouse curves and keystroke jitter
- Safe file attachment delivery (`send_file`), multi-image clipboard batching (`WECHAT_IMAGE_BATCH_SIZE=9`), and configurable staging-chat merge-forward (`WECHAT_FORWARD_STAGING_CHAT`, default `文件传输助手`, with automatic fallback to direct batched delivery)

## Voice messages

Deploy `adapter.py`, `delivery.py`, `voice.py` and `managed.py` together. Install VB-CABLE and the Windows dependencies below.
Keep the DashScope key on the Agent server. See [voice setup and verification](../../docs/voice_message.md).
The adapter checks the server policy before extracting audio and requires exclusive access to the virtual input for playback.

## Delivery and upgrades

Upgrade the gateway first. An updated adapter requests a separate, single-use send permission after claiming a command. A failed permission request never triggers a WeChat action. A missing receipt after permission was issued leaves the command awaiting confirmation. The adapter retries the receipt independently. Switch to direct delivery only when the staging flow failed before submission.

Keep the account journal in `%LOCALAPPDATA%\WeChatAgent\receipts` and its backward-compatible mirror in `.local`. Both must remain private. Keep the mirror during rollback. Never copy an account's journal to another account. The 2,000-entry history limit only applies to confirmed receipts.

Before replacing files, pause claims with the gateway's local `pause_claims` helper, wait for in-flight commands and pending receipts to drain, then stop the sender. Keep the previous files together. Verify the new build ID, heartbeat, listener and login before resuming. The maintenance pause expires after at most five minutes.

For supervised installations, see [signed desktop updates](../../docs/release.md#windows-签名更新). The gateway coordinates an idle handoff for a locally staged, signed build. The desktop keeps the previous version and both receipt journals.

## Setup (Windows)

```powershell
python -m venv .venv
.\.venv\Scripts\pip install wechatauto-replica==1.3.0.9 Pillow pycaw pywin32 numpy sounddevice pysilk-mod==1.6.4

$env:WECHAT_BRIDGE_URL  = "http://<your-server-ip>:8787"
$env:WECHAT_AGENT_TOKEN = "your-shared-secret-token"
$env:WECHAT_TARGET      = "wxid_your_admin_wechat_id"
# Optional:
$env:WECHAT_IMAGE_BATCH_SIZE      = "9"
$env:WECHAT_FORWARD_ENABLED       = "1"
$env:WECHAT_FORWARD_STAGING_CHAT  = "文件传输助手"

.\.venv\Scripts\python adapter.py
```

> **Security Tip**: Bind `wechat-agent-server` to a private Tailscale / WireGuard IP instead of exposing port `8787` to the public internet.
