import base64
from concurrent.futures import ThreadPoolExecutor
import ctypes
import hashlib
import html
import io
import json
import os
import queue
import re
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import winreg
from pathlib import Path

from PIL import Image

if __package__:
    from .delivery import (DeliveryJournal, UpdateHandoff, allow_direct_fallback, attempt_fields, begin_delivery, build_id,
                           submit_direct_text, submit_group_text, system_free_mib, verified_forward_id, window_facts)
    from .managed import (CacheRetention, ForwardRecord, PhotoSource, PhotoWorker, RecordFiles, RecordReader, RecordSlot, RecordViewer,
                         attach_forward_images, lookup_forward, needs_record_images, parse_at_user_ids, record_check)
    from .voice import VoiceChat, attach_voice, send_clips
    from .documents import attach_inbound_document
else:
    from delivery import (DeliveryJournal, UpdateHandoff, allow_direct_fallback, attempt_fields, begin_delivery, build_id,
                           submit_direct_text, submit_group_text, system_free_mib, verified_forward_id, window_facts)
    from managed import (CacheRetention, ForwardRecord, PhotoSource, PhotoWorker, RecordFiles, RecordReader, RecordSlot, RecordViewer,
                         attach_forward_images, lookup_forward, needs_record_images, parse_at_user_ids, record_check)
    from voice import VoiceChat, attach_voice, send_clips
    from documents import attach_inbound_document
from wechatauto import MediaDownloader, WeChatDB
from wechatauto.db import Listener
from wechatauto.guia import WeChatGUI
from wechatauto.msgs.friend import FriendEmojiMessage

try:
    from wechatauto import rhythm as wx_rhythm

    wx_rhythm.set_profile("fast")
    wx_rhythm.configure(
        gap=(0.6, 1.5),
        burst=24,
        window=60.0,
        cooloff=(6.0, 12.0),
    )
    print("[rhythm] configured:", wx_rhythm.snapshot(), flush=True)
except Exception as _rhythm_exc:
    print("[rhythm] configure skipped:", repr(_rhythm_exc), flush=True)


MUTEX_NAME = "Global\\WechatResonanceAdapter"
TEST_TARGET = os.environ.get("WECHAT_VOICE_TEST_PEER", "").strip()
RELEASE_HOST = globals().get("_release_host") if not TEST_TARGET else None
LOCAL_DIR = (Path(os.environ["AGENT_DATA_DIR"]) / "adapter" if TEST_TARGET
             else RELEASE_HOST.local_dir if RELEASE_HOST else Path(__file__).resolve().parent / ".local")
JOURNAL_PATH = LOCAL_DIR / "delivered_commands.json"
IMAGE_KEY_PATH = LOCAL_DIR / "image_key.txt"
INBOUND_MEDIA_DIR = LOCAL_DIR / "inbound_media"
STICKER_CACHE_DIR = LOCAL_DIR / "stickers_cache"
OUTBOUND_FILES_DIR = LOCAL_DIR / "outbound_files"
OUTBOUND_VIDEOS_DIR = LOCAL_DIR / "outbound_videos"
INSTANCE_ID = uuid.uuid4().hex
BUILD_ID = build_id(Path(__file__).resolve().parent)
ACK_DELAYS = (0.0, 0.5, 1.0, 2.0, 4.0, 8.0, 8.0)
RECEIPT_RETRY_SECONDS = 3.0
HEARTBEAT_INTERVAL_SECONDS = 15.0
MAX_UPLOAD_IMAGE_SIDE = 1280

# Caddy/OpenSSL can occasionally close an otherwise complete HTTPS response
# without a TLS close_notify. Python 3.12 + OpenSSL 3 reports that as
# SSLEOFError by default. Ignore only that shutdown framing defect; certificate
# and hostname verification remain fully enabled.
HTTP_SSL_CONTEXT = None if TEST_TARGET else ssl.create_default_context()
if HTTP_SSL_CONTEXT is not None and hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
    HTTP_SSL_CONTEXT.options |= ssl.OP_IGNORE_UNEXPECTED_EOF


def user_setting(name: str, default: str = "") -> str:
    if TEST_TARGET:
        return os.environ.get(name, default)
    # Prefer live HKCU\Environment so config updates take effect on adapter restart
    # even when a long-lived supervisor.py process holds older inherited env vars.
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            if str(value).strip():
                return str(value)
    except OSError:
        pass
    value = os.environ.get(name)
    if value:
        return value
    return default


def required_setting(name: str) -> str:
    value = user_setting(name).strip()
    if not value:
        raise RuntimeError(f"{name} is not configured")
    return value


BRIDGE = required_setting("WECHAT_BRIDGE_URL").rstrip("/")
TOKEN = required_setting("WECHAT_AGENT_TOKEN")
TARGET = required_setting("WECHAT_TARGET")
if TEST_TARGET and (TARGET != TEST_TARGET or BRIDGE != "http://127.0.0.1:8787" or TARGET.endswith("@chatroom") != bool(os.getenv("WECHAT_TEST_GROUP"))):
    raise RuntimeError("Invalid local DM test settings")
IMAGE_BATCH_SIZE = max(1, min(9, int(user_setting("WECHAT_IMAGE_BATCH_SIZE", "9") or "9")))
FORWARD_STAGING_CHAT = user_setting("WECHAT_FORWARD_STAGING_CHAT", "\u6587\u4ef6\u4f20\u8f93\u52a9\u624b").strip()
FORWARD_ENABLED = user_setting("WECHAT_FORWARD_ENABLED", "1").strip().lower() not in ("0", "false", "off", "no")

_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
if ctypes.windll.kernel32.GetLastError() == 183:
    print("[adapter] already running", flush=True)
    sys.exit(0)


def http_json(method: str, path: str, payload=None, timeout: int = 35):
    data = None
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        BRIDGE + path,
        data=data,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(request, timeout=timeout, context=HTTP_SSL_CONTEXT) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def retry_json(method: str, path: str, payload=None, timeout: int = 12, attempts: int = 5):
    last_error = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(min(0.5 * (2 ** (attempt - 1)), 4.0))
        try:
            return http_json(method, path, payload, timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
    if last_error:
        raise last_error
    raise RuntimeError("request_failed")


def http_bytes(path: str, timeout: int = 25) -> bytes:
    request = urllib.request.Request(
        BRIDGE + path,
        headers={"Authorization": f"Bearer {TOKEN}"},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=timeout, context=HTTP_SSL_CONTEXT) as response:
        return response.read()


def download_sticker_cached(media_url: str, media_file: str) -> Path:
    STICKER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", media_file or "sticker.png")
    if not safe_name or safe_name.startswith("."):
        safe_name = "sticker.png"
    target = STICKER_CACHE_DIR / safe_name
    if target.is_file() and target.stat().st_size > 0:
        return target
    raw = http_bytes(media_url, timeout=25)
    if not raw:
        raise RuntimeError("empty_sticker_download")
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(target)
    return target


def download_outbound_file(media_url: str, media_file: str, command_id: str) -> Path:
    """Download an outbound file attachment while preserving its clean display filename."""
    safe_cid = re.sub(r"[^a-zA-Z0-9._-]", "_", command_id or "cmd")[:48]
    dest_dir = OUTBOUND_FILES_DIR / safe_cid
    dest_dir.mkdir(parents=True, exist_ok=True)
    raw_name = Path(media_file or "attachment.bin").name
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
    if not safe_name:
        safe_name = "attachment.bin"
    target = dest_dir / safe_name
    if target.is_file() and target.stat().st_size > 0:
        return target
    raw = http_bytes(media_url, timeout=45)
    if not raw:
        raise RuntimeError("empty_file_download")
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(target)
    return target


def download_outbound_video(media_url: str, media_file: str, command_id: str) -> Path:
    """Stream-download an outbound MP4 video (up to 200MB) without loading it into RAM."""
    safe_cid = re.sub(r"[^a-zA-Z0-9._-]", "_", command_id or "vid")[:48]
    dest_dir = OUTBOUND_VIDEOS_DIR / safe_cid
    dest_dir.mkdir(parents=True, exist_ok=True)
    raw_name = Path(media_file or "video.mp4").name
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
    if not safe_name.lower().endswith(".mp4"):
        safe_name = (safe_name or "video") + ".mp4"
    target = dest_dir / safe_name
    if target.is_file() and target.stat().st_size > 0:
        return target
    tmp = target.with_name(target.name + ".tmp")
    request = urllib.request.Request(
        BRIDGE + media_url,
        headers={"Authorization": f"Bearer {TOKEN}"},
        method="GET",
    )
    total = 0
    with urllib.request.urlopen(request, timeout=120, context=HTTP_SSL_CONTEXT) as resp:
        with tmp.open("wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                total += len(chunk)
    if total <= 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("empty_video_download")
    tmp.replace(target)
    return target


def _cleanup_temp_video(path: Path | None) -> None:
    """Remove a temporary downloaded video file and its empty command subdirectory."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        parent = path.parent
        if parent.parent == OUTBOUND_VIDEOS_DIR and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


def download_media_batch(items: list[dict]) -> list[Path]:
    """Download multiple outbound images concurrently to local cache before GUI paste."""
    clean = [
        (str(it.get("mediaUrl") or ""), str(it.get("mediaFile") or f"batch_{idx}.jpg"))
        for idx, it in enumerate(items)
        if isinstance(it, dict) and it.get("mediaUrl")
    ]
    if not clean:
        return []
    if len(clean) == 1:
        return [download_sticker_cached(clean[0][0], clean[0][1])]
    with ThreadPoolExecutor(max_workers=min(4, len(clean))) as pool:
        return list(pool.map(lambda pair: download_sticker_cached(pair[0], pair[1]), clean))


def _paste_files_chunk_and_send(gui: WeChatGUI, paths: list[Path]) -> bool:
    """Paste multiple image/file paths into the currently focused WeChat chat input box at once."""
    valid = [str(p.resolve()) for p in paths if p.is_file()]
    if not valid:
        return False
    if len(valid) == 1:
        resp = gui.send_image(valid[0], who=None, verify=False)
        return bool(
            isinstance(resp, dict)
            and str(resp.get("status") or "").lower() in ("success", "ok", "\u6210\u529f")
        ) or (not isinstance(resp, dict) and bool(resp))

    edit = gui._uia_edit_control()
    if edit is not None:
        if not gui.copy_files_to_clipboard(valid):
            return False
        time.sleep(0.35)
        try:
            edit.SetFocus()
            edit.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
            pasted = False
            for _attempt in range(3):
                edit.SendKeys("{Ctrl}v", waitTime=0.15)
                if gui._uia_has_draft(edit, wait=6.0):
                    pasted = True
                    break
                time.sleep(0.3)
            if not pasted:
                print("[outbound:batch-uia-no-draft]", len(valid), flush=True)
                return False
            try:
                wx_rhythm.gate("send-file")
            except Exception:
                pass
            edit.SendKeys("{Enter}", waitTime=0.1)
            try:
                wx_rhythm.nap(1.5)
            except Exception:
                time.sleep(1.5)
            return True
        except Exception as exc:
            print("[outbound:batch-uia-error]", repr(exc), flush=True)
            return False

    # Fallback when UIA edit control is unavailable: send individually
    all_ok = True
    for p in valid:
        resp = gui.send_image(p, who=None, verify=False)
        ok = (
            isinstance(resp, dict)
            and str(resp.get("status") or "").lower() in ("success", "ok", "\u6210\u529f")
        ) or (not isinstance(resp, dict) and bool(resp))
        if not ok:
            all_ok = False
    return all_ok


def send_images_batch_to_open_chat(gui: WeChatGUI, paths: list[Path]) -> dict:
    """Send a list of images into the ALREADY OPEN WeChat chat using multi-file clipboard paste."""
    if not paths:
        return {"status": "error", "message": "empty_image_batch"}
    if not gui.ensure_visible():
        return {"status": "error", "message": "wechat_window_not_visible"}
    chunk_size = max(1, min(9, IMAGE_BATCH_SIZE))
    sent_chunks = 0
    for idx in range(0, len(paths), chunk_size):
        chunk = paths[idx : idx + chunk_size]
        ok = _paste_files_chunk_and_send(gui, chunk)
        if not ok and len(chunk) > 1:
            # Safe per-image fallback so a clipboard quirk never loses images
            print("[outbound:batch-fallback-single]", len(chunk), flush=True)
            ok = True
            for single in chunk:
                resp = gui.send_image(str(single), who=None, verify=False)
                s_ok = (
                    isinstance(resp, dict)
                    and str(resp.get("status") or "").lower() in ("success", "ok", "\u6210\u529f")
                ) or (not isinstance(resp, dict) and bool(resp))
                if not s_ok:
                    ok = False
        if not ok:
            return {"status": "error", "message": f"image_batch_chunk_failed:{idx}"}
        sent_chunks += 1
        if idx + chunk_size < len(paths):
            time.sleep(0.8)
    return {"status": "success", "message": f"image_batch_sent:{len(paths)}_in_{sent_chunks}_paste"}


def _exit_multiselect_if_open(uia) -> None:
    """Cleanly exit WeChat 4.2 multi-select mode if the bottom toolbar is still visible."""
    try:
        from wechatauto import uia_driver

        win = getattr(uia, "_win", None)
        if win is None:
            return
        cancel_btn = uia_driver._find_by(
            win,
            lambda c: (c.Name or "").strip() == "\u53d6\u6d88\u591a\u9009"
            and (c.ClassName or "") == "mmui::XButton",
            max_depth=22,
        )
        if cancel_btn is not None:
            br = cancel_btn.BoundingRectangle
            uia._click_at(int((br.left + br.right) // 2), int((br.top + br.bottom) // 2))
            time.sleep(0.35)
    except Exception:
        pass


def merge_forward_via_staging(
    gui: WeChatGUI,
    db: WeChatDB,
    *,
    staging_chat: str,
    target_candidates: list[str],
    bundle_text: str,
    local_imgs: list[Path],
    local_videos: list[Path] | None = None,
) -> dict:
    """Send text + batched images + videos to a configurable staging chat, then multi-select & merge-forward to target.

    `staging_chat` is fully configurable (default: 文件传输助手; can be switched to any
    dedicated staging group via WECHAT_FORWARD_STAGING_CHAT or AGENT_FORWARD_STAGING_CHAT).
    """
    staging_name = (staging_chat or "").strip()
    if not staging_name:
        return {"status": "error", "message": "staging_chat_empty"}
    vids = list(local_videos or ())
    expected_msgs = (1 if bundle_text else 0) + len(local_imgs) + len(vids)
    if expected_msgs < 2:
        return {"status": "error", "message": "bundle_too_small_for_merge"}

    uia = gui._get_uia()
    if uia is None or not uia.ensure_window():
        return {"status": "error", "message": "uia_window_unavailable"}

    from wechatauto import uia_driver
    from wechatauto.forward import FWD_TITLE, ForwardOps

    # Resolve staging DB username (if available) so we can wait accurately for all sent rows
    staging_conv_id = ""
    if staging_name in ("\u6587\u4ef6\u4f20\u8f93\u52a9\u624b", "filehelper"):
        staging_conv_id = "filehelper"
    else:
        try:
            if hasattr(db, "username_by_nickname"):
                staging_conv_id = str(db.username_by_nickname(staging_name) or "")
            if not staging_conv_id:
                hits = db.search_contact(staging_name) or []
                if hits:
                    staging_conv_id = str(hits[0].get("username") or "")
        except Exception:
            staging_conv_id = ""

    staging_before_seq = 0
    if staging_conv_id:
        try:
            st_rows = db.get_messages(staging_conv_id, limit=1)
            staging_before_seq = int(st_rows[0].get("sort_seq") or 0) if st_rows else 0
        except Exception:
            staging_before_seq = 0

    ops = ForwardOps(uia=uia, db=db)
    ops.close_dialog()
    _exit_multiselect_if_open(uia)

    # 1. Open staging chat
    if not uia.open_chat(staging_name):
        if not gui.open_chat(staging_name):
            return {"status": "error", "message": f"staging_open_failed:{staging_name}"}
    time.sleep(0.45)

    # 2. Send caption text + batched images into staging chat
    if bundle_text:
        resp_txt = gui.send_msg(bundle_text, who=None, verify=False)
        txt_ok = (
            isinstance(resp_txt, dict)
            and str(resp_txt.get("status") or "").lower() in ("success", "ok", "\u6210\u529f")
        ) or (not isinstance(resp_txt, dict) and bool(resp_txt))
        if not txt_ok:
            return {"status": "error", "message": "staging_send_text_failed"}
        time.sleep(0.45)

    if local_imgs:
        resp_imgs = send_images_batch_to_open_chat(gui, local_imgs)
        if not (
            isinstance(resp_imgs, dict)
            and str(resp_imgs.get("status") or "").lower() in ("success", "ok", "\u6210\u529f")
        ):
            return {"status": "error", "message": "staging_send_images_failed"}

    if vids:
        for vp in vids:
            resp_v = gui.send_file(str(vp), who=None, verify=False)
            v_ok = (
                isinstance(resp_v, dict)
                and str(resp_v.get("status") or "").lower() in ("success", "ok", "\u6210\u529f")
            ) or (not isinstance(resp_v, dict) and bool(resp_v))
            if not v_ok:
                return {"status": "error", "message": "staging_send_video_failed"}
            time.sleep(1.5)

    # Wait for staging messages (and FULL Tencent CDN video upload!) to settle before clicking 合并转发
    if staging_conv_id:
        settle_s = max(5.0, min(14.0, 1.0 * expected_msgs))
        if vids:
            settle_s = max(settle_s, min(150.0, 90.0 * len(vids)))
        settle_t0 = time.time()
        settle_deadline = settle_t0 + settle_s
        vids_uploaded_ok = not bool(vids)
        while time.time() < settle_deadline:
            try:
                recent = db.get_messages(staging_conv_id, limit=expected_msgs + 6)
                new_rows = [
                    r for r in recent if int(r.get("sort_seq") or 0) > staging_before_seq
                ]
                if len(new_rows) >= expected_msgs:
                    if not vids:
                        break
                    # For videos, verify EVERY video row has finished uploading to Tencent CDN
                    # (`server_id > 0` AND `cdnvideourl` populated AND `offset >= length`).
                    # Clicking 合并转发 before CDN upload completes turns the video into a dead `[视频]` text stub!
                    vid_rows = [
                        r for r in new_rows if str(r.get("type") or "") == "\u89c6\u9891"
                    ]
                    if len(vid_rows) >= len(vids):
                        done_vids = 0
                        for vr in vid_rows[: len(vids)]:
                            lid = int(vr.get("local_id") or 0)
                            row_meta = db.get_message_row(staging_conv_id, lid) if lid > 0 else None
                            srv_id = int((row_meta or {}).get("server_id") or 0)
                            raw_vc = (row_meta or {}).get("content") or vr.get("content") or ""
                            vc = _decompress_db_content(raw_vc)
                            has_cdn = 'cdnvideourl="' in vc and 'cdnvideourl=""' not in vc
                            m_len = re.search(r'length="(\d+)"', vc)
                            m_off = re.search(r'offset="(\d+)"', vc)
                            off_done = (
                                (int(m_off.group(1)) >= int(m_len.group(1)) and int(m_len.group(1)) > 0)
                                if (m_len and m_off)
                                else True
                            )
                            if srv_id > 0 and has_cdn and off_done:
                                done_vids += 1
                        if done_vids >= len(vids):
                            vids_uploaded_ok = True
                            print(
                                f"[outbound:staging-video-ready] count={len(vids)} elapsed={time.time() - settle_t0:.1f}s",
                                flush=True,
                            )
                            break
            except Exception:
                break
            time.sleep(0.8 if vids else 0.4)
        if vids and not vids_uploaded_ok:
            return {"status": "error", "message": "staging_video_upload_timeout"}
    time.sleep(1.2 if vids else 0.7)

    try:
        # 3. Right-click latest message -> click 多选
        uia.scroll_message_list_to_bottom()
        time.sleep(0.35)
        pt = uia._right_click_latest_row()
        if pt is None:
            return {"status": "error", "message": "staging_right_click_failed"}
        ms_item = uia._uia_find_menu_item("\u591a\u9009")
        if ms_item is None:
            return {"status": "error", "message": "multiselect_menu_not_found"}
        mr = ms_item.BoundingRectangle
        uia._click_at(int((mr.left + mr.right) // 2), int((mr.top + mr.bottom) // 2))
        time.sleep(0.7)

        win = uia._win
        toolbar = uia_driver._find_by(
            win,
            lambda c: (c.ClassName or "") == "mmui::MultiSelectToolBar",
            max_depth=22,
        )
        if toolbar is None:
            return {"status": "error", "message": "multiselect_toolbar_not_found"}

        # 4. Check the latest `expected_msgs` message rows using visual green-checkbox detection
        #    and proper Windows wheel units (+120 = 1 notch up toward history).
        #    Crucial WeChat 4.2 layout invariant: every row's multi-select checkbox sits near its
        #    TOP-LEFT (`br.top + 12..48`). Never click/check a tall bubble whose top is still
        #    clipped above `lbr.top` — scroll up first until its checkbox enters the viewport!
        from PIL import ImageGrab as _IG

        def _row_is_checked_green(left_x: int, cb_top: int, cb_bot: int) -> bool:
            """Detect WeChat's green multi-select checkmark circle in the row's top-left checkbox strip."""
            try:
                x1 = max(0, int(left_x) + 4)
                x2 = max(x1 + 8, int(left_x) + 48)
                y1 = max(0, int(cb_top))
                y2 = max(y1 + 8, int(cb_bot))
                shot = _IG.grab(bbox=(x1, y1, x2, y2)).convert("RGB")
                green_px = 0
                for r, g, b in shot.getdata():
                    if g > 140 and (g - r) > 35 and (g - b) > 35:
                        green_px += 1
                        if green_px >= 12:
                            return True
                return False
            except Exception:
                return False

        def _visible_chat_rows():
            lst = uia._message_list(win)
            if lst is None:
                return None, [], False
            lbr = lst.BoundingRectangle
            out = []
            has_clipped_top = False
            for ch in lst.GetChildren():
                try:
                    cn = (ch.ClassName or "").strip()
                    if not cn.startswith("mmui::Chat"):
                        continue
                    if cn in ("mmui::ChatItemView", "mmui::ChatSystemInfoItemView"):
                        continue
                    br = ch.BoundingRectangle
                    if br.bottom - br.top < 32:
                        continue
                    # If row top is above the visible message list, its top-left checkbox is off-screen;
                    # skip it for now and let the loop scroll up until its top enters the viewport.
                    if int(br.top) < int(lbr.top) - 6:
                        if int(br.bottom) > int(lbr.top) + 20:
                            has_clipped_top = True
                        continue
                    if int(br.top) + 34 > int(lbr.bottom):
                        continue
                    cb_top = max(int(lbr.top) + 2, int(br.top) + 2)
                    cb_bot = min(int(lbr.bottom) - 2, int(br.top) + 68)
                    out.append((int(br.top), ch, br, cb_top, cb_bot))
                except Exception:
                    continue
            out.sort(key=lambda t: t[0], reverse=True)
            return lbr, out, has_clipped_top

        caption_anchor = ""
        if bundle_text:
            first_line = bundle_text.splitlines()[0].strip()
            caption_anchor = first_line[:14] if len(first_line) >= 6 else bundle_text[:14]

        # Bottom-most row is auto-checked upon entering 多选
        checked_total = 1
        reached_caption = not bool(caption_anchor)
        stagnant = 0

        for _step in range(48):
            if checked_total >= expected_msgs and reached_caption:
                break
            lbr, vis, has_clipped_top = _visible_chat_rows()
            if lbr is None:
                break
            added_this_pass = 0
            for _top_y, ch, br, cb_top, cb_bot in vis:
                is_caption_row = bool(caption_anchor and caption_anchor in (ch.Name or ""))
                if _row_is_checked_green(br.left, cb_top, cb_bot):
                    if is_caption_row:
                        reached_caption = True
                    continue
                # Stop checking older unrelated rows if we already reached the caption
                if reached_caption and checked_total >= expected_msgs:
                    break
                click_x = int(br.left + 22)
                click_y = min(int(lbr.bottom) - 12, max(int(lbr.top) + 12, int(br.top) + 26))
                uia._click_at(click_x, click_y)
                time.sleep(0.24)
                if not _row_is_checked_green(br.left, cb_top, cb_bot):
                    alt_y = min(cb_bot - 8, int(br.top) + 42)
                    if abs(alt_y - click_y) >= 8:
                        uia._click_at(click_x, alt_y)
                        time.sleep(0.24)
                if _row_is_checked_green(br.left, cb_top, cb_bot):
                    checked_total += 1
                    added_this_pass += 1
                    if is_caption_row:
                        reached_caption = True
                        break
                    if checked_total >= expected_msgs and reached_caption:
                        break
            if checked_total >= expected_msgs and reached_caption:
                break
            if added_this_pass == 0 and not has_clipped_top:
                stagnant += 1
                if stagnant >= 5:
                    break
            else:
                stagnant = 0
            # Scroll UP toward earlier messages using real Windows wheel units (+120 per notch)
            cx = int((lbr.left + lbr.right) // 2)
            cy = int((lbr.top + lbr.bottom) // 2)
            uia._set_cursor(cx, cy)
            time.sleep(0.08)
            notches = 3 if has_clipped_top else 2
            for _ in range(notches):
                try:
                    uia._mouse_wheel(120)
                except Exception:
                    ctypes.windll.user32.mouse_event(0x0800, 0, 0, 120, 0)
                time.sleep(0.16)
            time.sleep(0.28)

        if checked_total < 2:
            return {"status": "error", "message": f"multiselect_too_few:{checked_total}"}
        if caption_anchor and not reached_caption:
            return {"status": "error", "message": f"multiselect_caption_missed:{checked_total}"}

        # 5. Click 合并转发 in MultiSelectToolBar
        merge_btn = uia_driver._find_by(
            toolbar,
            lambda c: (c.Name or "").strip() == "\u5408\u5e76\u8f6c\u53d1"
            and (c.ClassName or "") == "mmui::MultiSelectToolIButtonTexttem",
            max_depth=8,
        )
        if merge_btn is None:
            merge_btn = uia_driver._find_by(
                win,
                lambda c: (c.Name or "").strip() == "\u5408\u5e76\u8f6c\u53d1",
                max_depth=22,
            )
        if merge_btn is None:
            return {"status": "error", "message": "merge_forward_btn_not_found"}
        mbr = merge_btn.BoundingRectangle
        uia._click_at(int((mbr.left + mbr.right) // 2), int((mbr.top + mbr.bottom) // 2))

        # 6. Wait for 微信发送给 picker, select target group, and click 发送
        _h, picker_win = ops._wait_window(FWD_TITLE)
        if picker_win is None:
            return {"status": "error", "message": "forward_picker_not_opened"}

        picked_target = ""
        last_sel_err = "no_target_candidate"
        seen_cands: set[str] = set()
        for raw_cand in target_candidates:
            cand = (raw_cand or "").strip()
            if not cand or cand in seen_cands:
                continue
            seen_cands.add(cand)
            sel_res = ops.select_one(cand)
            if sel_res.get("ok"):
                picked_target = cand
                break
            last_sel_err = str(sel_res.get("reason") or "select_failed")

        if not picked_target:
            return {"status": "error", "message": f"forward_target_not_found:{last_sel_err}"}

        send_res = ops.send(expect=1)
        if not send_res.get("ok"):
            return {"status": "error", "message": f"forward_send_failed:{send_res.get('reason')}"}

        return {
            "status": "success",
            "message": f"merge_forwarded:{checked_total}_msgs_to_{picked_target}",
        }
    except Exception as exc:
        return {"status": "error", "message": f"merge_forward_exc:{exc!r}"}
    finally:
        try:
            ops.close_dialog()
        except Exception:
            pass
        _exit_multiselect_if_open(uia)


def prepare_upload_image(path: Path) -> tuple[str, str]:
    with Image.open(path) as img:
        img.load()
        if max(img.size) > MAX_UPLOAD_IMAGE_SIDE:
            img.thumbnail((MAX_UPLOAD_IMAGE_SIDE, MAX_UPLOAD_IMAGE_SIDE), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        has_alpha = "A" in img.getbands()
        if has_alpha and max(img.size) <= 640:
            img.save(buf, format="PNG", optimize=True)
            mime = "image/png"
        else:
            if img.mode not in ("RGB", "L"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                if has_alpha:
                    bg.paste(img, mask=img.getchannel("A"))
                else:
                    bg.paste(img.convert("RGB"))
                img = bg
            elif img.mode == "L":
                img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=85, optimize=True)
            mime = "image/jpeg"
        return base64.b64encode(buf.getvalue()).decode("ascii"), mime


class _EmojiCaptureRoot:
    def __init__(self, gui: WeChatGUI, who: str):
        self._gui = gui
        self.who = who
        self.nickname = who


class _EmojiCaptureParent:
    def __init__(self, gui: WeChatGUI, who: str):
        self.root = _EmojiCaptureRoot(gui, who)
        self.who = who


def capture_inbound_emoji(gui: WeChatGUI, display_name: str) -> Path | None:
    INBOUND_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    # Ensure viewport is scrolled to the very bottom before UIA lookup so we capture the newest sticker
    try:
        eng = gui._get_uia()
        if eng is not None and eng.ensure_window():
            if eng.current_chat() != display_name:
                eng.open_chat(display_name)
                time.sleep(0.4)
            eng.scroll_message_list_to_bottom()
            time.sleep(0.35)
    except Exception:
        pass
    msg_obj = FriendEmojiMessage.__new__(FriendEmojiMessage)
    msg_obj.parent = _EmojiCaptureParent(gui, display_name)
    msg_obj.attr = "friend"
    captured = msg_obj.capture(save_dir=str(INBOUND_MEDIA_DIR))
    return Path(captured) if captured else None


journal: DeliveryJournal
receipt_wake = threading.Event()


def acknowledge_once(command_id: str) -> bool:
    try:
        result = http_json(
            "POST",
            "/wechat/agent/result",
            journal.receipt(command_id),
            timeout=8,
        )
        if result.get("ok"):
            print("[receipt:ack]", command_id, flush=True)
            return True
        print("[receipt:deferred]", command_id, repr(result), flush=True)
    except Exception as exc:
        print("[receipt:deferred]", command_id, repr(exc), flush=True)
    return False


def receipt_loop() -> None:
    print(
        "[receipt] outbox ready; pending=",
        len(journal.pending_receipts()),
        sep="",
        flush=True,
    )
    while True:
        pending = journal.pending_receipts()
        for command_id in pending:
            if acknowledge_once(command_id):
                try:
                    journal.mark_acknowledged(command_id)
                except OSError:
                    print("[receipt] journal write failed", flush=True)

        receipt_wake.wait(RECEIPT_RETRY_SECONDS)
        receipt_wake.clear()


def acknowledge_failure(command, error: str) -> bool:
    command_id = command["id"]
    payload = {"commandId": command_id, "ok": False, **attempt_fields(command, INSTANCE_ID)}
    if error:
        payload["error"] = error[:1000]

    last_error = None
    for delay in ACK_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            result = http_json("POST", "/wechat/agent/result", payload, timeout=12)
            if result.get("ok"):
                print("[ack]", command_id, "ok=False", flush=True)
                return True
            last_error = RuntimeError(f"ack_rejected:{result!r}")
        except Exception as exc:
            last_error = exc
            print("[ack:retry]", command_id, repr(exc), flush=True)

    print("[ack:failed]", command_id, repr(last_error), flush=True)
    return False


def collect_groups(
    db: WeChatDB,
    self_username: str = "",
    enabled_groups: set[str] | None = None,
) -> tuple[
    list[dict],
    dict[str, str],
    dict[str, dict[str, str]],
    dict[str, dict[str, list[str]]],
    dict[str, bool],
]:
    groups_map: dict[str, dict] = {}
    group_names: dict[str, str] = {}
    group_members: dict[str, dict[str, str]] = {}
    group_member_aliases: dict[str, dict[str, list[str]]] = {}
    group_unnamed: dict[str, bool] = {}
    allowed_set = enabled_groups if enabled_groups is not None else set()

    try:
        for g in db.get_groups():
            cid = str(g.get("username") or "").strip()
            if not cid or not cid.endswith("@chatroom"):
                continue
            raw_name = str(g.get("name") or "").strip()
            is_unnamed = (not raw_name) or (raw_name == cid) or raw_name.endswith("@chatroom")
            mc = int(g.get("member_count") or 0)
            m_map: dict[str, str] = {}
            m_aliases: dict[str, list[str]] = {}
            members_payload: list[dict] = []
            other_nicks: list[str] = []
            include_roster = cid in allowed_set
            for m in g.get("members") or []:
                uid = str(m.get("username") or "").strip()
                if not uid:
                    continue
                cand_names = [
                    str(m.get(k) or "").strip()
                    for k in ("remark", "room_nick", "display_name", "nick_name")
                ]
                primary_nick = ""
                aliases: list[str] = []
                seen_low: set[str] = set()
                for cn in cand_names:
                    if not cn or cn == uid:
                        continue
                    if not primary_nick:
                        primary_nick = cn
                        seen_low.add(cn.lower())
                        seen_low.add(cn[:40].lower())
                        continue
                    al = cn[:40].strip()
                    if al and al.lower() not in seen_low:
                        seen_low.add(al.lower())
                        aliases.append(al)
                        if len(aliases) >= 6:
                            break
                nick = primary_nick or uid
                m_map[uid] = nick
                if aliases:
                    m_aliases[uid] = aliases
                if uid != self_username:
                    if nick not in other_nicks:
                        other_nicks.append(nick)
                    if include_roster and len(members_payload) < 60:
                        members_payload.append({"id": uid, "name": nick[:40], "aliases": aliases})
            if is_unnamed and other_nicks:
                display = "、".join(other_nicks[:3])
            else:
                display = raw_name or cid
            entry: dict = {
                "id": cid,
                "name": display,
                "memberCount": mc,
            }
            if self_username and self_username in m_map:
                entry["selfGroupNick"] = m_map[self_username][:40]
            if include_roster and members_payload:
                entry["members"] = members_payload
            groups_map[cid] = entry
            group_names[cid] = display
            group_members[cid] = m_map
            group_member_aliases[cid] = m_aliases
            group_unnamed[cid] = is_unnamed
    except Exception as exc:
        print("[groups:scan-err]", repr(exc), flush=True)

    try:
        for s in db.get_sessions(limit=200):
            cid = str(s.get("username") or "").strip()
            if not cid or not cid.endswith("@chatroom") or cid in groups_map:
                continue
            raw_name = str(s.get("nick_name") or db.get_nickname(cid) or "").strip()
            is_unnamed = (not raw_name) or (raw_name == cid) or raw_name.endswith("@chatroom")
            name = raw_name or cid
            groups_map[cid] = {"id": cid, "name": name, "memberCount": 0}
            group_names[cid] = name
            group_unnamed[cid] = is_unnamed
    except Exception:
        pass

    return list(groups_map.values()), group_names, group_members, group_member_aliases, group_unnamed


def split_group_content(raw_content: str, fallback_sender: str = "") -> tuple[str, str]:
    text = raw_content or ""
    m = re.match(r"^(wxid_[0-9a-zA-Z_]+):\s*\n(.*)", text, re.S)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return fallback_sender.strip(), text.strip()


def _xml_text(elem: ET.Element | None, path: str) -> str:
    if elem is None:
        return ""
    node = elem.find(path)
    if node is None or node.text is None:
        return ""
    return html.unescape(node.text).strip()


def _decompress_db_content(raw) -> str:
    """Decode WeChatDB message content (plain str or zstd-compressed bytes)."""
    if isinstance(raw, bytes):
        if raw.startswith(b"\x28\xb5\x2f\xfd"):
            try:
                import zstandard as _zstd

                raw = _zstd.ZstdDecompressor().decompress(raw)
            except Exception:
                return ""
        return raw.decode("utf-8", errors="replace")
    return str(raw or "")


def _resolve_full_record_xml(db: WeChatDB, conv_id: str, local_id: int, raw_xml: str, wait_s: float = 5.0,
                             *, shard=None, server_id="") -> str:
    """For oversized forwarded chat logs (type=40 stub), poll WeChatDB until the full recorditem XML lands."""
    if not raw_xml or not local_id:
        return raw_xml
    if "<recorditem" in raw_xml:
        return raw_xml
    if "<type>40</type>" not in raw_xml and "<realinnertype>19</realinnertype>" not in raw_xml:
        return raw_xml
    deadline = time.time() + max(0.5, float(wait_s))
    while time.time() < deadline:
        try:
            row = db.get_message_row(conv_id, local_id, shard=shard)
            if row and row.get("content") and (not server_id or str(row.get("server_id")) == server_id):
                dec = _decompress_db_content(row.get("content"))
                _, stripped = split_group_content(dec)
                if "<recorditem" in stripped:
                    return stripped
        except Exception:
            pass
        time.sleep(0.5)
    return raw_xml


def parse_appmsg_xml(xml_text: str, *, db: WeChatDB | None = None, conv_id: str = "",
                     original: list | None = None, depth=0) -> str:
    """Parse WeChat appmsg XML (share cards like Xiaohongshu/Bilibili, quote replies, nested chat logs)."""
    if depth > 2:
        return ""
    raw = (xml_text or "").strip()
    if not raw:
        return ""
    xml_start = raw.find("<msg")
    if xml_start < 0:
        xml_start = raw.find("<appmsg")
    if xml_start < 0:
        return ""
    fragment = raw[xml_start:]
    # WeChat sometimes writes `<msg><?xml version="1.0"?><appmsg>`, strip inner XML decl first
    clean_fragment = re.sub(r"<\?xml[^?]*\?>", "", fragment)

    appmsg: ET.Element | None = None
    try:
        root = ET.fromstring(clean_fragment)
        appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    except Exception:
        appmsg = None

    def _fallback(tag: str) -> str:
        m = re.search(rf"<{tag}>(.*?)</{tag}>", fragment, re.S)
        if not m:
            return ""
        val = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", m.group(1).strip(), flags=re.S)
        return html.unescape(val).strip()

    app_type = _xml_text(appmsg, "type") or _fallback("type")
    title = _xml_text(appmsg, "title") or _fallback("title")
    des = _xml_text(appmsg, "des") or _fallback("des")
    url = _xml_text(appmsg, "url") or _fallback("url")
    appname = _xml_text(appmsg, "sourcedisplayname") or _fallback("sourcedisplayname")

    # Type 57: Quoted reply (引用回复)
    if app_type == "57":
        refer_name = _xml_text(appmsg, "refermsg/displayname") or _fallback("displayname")
        refer_svrid = _xml_text(appmsg, "refermsg/svrid") or _fallback("svrid")
        refer_content = _xml_text(appmsg, "refermsg/content") or _fallback("content")
        # When quoting a forwarded chat log, <refermsg><content> often strips inner <recordxml>
        # or omits <recorditem>; always prefer the richer original XML from WeChatDB when available.
        if (
            db is not None
            and conv_id
            and refer_svrid
            and ("<type>19</type>" in refer_content or "<type>40</type>" in refer_content)
        ):
            anchors, locations = {}, []
            full_ref = lookup_forward(db, conv_id, refer_svrid, _decompress_db_content,
                                      anchors=anchors, locations=locations)
            if full_ref:
                refer_content = full_ref
                if original is not None:
                    original.append((refer_svrid, full_ref, anchors, locations[0] if locations else None))
        if "<msg" in refer_content or "<appmsg" in refer_content:
            refer_content = parse_appmsg_xml(refer_content, depth=depth + 1) or "[引用卡片]"
        max_ref = 6400 if refer_content.startswith("[转发聊天记录") else 180
        refer_short = refer_content[:max_ref]
        if title and refer_short:
            who = f"{refer_name}：" if refer_name else ""
            return f"{title}\n[引用 {who}{refer_short}]"
        return title

    # Type 19 (or Type 40 wrapper for 19): Forwarded chat history (合并转发聊天记录，支持递归拆套娃)
    if app_type == "19" or (app_type == "40" and (_xml_text(appmsg, "realinnertype") or _fallback("realinnertype")) == "19"):
        record = ForwardRecord.parse(fragment)
        return record.summary() if record else f"[转发聊天记录] {title}\n{des[:600]}".strip()

    # Share cards (Xiaohongshu, Bilibili, Zhihu, WeChat articles, mini-programs, etc.)
    if title or url or des:
        label = f"[{appname}分享]" if appname else "[分享卡片]"
        lines = [f"{label} {title}".strip()]
        if des and des != title:
            lines.append(f"摘要：{des[:300]}")
        if url and not url.startswith("https://support.weixin.qq.com/"):
            lines.append(f"链接：{url}")
        return "\n".join(lines)
    return ""


def _resolve_mentioned_user_ids(
    text: str,
    members_map: dict[str, str],
    *,
    member_aliases: dict[str, list[str]] | None = None,
    self_username: str = "",
    self_nick: str = "",
) -> list[str]:
    """Uniquely resolve `@nickname` or `@alias` mentions in group text to member wxids (longest-first token match)."""
    if not text or "@" not in text or not members_map:
        return []
    bot_nick_low = (self_nick or "").strip().lower()
    by_name: dict[str, list[str]] = {}
    alias_src = member_aliases or {}
    for uid, nick in members_map.items():
        if self_username and uid == self_username:
            continue
        names = [nick, *(alias_src.get(uid) or ())]
        for raw_n in names:
            n = (raw_n or "").strip()
            low = n.lower()
            if not n or (bot_nick_low and low == bot_nick_low):
                continue
            lst = by_name.setdefault(low, [])
            if uid not in lst:
                lst.append(uid)
    found: list[str] = []
    # Match longest nicknames first with pre-@ and post-name token boundaries
    remaining = text
    for name_low in sorted(by_name.keys(), key=len, reverse=True):
        uids = by_name[name_low]
        pat = re.compile(
            rf"(?<![A-Za-z0-9._%+-])@{re.escape(name_low)}(?=[\u2005\s,，。！？!?]|$)",
            re.IGNORECASE,
        )
        if pat.search(remaining):
            remaining = pat.sub("", remaining)
            if len(uids) == 1 and uids[0] not in found:
                found.append(uids[0])
    return found


def _is_supported_msg_type(msg_type: str) -> bool:
    return (
        msg_type in ("\u6587\u672c", "\u56fe\u7247", "\u52a8\u753b\u8868\u60c5", "\u6587\u4ef6/\u94fe\u63a5/\u5361\u7247", "\u89c6\u9891", "\u8bed\u97f3")
        or ("\u94fe\u63a5" in msg_type)
        or ("\u5361\u7247" in msg_type)
        or ("\u5f15\u7528" in msg_type)
        or ("\u6587\u4ef6" in msg_type)
    )


def probe_desktop(stop, status, offline):
    """Only observe top-level window metadata. Never activate or dismiss anything."""
    while not stop.is_set():
        login = desktop = window = "unknown"
        try:
            import psutil
            import uiautomation as auto
            if not any((p.info.get("name") or "").lower() in {"weixin.exe", "wechat.exe"}
                       for p in psutil.process_iter(["name"])):
                login = "offline"
            else:
                with auto.UIAutomationInitializerInThread():
                    login, window = window_facts(auto.GetRootControl().GetChildren(),
                                                 ctypes.windll.user32.IsWindowEnabled)
            desktop = "available" if ctypes.windll.user32.GetForegroundWindow() else "unknown"
        except Exception:
            pass
        if login == "offline":
            offline.set()
        elif login == "online":
            offline.clear()
        status.update(login=login, desktop=desktop, window=window, free=system_free_mib(),
                      probed=time.monotonic())
        stop.wait(5)


def main(*, db=None, stop=None, ready=None, managed=None, report=None, heartbeat=None) -> None:
    global journal
    if managed is not None and (not TEST_TARGET or TARGET not in managed):
        raise ValueError("Missing managed target")
    targets = managed if managed is not None else {TARGET}
    stop = stop or threading.Event()
    db = db if db is not None else WeChatDB()
    self_info = db.get_self_info()
    account = str(self_info.get("username") or getattr(db, "wxid", "") or "")
    if TEST_TARGET or not os.environ.get("LOCALAPPDATA"):
        journal = DeliveryJournal(JOURNAL_PATH)
    else:
        home = Path(os.environ["LOCALAPPDATA"]) / "WeChatAgent" / "receipts"
        journal = DeliveryJournal.for_account(home, account, JOURNAL_PATH)
    cache_retention = CacheRetention(LOCAL_DIR, account) if not TEST_TARGET else None
    desktop_status = {}
    offline = threading.Event()
    if not TEST_TARGET:
        threading.Thread(target=probe_desktop, args=(stop, desktop_status, offline),
                         name="wechat-status", daemon=True).start()
    target_name = db.get_nickname(TARGET) or TARGET

    print("[adapter] bridge:", BRIDGE, flush=True)
    print("[adapter] self:", self_info.get("nick_name"), self_info.get("username"), flush=True)
    print("[adapter] target:", target_name, TARGET, flush=True)
    print(
        "[adapter] delivery journal:",
        len(journal),
        "delivered;",
        len(journal.pending_receipts()),
        "receipt(s) pending",
        flush=True,
    )

    self_username = str(self_info.get("username") or "")
    self_nick = str(self_info.get("nick_name") or "").strip()
    gui_lock = threading.RLock()
    gui_holder: dict[str, WeChatGUI | None] = {"gui": None}
    last_emoji_hash: dict[str, str] = {"md5": ""}
    groups_lock = threading.RLock()
    enabled_groups: set[str] = set()
    attached_groups: set[str] = set()
    group_names: dict[str, str] = {}
    group_members: dict[str, dict[str, str]] = {}
    group_member_aliases: dict[str, dict[str, list[str]]] = {}
    group_unnamed: dict[str, bool] = {}
    group_ui_title: dict[str, str] = {}
    inbound_queue: queue.Queue[dict] = queue.Queue()
    records = RecordSlot(inbound_queue, stop)
    handoff = UpdateHandoff(RELEASE_HOST, inbound_queue, journal, stop) if RELEASE_HOST else None
    saved_img_key = ""
    try:
        if IMAGE_KEY_PATH.is_file():
            saved_img_key = IMAGE_KEY_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        saved_img_key = ""
    downloader = MediaDownloader(
        db,
        save_dir=str(INBOUND_MEDIA_DIR),
        image_key=(saved_img_key or None),
        image_key_scan_timeout=3.0,
    )
    if saved_img_key:
        print("[media] loaded persisted image_key", flush=True)

    def get_gui(refresh: bool = False) -> WeChatGUI:
        with gui_lock:
            cur = gui_holder["gui"]
            too_narrow = False
            if cur is not None:
                try:
                    w = int(getattr(cur, "width", 0) or 0)
                    if w <= 0 and hasattr(cur, "rect") and len(cur.rect) == 4:
                        w = int(cur.rect[2]) - int(cur.rect[0])
                    if 0 < w < 500:
                        too_narrow = True
                except Exception:
                    pass
            if refresh or cur is None or too_narrow:
                g = WeChatGUI()
                # Bind our already-verified WeChatDB directly so guia._get_db() never stalls
                # ~155s enumerating Weixin.exe handles via psutil.Process(pid).open_files().
                try:
                    g._cached_db = db
                    g._get_db = lambda _db=db: _db
                except Exception:
                    pass
                gui_holder["gui"] = g
            return gui_holder["gui"]

    img_key_backoff_until = {"ts": 0.0}

    def _download_image_bounded(conv_id: str, local_id: int, shard, timeout_s: float = 4.0) -> tuple[Path | None, str]:
        """Run downloader.download_image with a hard timeout so missing AES keys never stall inbound_worker."""
        if time.time() < img_key_backoff_until["ts"]:
            return None, "key_backoff"
        box: dict = {"path": None, "err": ""}

        def _worker() -> None:
            try:
                out = downloader.download_image(conv_id, local_id, tier="best", shard=shard)
                if out and Path(out).is_file():
                    box["path"] = Path(out)
            except Exception as exc:
                box["err"] = repr(exc)

        th = threading.Thread(target=_worker, name=f"img-dl-{local_id}", daemon=True)
        th.start()
        th.join(timeout=timeout_s)
        if th.is_alive():
            # wechatauto blocks up to 60-120s waiting for user to click a photo when AES key is absent
            img_key_backoff_until["ts"] = time.time() + 600.0
            print("[inbound:img-timeout]", local_id, f"exceeded {timeout_s}s (backing off 600s)", flush=True)
            return None, "timeout"
        err = box["err"]
        if err and ("ImageKeyUnavailable" in err or "AES" in err):
            img_key_backoff_until["ts"] = time.time() + 600.0
            print("[inbound:img-key-missing]", local_id, err[:160], flush=True)
            return None, "key_unavailable"
        if err:
            print("[inbound:img-retry]", local_id, err[:160], flush=True)
        return box["path"], err

    def extract_image_payload(
        msg: dict,
        msg_type: str,
        *,
        conv_id: str = TARGET,
        display_name: str = "",
        allow_photo_gui_capture: bool = True,
        allow_sticker_gui_capture: bool = True,
    ) -> tuple[str, str, str, str]:
        """Return (fallback_text, media_kind, image_b64, image_mime)."""
        chat_label = display_name or db.get_nickname(conv_id) or conv_id
        local_id = int(msg.get("local_id") or 0)
        shard = msg.get("shard") or None

        if msg_type == "\u56fe\u7247":
            saved_path: Path | None = None
            delays = (0.3,) if not allow_sticker_gui_capture else (0.3, 0.6)
            for delay in delays:
                saved_path, err = _download_image_bounded(conv_id, local_id, shard, timeout_s=2.0)
                if saved_path is not None:
                    break
                if err in ("timeout", "key_unavailable", "key_backoff"):
                    break
                time.sleep(delay)

            if saved_path is not None:
                try:
                    b64, mime = prepare_upload_image(saved_path)
                    return "[用户发送了一张图片]", "image", b64, mime
                except Exception as exc:
                    print("[inbound:img-decode-err]", saved_path, repr(exc), flush=True)
                finally:
                    try:
                        saved_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            # Fallback to rendered bubble capture when V2 AES key is unavailable (works for DM & group photos)
            if allow_photo_gui_capture:
                try:
                    time.sleep(0.5)
                    records.yield_desktop()
                    with gui_lock:
                        cap_path = capture_inbound_emoji(get_gui(), chat_label)
                    if cap_path and cap_path.is_file():
                        try:
                            b64, mime = prepare_upload_image(cap_path)
                            return "[用户发送了一张图片]", "image", b64, mime
                        finally:
                            cap_path.unlink(missing_ok=True)
                except Exception as exc:
                    print("[inbound:img-cap-err]", local_id, repr(exc), flush=True)

            return ("[图片]" if not allow_sticker_gui_capture else "[用户发送了一张图片，但本地未能提取图片文件]"), "image", "", ""

        # Animated sticker (动画表情): in groups skip GUI capture so ambient stickers never steal gui_lock
        if not allow_sticker_gui_capture:
            return "[表情包]", "sticker", "", ""

        # DM sticker: wait for WeChat to render & scroll to newest bubble
        time.sleep(1.0)
        try:
            b64, mime = "", "image/jpeg"
            for attempt in range(2):
                records.yield_desktop()
                with gui_lock:
                    cap_path = capture_inbound_emoji(get_gui(), chat_label)
                if not cap_path or not cap_path.is_file():
                    break
                try:
                    b64, mime = prepare_upload_image(cap_path)
                finally:
                    cap_path.unlink(missing_ok=True)
                cur_md5 = hashlib.md5(b64.encode("ascii")).hexdigest()
                if attempt == 0 and last_emoji_hash["md5"] and cur_md5 == last_emoji_hash["md5"]:
                    print("[inbound:emoji-recapture-same]", local_id, flush=True)
                    time.sleep(0.9)
                    continue
                last_emoji_hash["md5"] = cur_md5
                break
            if b64:
                return "[用户发送了一个表情包]", "sticker", b64, mime
        except Exception as exc:
            print("[inbound:emoji-cap-err]", local_id, repr(exc), flush=True)

        return "[用户发送了一个动画表情，但未能截到画面]", "sticker", "", ""

    def read_photo(body, msg, *, probe=False):
        room, title = body["conversationId"], body.get("groupName", "")
        worker = records if probe else photos
        tag = "[photo-check]" if probe else "[photo]"

        def unavailable(reason):
            print(tag, reason, flush=True)
            return "", ""

        def current():
            with groups_lock:
                return (room in enabled_groups and body["accountId"] == self_username
                        and not offline.is_set() and not stop.is_set())

        if not current():
            return unavailable("inactive")
        # Local probes exercise only WeChat's own export, with no upload.
        if saved_img_key and not probe:
            photo, _ = _download_image_bounded(room, msg["local_id"], msg.get("shard"), timeout_s=2.0)
            if photo:
                try:
                    return prepare_upload_image(photo) if current() else ("", "")
                finally:
                    photo.unlink(missing_ok=True)
        with groups_lock:
            if (not title or group_names.get(room) != title
                    or sum(name == title for name in group_names.values()) != 1):
                return unavailable("ambiguous_room")
        if not current() or (not probe and not photos.wait_for_idle()):
            return unavailable("desktop_busy")
        anchors = {}
        source = PhotoSource.resolve(db, body, msg, _decompress_db_content, anchors=anchors)
        if not source:
            return unavailable("source_unavailable")
        if worker.is_set() or not current():
            return unavailable("interrupted")
        INBOUND_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="record-", dir=INBOUND_MEDIA_DIR) as folder:
            if not gui_lock.acquire(timeout=.5 if probe else 4.0):
                return unavailable("desktop_busy")
            try:
                import uiautomation as auto
                with auto.UIAutomationInitializerInThread():
                    if worker.is_set() or not current():
                        return unavailable("interrupted")
                    # Leave time for a short viewport search and native Save dialog,
                    # within the worker's 30s and the gateway's 35s wait.
                    viewer = RecordViewer(get_gui(), downloader, title, True, worker, anchors=anchors, timeout=26)
                    path = viewer.photo(source, Path(folder).resolve())
                    if probe or not path:
                        print(tag, json.dumps(viewer.stats, sort_keys=True), flush=True)
            finally:
                gui_lock.release()
            return prepare_upload_image(path) if path and current() else ("", "")

    def send_photo(body):
        final = body["state"] == "ready"
        return retry_json("POST", "/wechat/agent/media", body, timeout=20 if final else 3, attempts=2)

    photos = PhotoWorker(inbound_queue, stop, send_photo, read_photo)

    def record_reader(label, group, anchors, files, *, timeout=45):
        def desktop(reader, record, folder):
            if records.is_set() or offline.is_set() or not gui_lock.acquire(timeout=.5):
                return
            try:
                import uiautomation as auto
                with auto.UIAutomationInitializerInThread():
                    viewer = RecordViewer(get_gui(), downloader, label, group, records,
                                          anchors=anchors, timeout=timeout)
                    viewer.accepted, viewer.stats = reader.accepted, reader.stats
                    yield from viewer.export(record, folder)
            finally:
                gui_lock.release()

        # Use only an already provisioned decoder. Do not start key discovery on a record read.
        return RecordReader(files, downloader.decrypt_image if saved_img_key else None, desktop)

    def read_forward(payload, label, original, msg):
        if original:
            probe = {key: payload.get(key) for key in ("accountId", "conversationId", "isGroup", "rawMsgType", "rawPayload")}
            try:
                if http_json("POST", "/wechat/agent/forward-policy", probe, timeout=2).get("cached") is True:
                    return
            except (OSError, ValueError):
                pass
            anchors, files = original[0][2:]
        else:
            room = payload["conversationId"]
            row = db.get_message_row(room, int(msg.get("local_id") or 0), shard=msg.get("shard"))
            anchors, files = {}, RecordFiles.from_row(db, room, row, payload.get("serverMsgId"))
        reader = record_reader(label, bool(payload.get("isGroup")), anchors, files)
        attach_forward_images(payload, reader, prepare_upload_image, INBOUND_MEDIA_DIR,
                              source=original[0][:2] if original else None)

    def run_record_check(item):
        room, title, sid = item["_record_check"]
        with groups_lock:
            if room not in enabled_groups or group_names.get(room) != title:
                return
        # Local diagnostics never post an event, send a message or call the model.
        if item.get("_photo_check"):
            for msg in db.get_messages(room, limit=120):
                if msg.get("type") != "图片" or not msg.get("local_id"):
                    continue
                row = db.get_message_row(room, msg["local_id"], shard=msg.get("shard"))
                if row and str(row.get("server_id") or "") == sid:
                    body = dict(accountId=self_username, conversationId=room, groupName=title, serverMsgId=sid)
                    data, mime = read_photo(body, msg, probe=True)
                    print("[photo-check] encoded", bool(data and mime), flush=True)
                    return
            print("[photo-check] not_found", flush=True)
            return
        anchors, locations = {}, []
        raw = lookup_forward(db, room, sid, _decompress_db_content, anchors=anchors, locations=locations)
        stats = {"found": bool(raw), "anchors": len(anchors)}
        if raw:
            reader = record_reader(title, True, anchors, locations[0] if locations else None, timeout=55)
            sample = {"rawPayload": raw, "rawMsgType": "card"}
            attach_forward_images(sample, reader, prepare_upload_image, INBOUND_MEDIA_DIR)
            stats.update(reader.stats, verified=len(sample.get("forwardImages", ())))
        print("[record-check]", json.dumps(stats, sort_keys=True), flush=True)

    def upload_record(payload, label, original, msg):
        try:
            read_forward(payload, label, original, msg)
        except Exception as exc:
            print("[record] unavailable", type(exc).__name__, flush=True)
        if payload.get("isGroup"):
            with groups_lock:
                if payload["conversationId"] not in enabled_groups:
                    return
        retry_json("POST", "/wechat/agent/events", payload,
                   timeout=25 if payload.get("forwardImages") else 12,
                   attempts=4 if payload.get("isGroup") else 5)

    def defer_record(payload, label, original, msg):
        if managed is not None or offline.is_set() or not label:
            return False
        if payload.get("isGroup"):
            with groups_lock:
                if (payload["conversationId"] not in enabled_groups
                        or sum(name == label for name in group_names.values()) != 1):
                    return False
        if not needs_record_images(payload, original[0][1] if original else ""):
            return False
        # If the desktop is already busy, still deliver the text and image positions.
        return records.submit(upload_record, payload, label, original, msg)

    def inbound_worker() -> None:
        print("[inbound] worker ready (DM text+image+sticker + group ambient/@)", flush=True)
        while True:
            item = inbound_queue.get()
            deferred = False
            try:
                if "_record_check" in item:
                    deferred = records.submit(run_record_check, item)
                    if not deferred:
                        print('[record-check] {"busy":true}', flush=True)
                    continue
                is_group = bool(item.get("_is_group"))
                conv_id = str(item.get("_conv_id") or TARGET)
                if managed is not None and conv_id not in managed:
                    continue
                msg = item.get("_msg") or item
                original = []
                msg_type = str(msg.get("type") or "")
                server_msg_id = str(msg.get("server_id") or "").strip()
                if server_msg_id == "0":
                    server_msg_id = ""
                source_time = float(msg.get("create_time") or 0)
                event_id = "wechat:{}:{}:{}".format(
                    conv_id,
                    msg.get("create_time") or 0,
                    msg.get("local_id") or 0,
                )

                if is_group:
                    raw_sender = str(msg.get("sender_username") or "").strip()
                    if raw_sender.isdigit():
                        raw_sender = ""
                    raw_content = str(msg.get("content") or "")
                    sender_wxid, stripped_raw = split_group_content(raw_content, raw_sender)
                    clean_text = stripped_raw
                    with groups_lock:
                        g_name = group_names.get(conv_id) or db.get_nickname(conv_id) or conv_id
                        m_map = dict(group_members.get(conv_id) or {})
                        m_aliases = dict(group_member_aliases.get(conv_id) or {})
                        sender_name = m_map.get(sender_wxid) or ""
                        sender_aliases = list(m_aliases.get(sender_wxid) or ())
                    if not sender_name and sender_wxid:
                        sender_name = db.get_nickname(sender_wxid) or sender_wxid

                    media_kind = ""
                    img_b64 = ""
                    img_mime = ""
                    deferred_photo = msg_type == "图片" and not TEST_TARGET and managed is None
                    if deferred_photo:
                        clean_text = "[图片]"
                        if not server_msg_id and msg.get("local_id"):
                            try:
                                row = db.get_message_row(conv_id, msg["local_id"], shard=msg.get("shard"))
                                candidate = str((row or {}).get("server_id") or "").strip()
                                server_msg_id = "" if candidate == "0" else candidate
                            except Exception:
                                server_msg_id = ""
                    elif msg_type in ("\u56fe\u7247", "\u52a8\u753b\u8868\u60c5"):
                        clean_text, media_kind, img_b64, img_mime = extract_image_payload(
                            msg,
                            msg_type,
                            conv_id=conv_id,
                            display_name=g_name,
                            allow_photo_gui_capture=True,
                            allow_sticker_gui_capture=False,
                        )
                    elif msg_type == "\u89c6\u9891":
                        clean_text = "[\u89c6\u9891]"
                    elif msg_type == "\u8bed\u97f3":
                        clean_text = "[\u8bed\u97f3]"
                    elif msg_type != "\u6587\u672c":
                        local_id = int(msg.get("local_id") or 0)
                        if not server_msg_id and local_id > 0:
                            try:
                                r_meta = db.get_message_row(conv_id, local_id, shard=msg.get("shard"))
                                if r_meta and r_meta.get("server_id"):
                                    sid_cand = str(r_meta.get("server_id") or "").strip()
                                    if sid_cand and sid_cand != "0":
                                        server_msg_id = sid_cand
                            except Exception:
                                pass
                        expanded_raw = _resolve_full_record_xml(
                            db, conv_id, local_id, stripped_raw or raw_content, wait_s=5.0,
                            shard=msg.get("shard"), server_id=server_msg_id,
                        )
                        if expanded_raw and expanded_raw != stripped_raw:
                            stripped_raw = expanded_raw
                        clean_text = parse_appmsg_xml(stripped_raw or raw_content, db=db, conv_id=conv_id,
                                                       original=original)
                        # Preserve the original quote server id for strict scope-bound lookup.
                        if not clean_text and not stripped_raw:
                            continue
                    if not clean_text and not stripped_raw:
                        continue
                    if self_username and sender_wxid == self_username:
                        continue

                    bot_group_nick = (m_map.get(self_username) or "").strip() if self_username else ""
                    bot_mention_names = [
                        n
                        for n in (
                            bot_group_nick,
                            self_nick,
                            *(m_aliases.get(self_username) or () if self_username else ()),
                        )
                        if n
                    ]
                    own_text = clean_text.partition("\n[引用 ")[0]
                    if clean_text.startswith("[转发聊天记录]"):
                        own_text = ""
                    at_user_ids: tuple[str, ...] = ()
                    if "@" in own_text:
                        raw_src = msg.get("source")
                        if not raw_src and msg.get("local_id"):
                            try:
                                row_src = db.get_message_row(conv_id, int(msg["local_id"]), shard=msg.get("shard"))
                                raw_src = (row_src or {}).get("source")
                            except Exception:
                                raw_src = None
                        if raw_src:
                            at_user_ids = parse_at_user_ids(_decompress_db_content(raw_src))
                    mentioned = (
                        (bool(self_username) and self_username in at_user_ids)
                        or any(f"@{bn}" in own_text for bn in bot_mention_names)
                    )
                    if TEST_TARGET:
                        if not sender_wxid or sender_wxid == self_username:
                            continue
                        if managed is None:
                            mentioned = msg_type == "文本"
                        elif not managed[conv_id]["all"] and not mentioned and msg_type != "语音":
                            continue
                    mentioned_uids = _resolve_mentioned_user_ids(
                        own_text,
                        m_map,
                        member_aliases=m_aliases,
                        self_username=self_username,
                        self_nick=bot_group_nick or self_nick,
                    )
                    for uid in at_user_ids:
                        if uid != self_username and uid not in mentioned_uids:
                            mentioned_uids.append(uid)
                    payload = {
                        "eventId": event_id,
                        "conversationId": conv_id,
                        "text": clean_text,
                        "isGroup": True,
                        "groupName": g_name,
                        "senderId": sender_wxid,
                        "senderName": sender_name or "群友",
                        "senderAliases": sender_aliases,
                        "mentioned": mentioned,
                        "mentionedUserIds": mentioned_uids,
                        "botGroupNick": bot_group_nick or self_nick,
                        "serverMsgId": server_msg_id,
                        "sourceTime": source_time,
                        "ingestMode": "live",
                        "rawMsgType": msg_type,
                        "rawPayload": stripped_raw[:120000],
                        "accountId": self_username,
                    }
                    if deferred_photo and sender_wxid and self_username:
                        photo_msg = {key: msg.get(key) for key in ("local_id", "shard", "sort_seq")}
                        try:
                            deferred = photos.submit(payload, photo_msg)
                            continue
                        except urllib.error.HTTPError as exc:
                            if exc.code != 404:
                                raise
                            # A rolled-back gateway understands only the legacy upload.
                            img_b64, img_mime = read_photo(payload, photo_msg)
                            media_kind = "image"
                    attach_voice(payload, msg, db, downloader, http_json)
                    attach_inbound_document(payload, stripped_raw or raw_content, account=self_username)
                    if original:
                        deferred = defer_record(payload, g_name, original, msg)
                        if deferred:
                            continue
                    if media_kind:
                        payload["mediaKind"] = media_kind
                    if img_b64:
                        payload["imageBase64"] = img_b64
                        payload["imageMime"] = img_mime
                    result = retry_json(
                        "POST",
                        "/wechat/agent/events",
                        payload,
                        timeout=25 if (img_b64 or payload.get("forwardImages") or payload.get("fileBase64") or payload.get("quotedFileBase64")) else 12,
                        attempts=4,
                    )
                    print(
                        "[inbound:group]",
                        g_name,
                        sender_name or sender_wxid,
                        "srv=" + (server_msg_id or "-"),
                        "mentioned=" + str(mentioned),
                        "has_img=" + str(bool(img_b64)),
                        "ambient=" + str(result.get("ambient")),
                        repr(clean_text[:80]),
                        flush=True,
                    )
                    continue

                raw_dm = str(msg.get("content") or "").strip()
                dm_base = {
                    "eventId": event_id,
                    "conversationId": conv_id,
                    "senderId": conv_id,
                    "senderName": managed[conv_id]["name"] if managed else target_name,
                    "serverMsgId": server_msg_id,
                    "sourceTime": source_time,
                    "ingestMode": "live",
                    "rawMsgType": msg_type,
                    "rawPayload": raw_dm[:48000],
                    "accountId": self_username,
                }
                if msg_type == "语音":
                    payload = {**dm_base, "text": "[语音]"}
                    attach_voice(payload, msg, db, downloader, http_json)
                    retry_json("POST", "/wechat/agent/events", payload, timeout=25, attempts=4)
                elif msg_type == "\u6587\u672c":
                    text = raw_dm
                    if not text:
                        continue
                    payload = {**dm_base, "text": text}
                    result = retry_json("POST", "/wechat/agent/events", payload, timeout=12, attempts=5)
                    print(
                        "[inbound]",
                        event_id,
                        "created=" + str(result.get("created")),
                        repr(text),
                        flush=True,
                    )
                elif msg_type in ("\u56fe\u7247", "\u52a8\u753b\u8868\u60c5"):
                    text, media_kind, img_b64, img_mime = extract_image_payload(msg, msg_type)
                    payload = {**dm_base, "text": text, "mediaKind": media_kind}
                    if img_b64:
                        payload["imageBase64"] = img_b64
                        payload["imageMime"] = img_mime
                    result = retry_json("POST", "/wechat/agent/events", payload, timeout=25, attempts=4)
                    print(
                        "[inbound:media]",
                        event_id,
                        "kind=" + media_kind,
                        "has_img=" + str(bool(img_b64)),
                        "b64_kb=" + str(len(img_b64) // 1024),
                        "created=" + str(result.get("created")),
                        "capturedSticker=" + str(result.get("capturedSticker")),
                        flush=True,
                    )
                else:
                    local_id = int(msg.get("local_id") or 0)
                    expanded_dm = _resolve_full_record_xml(db, conv_id, local_id, raw_dm, wait_s=5.0,
                                                          shard=msg.get("shard"), server_id=server_msg_id)
                    text = parse_appmsg_xml(expanded_dm, db=db, conv_id=conv_id, original=original)
                    if not text and not expanded_dm:
                        continue
                    dm_raw_payload = expanded_dm[:120000]
                    payload = {**dm_base, "rawPayload": dm_raw_payload, "text": text or f"[{msg_type}]"}
                    attach_voice(payload, msg, db, downloader, http_json)
                    attach_inbound_document(payload, expanded_dm, account=self_username)
                    deferred = defer_record(payload, dm_base["senderName"], original, msg)
                    if deferred:
                        continue
                    result = retry_json("POST", "/wechat/agent/events", payload,
                                        timeout=25 if (payload.get("forwardImages") or payload.get("fileBase64") or payload.get("quotedFileBase64")) else 12, attempts=5)
                    print(
                        "[inbound:card]",
                        event_id,
                        "created=" + str(result.get("created")),
                        repr((text or msg_type)[:100]),
                        flush=True,
                    )
            except Exception as exc:
                print("[inbound:error]", repr(exc), flush=True)
            finally:
                if not deferred:
                    inbound_queue.task_done()

    def on_message(msg, listener, peer=TARGET) -> None:
        if stop.is_set():
            return
        if TEST_TARGET and managed is None and msg.get("type") not in ("文本", "语音"):
            return
        sender_username = str(msg.get("sender_username") or "")
        sender_id = int(msg.get("sender_id") or 0)
        if sender_id == 2 or (self_username and sender_username == self_username):
            return
        if sender_username and sender_username != peer:
            return
        msg_type = str(msg.get("type") or "")
        if not _is_supported_msg_type(msg_type):
            return
        inbound_queue.put({"_is_group": False, "_conv_id": peer, "_msg": dict(msg)})

    def make_group_callback(room_id: str):
        def on_group_message(msg, _listener) -> None:
            if stop.is_set() or (TEST_TARGET and managed is None and msg.get("type") != "文本"):
                return
            sender_username = str(msg.get("sender_username") or "")
            sender_id = int(msg.get("sender_id") or 0)
            if self_username and sender_username == self_username:
                return
            if not sender_username and sender_id == 2:
                return
            msg_type = str(msg.get("type") or "")
            if not _is_supported_msg_type(msg_type):
                return
            inbound_queue.put({"_is_group": True, "_conv_id": room_id, "_msg": dict(msg)})

        return on_group_message

    desktop_ready = threading.Event()
    desktop_failed = threading.Event()
    if managed is not None:
        from .managed import DesktopSender
        sender = DesktopSender(stop, report or (lambda *_: None))

    def window_blocked():
        return (desktop_status.get("window") == "blocked"
                and time.monotonic() - desktop_status.get("probed", 0) <= 30)

    def outbound_loop() -> None:
        if managed is not None:
            try:
                if not sender.connect():
                    raise RuntimeError("Desktop unavailable")
            except Exception:
                desktop_failed.set()
                return
            finally:
                desktop_ready.set()
        print("[outbound] sender ready", flush=True)

        while not stop.is_set():
            try:
                if offline.is_set() or window_blocked():
                    stop.wait(2)
                    continue
                wait = 1 if TEST_TARGET else 20
                packet = http_json("GET", f"/wechat/agent/next?wait={wait}&instanceId={INSTANCE_ID}", timeout=35)
                command = packet.get("command")
                if not command:
                    continue

                records.yield_desktop()
                photos.yield_desktop()
                command_id = str(command.get("id") or "")
                conversation_id = str(command.get("conversationId") or "")
                kind = str(command.get("kind") or "text")
                text = str(command.get("text") or "")

                if journal.contains(command_id):
                    journal.queue_receipt(command_id)
                    receipt_wake.set()
                    continue
                with groups_lock:
                    is_allowed = (conversation_id in targets) or (conversation_id in enabled_groups)
                    cached_gname = group_names.get(conversation_id, "")

                if TEST_TARGET and (conversation_id not in targets or
                                    (managed is None and kind not in ("voice", "text")) or
                                    (managed is not None and kind == "forward_bundle")):
                    acknowledge_failure(command, "outside_voice_test")
                    continue

                if not is_allowed:
                    print("[outbound:reject]", conversation_id, flush=True)
                    acknowledge_failure(command, "conversation_not_whitelisted")
                    continue

                display_name = cached_gname or db.get_nickname(conversation_id) or conversation_id
                if managed is not None and (stop.is_set() or conversation_id not in managed or db.wxid != managed[conversation_id]["account"]
                                or display_name != managed[conversation_id]["name"]):
                    acknowledge_failure(command, "managed_target_changed")
                    continue
                if offline.is_set():
                    acknowledge_failure(command, "offline_before_submit")
                    continue
                input_deadline = time.monotonic() + 17
                if stop.is_set() or window_blocked() or not begin_delivery(command, journal, INSTANCE_ID, http_json):
                    continue
                print(
                    "[outbound]",
                    command_id,
                    "kind=" + kind,
                    "target=" + ("group" if conversation_id.endswith("@chatroom") else "dm"),
                    flush=True,
                )

                forward_server_id = ""
                before_rows = db.get_messages(conversation_id, limit=1)
                before_sort_seq = int(before_rows[0].get("sort_seq") or 0) if before_rows else 0

                def _is_self_row(row: dict) -> bool:
                    su = str(row.get("sender_username") or "")
                    if self_username and su == self_username:
                        return True
                    return int(row.get("sender_id") or 0) == 2

                def _verify_in_db(
                    expected_kind: str,
                    expected_text: str,
                    timeout_s: float = 5.0,
                    expected_count: int = 1,
                ) -> bool:
                    deadline = time.time() + timeout_s
                    target_n = max(1, int(expected_count))
                    while time.time() < deadline:
                        recent = db.get_messages(conversation_id, limit=max(10, target_n + 6))
                        matched_n = 0
                        for row in recent:
                            if int(row.get("sort_seq") or 0) <= before_sort_seq:
                                continue
                            if not _is_self_row(row):
                                continue
                            if expected_kind == "voice":
                                if row.get("type") in ("语音", "voice"):
                                    matched_n += 1
                            elif expected_kind == "image":
                                if str(row.get("type") or "") == "\u56fe\u7247":
                                    matched_n += 1
                            elif expected_kind == "file":
                                rtype = str(row.get("type") or "")
                                if rtype in ("\u6587\u4ef6/\u94fe\u63a5/\u5361\u7247", "\u6587\u4ef6"):
                                    matched_n += 1
                            elif expected_kind == "video":
                                rtype = str(row.get("type") or "")
                                if rtype in ("\u89c6\u9891", "\u6587\u4ef6/\u94fe\u63a5/\u5361\u7247", "\u6587\u4ef6"):
                                    matched_n += 1
                            elif expected_kind == "forward":
                                rtype = str(row.get("type") or "")
                                if rtype in ("\u6587\u4ef6/\u94fe\u63a5/\u5361\u7247", "\u804a\u5929\u8bb0\u5f55"):
                                    matched_n += 1
                            elif expected_kind == "addressed_text":
                                from addressing import verify_addressed_content

                                raw_c = str(row.get("content") or "")
                                _, stripped_c = split_group_content(raw_c)
                                if verify_addressed_content(stripped_c or raw_c, expected_text):
                                    matched_n += 1
                            else:
                                raw_c = str(row.get("content") or "")
                                _, stripped_c = split_group_content(raw_c)
                                if raw_c == expected_text or stripped_c == expected_text:
                                    matched_n += 1
                            if matched_n >= target_n:
                                return True
                        time.sleep(0.35)
                    # For multi-image batches, if at least 1 image landed in DB, accept rather than re-sending duplicates
                    if expected_kind == "image" and target_n > 1:
                        recent = db.get_messages(conversation_id, limit=max(12, target_n + 6))
                        landed = sum(
                            1
                            for row in recent
                            if int(row.get("sort_seq") or 0) > before_sort_seq
                            and _is_self_row(row)
                            and str(row.get("type") or "") == "\u56fe\u7247"
                        )
                        return landed > 0
                    return False

                def _is_ok(resp) -> bool:
                    if not resp:
                        return False
                    if type(resp) is dict:
                        return str(resp.get("status") or "").lower() in ("success", "ok", "\u6210\u529f")
                    return bool(resp)

                def _open_group_ui(gui: WeChatGUI, *, send_text=False):
                    with groups_lock:
                        g_name = group_names.get(conversation_id) or ""
                        is_un = group_unnamed.get(conversation_id, g_name.endswith("@chatroom"))
                        m_nicks = [
                            n for uid, n in (group_members.get(conversation_id) or {}).items()
                            if uid != self_username and n
                        ]
                        all_nicks = list((group_members.get(conversation_id) or {}).values())
                        cached_ui = group_ui_title.get(conversation_id, "")

                    uia = gui._get_uia()

                    def _title_matches_unnamed(title: str) -> bool:
                        t = (title or "").strip()
                        if not t:
                            return False
                        hits = sum(1 for n in all_nicks if n and n in t)
                        if hits >= 2:
                            return True
                        if hits >= 1 and ("\u3001" in t or "," in t or "(" in t or "\uff08" in t):
                            return True
                        return False

                    def _title_matches_group(title: str) -> bool:
                        t = (title or "").strip()
                        if not t:
                            return False
                        if is_un or not g_name or g_name.endswith("@chatroom"):
                            return _title_matches_unnamed(t)
                        if t == g_name:
                            return True
                        if t.startswith(g_name + "(") or t.startswith(g_name + " (") or t.startswith(g_name + "\uff08") or t.startswith(g_name + " \uff08"):
                            return True
                        return False

                    def _verify_current_is_group(fallback_label: str = "") -> bool:
                        if uia is not None:
                            cur_t = (uia.current_chat() or "").strip()
                            if cur_t:
                                return _title_matches_group(cur_t)
                        return _title_matches_group(fallback_label)

                    if send_text:
                        # The control can retain a stale title while the editor is blocked.
                        # Recheck both the actual group and the active window on each write.
                        import win32gui
                        hwnd = gui.main_hwnd

                        def active():
                            return (win32gui.GetForegroundWindow() == hwnd and win32gui.IsWindowEnabled(hwnd)
                                    and not win32gui.IsIconic(hwnd))

                        def allowed():
                            return (not offline.is_set() and not stop.is_set() and not window_blocked()
                                    and time.monotonic() < input_deadline)

                        if not win32gui.IsWindowEnabled(hwnd):
                            return "text_window_blocked"
                        if not allowed() or not _open_group_ui(gui):
                            return "group_chat_open_failed"
                        addr = command.get("addressing") if isinstance(command.get("addressing"), dict) else None
                        if addr:
                            from addressing import submit_addressed_group_text

                            stage_a, verify_body = submit_addressed_group_text(
                                uia, gui, text, addr, _title_matches_group, active, allowed,
                                gate=lambda: wx_rhythm.gate("send"),
                            )
                            addressed_verify["body"] = verify_body
                            return stage_a
                        return submit_group_text(uia, text, _title_matches_group, active, allowed,
                                                 gate=lambda:wx_rhythm.gate("send"))

                    if TEST_TARGET:
                        expected = managed[conversation_id]["name"] if managed else os.environ.get("WECHAT_TEST_GROUP")
                        if not uia or g_name != expected:
                            return False
                        return (uia.current_chat() == g_name or
                                (uia.open_chat(g_name, section="群聊") and uia.current_chat() == g_name))

                    # 1. Already on this group?
                    if uia is not None:
                        cur = (uia.current_chat() or "").strip()
                        if _title_matches_group(cur):
                            with groups_lock:
                                group_ui_title[conversation_id] = cur
                            return True

                    # 2. Named group direct open + verify
                    if not is_un and g_name and not g_name.endswith("@chatroom"):
                        if gui.open_chat(g_name) and _verify_current_is_group(g_name):
                            cur = (uia.current_chat() or "").strip() if uia is not None else g_name
                            with groups_lock:
                                group_ui_title[conversation_id] = cur or g_name
                            return True

                    # 3. Cached UI title (only if it passes strict group title check)
                    if cached_ui and _title_matches_group(cached_ui):
                        opened_cached = (
                            uia.open_chat(cached_ui, section="\u7fa4\u804a")
                            if uia is not None
                            else gui.open_chat(cached_ui)
                        )
                        if opened_cached:
                            time.sleep(0.25)
                            if _verify_current_is_group(cached_ui):
                                return True
                        with groups_lock:
                            group_ui_title.pop(conversation_id, None)

                    # 4. Fast UIA search under "群聊" section using member nicknames + STRICT title verification
                    # (Never trigger slow CPU OCR get_sessions() while UIA is available!)
                    if uia is not None:
                        # Prefer non-admin member nicknames first so we never hit the admin DM
                        ordered_nicks = [n for n in m_nicks if n != target_name] + [n for n in m_nicks if n == target_name]
                        search_kws = ordered_nicks[:3] + ([g_name] if g_name and not g_name.endswith("@chatroom") and g_name not in ordered_nicks[:3] else [])
                        for kw in search_kws:
                            if not kw:
                                continue
                            if uia.open_chat(kw, section="\u7fa4\u804a"):
                                time.sleep(0.3)
                                cur = (uia.current_chat() or "").strip()
                                if _title_matches_group(cur):
                                    with groups_lock:
                                        group_ui_title[conversation_id] = cur
                                    print("[outbound:group-opened-uia]", conversation_id, repr(cur), flush=True)
                                    return True
                                print("[outbound:group-uia-rejected]", conversation_id, "kw=", repr(kw), "opened=", repr(cur), flush=True)

                    return False

                is_group_conv = conversation_id.endswith("@chatroom")

                if managed is not None and kind in ("voice", "text"):
                    deadline = float(command["createdAt"]) + 30
                    if report:
                        sender.report = lambda stage, count: report(stage, count, command_id)
                    try:
                        if stop.is_set() or time.time() >= deadline:
                            acknowledge_failure(command, "managed_expired")
                            continue
                        clips = []
                        if kind == "voice":
                            names = json.loads(command["mediaFile"])
                            if (not isinstance(names, list) or len(names) != 1
                                    or not re.fullmatch(r"voice_[0-9a-f]{32}\.wav", names[0])):
                                raise ValueError("Invalid voice manifest")
                            clips = [http_bytes("/wechat/agent/media/" + names[0])]
                        if conversation_id not in managed:
                            acknowledge_failure(command, "managed_target_changed")
                            continue
                        result = sender.send(display_name, is_group_conv, text, clips, deadline)
                        if result in ("verify", "uncertain"):
                            sender.report("确认发送", sender.recoveries)
                            if not _verify_in_db(kind, text, timeout_s=5.0):
                                error = "voice_delivery_uncertain" if clips else "managed_text_unverified"
                                acknowledge_failure(command, error)
                                continue
                        elif result != "confirmed":
                            acknowledge_failure(command, result)
                            continue
                        journal.remember(command_id, attempt_fields(command, INSTANCE_ID))
                        receipt_wake.set()
                    except Exception as exc:
                        acknowledge_failure(command, "managed_" + kind + "_" + type(exc).__name__)
                    finally:
                        if not sender.blocked:
                            sender.report("已连接", sender.recoveries)
                    continue

                if kind == "voice":
                    desktop = None
                    try:
                        names = json.loads(command["mediaFile"])
                        if not isinstance(names, list) or not 1 <= len(names) <= 4 or not all(
                            re.fullmatch(r"voice_[0-9a-f]{32}\.wav", name) for name in names
                        ):
                            raise ValueError("invalid voice files")
                        clips = [http_bytes("/wechat/agent/media/" + name) for name in names]
                        with gui_lock:
                            gui = get_gui()
                            ui = gui._get_uia()
                            if ui is None:
                                raise RuntimeError("UIA unavailable")
                            if is_group_conv:
                                if not _open_group_ui(gui):
                                    raise RuntimeError("group unavailable")
                                target = ui.current_chat()
                            else:
                                target = display_name
                                if not ui.open_chat(target):
                                    raise RuntimeError("DM unavailable")
                            desktop = VoiceChat(ui, target)
                            send_clips(desktop, clips)
                        journal.remember(command_id, attempt_fields(command, INSTANCE_ID))
                        receipt_wake.set()
                        continue
                    except Exception as exc:
                        print("[voice:output]", type(exc).__name__, flush=True)
                        if desktop is not None and desktop.submitted:
                            acknowledge_failure(command, "voice_delivery_uncertain")
                            continue
                        # No voice was submitted. Use the ordinary verified text path once.
                        kind = "text"

                if is_group_conv:
                    if kind == "forward_bundle":
                        try:
                            bundle_obj = json.loads(text) if text else {}
                        except Exception:
                            bundle_obj = {}
                        bundle_text = str(bundle_obj.get("text") or "").strip()
                        bundle_items = list(bundle_obj.get("items") or [])
                        staging_chat = (
                            str(bundle_obj.get("stagingChat") or "").strip()
                            or FORWARD_STAGING_CHAT
                        )
                        img_items = [
                            it
                            for it in bundle_items
                            if isinstance(it, dict) and str(it.get("kind") or "image") != "video"
                        ]
                        vid_items = [
                            it
                            for it in bundle_items
                            if isinstance(it, dict) and str(it.get("kind") or "") == "video"
                        ]
                        local_imgs = download_media_batch(img_items) if img_items else []
                        local_videos: list[Path] = []
                        try:
                            for v_idx, vit in enumerate(vid_items):
                                vurl = str(vit.get("mediaUrl") or "")
                                vfile = str(vit.get("mediaFile") or f"video_{v_idx}.mp4")
                                if vurl:
                                    local_videos.append(
                                        download_outbound_video(vurl, vfile, f"{command_id}_{v_idx}")
                                    )
                            target_cands: list[str] = []
                            with groups_lock:
                                g_nm = group_names.get(conversation_id) or ""
                                ui_t = group_ui_title.get(conversation_id) or ""
                            for c in (
                                g_nm,
                                re.sub(r"\s*[(\uff08]\d+[)\uff09]\s*$", "", ui_t).strip(),
                                ui_t,
                                display_name,
                            ):
                                if c and not c.endswith("@chatroom") and c not in target_cands:
                                    target_cands.append(c)

                            direct_fallback = True
                            total_bundle_msgs = (1 if bundle_text else 0) + len(local_imgs) + len(local_videos)
                            if FORWARD_ENABLED and staging_chat and total_bundle_msgs >= 2:
                                with gui_lock:
                                    gui_inst = get_gui()
                                    response = merge_forward_via_staging(
                                        gui_inst,
                                        db,
                                        staging_chat=staging_chat,
                                        target_candidates=target_cands,
                                        bundle_text=bundle_text,
                                        local_imgs=local_imgs,
                                        local_videos=local_videos,
                                    )
                                if _is_ok(response) and _verify_in_db(
                                    "forward", "", timeout_s=15.0 if local_videos else 8.0
                                ):
                                    forward_server_id = verified_forward_id(
                                        db, conversation_id, before_sort_seq, _is_self_row, _decompress_db_content,
                                    )
                                    response = {"status": "success", "message": "group_forward_bundle_verified"}
                                    direct_fallback = False
                                else:
                                    direct_fallback = allow_direct_fallback(response)
                                    if not direct_fallback:
                                        response = {"status": "error", "message": "group_forward_unverified"}
                                    print(
                                        "[outbound:forward-check]",
                                        command_id,
                                        repr(response),
                                        flush=True,
                                    )

                            if direct_fallback:
                                # Automatic fallback: send text + batched images + videos directly to target group
                                with gui_lock:
                                    gui_inst = get_gui()
                                    if _open_group_ui(gui_inst):
                                        ok_fb = True
                                        if bundle_text:
                                            r_t = gui_inst.send_msg(bundle_text, who=None, verify=False)
                                            ok_fb = ok_fb and _is_ok(r_t)
                                            time.sleep(0.35)
                                        if ok_fb and local_imgs:
                                            r_i = send_images_batch_to_open_chat(gui_inst, local_imgs)
                                            ok_fb = ok_fb and _is_ok(r_i)
                                        if ok_fb and local_videos:
                                            for vp in local_videos:
                                                r_v = gui_inst.send_file(str(vp), who=None, verify=False)
                                                ok_fb = ok_fb and _is_ok(r_v)
                                                time.sleep(1.5)
                                        response = (
                                            {"status": "success", "message": "group_forward_fallback_sent"}
                                            if ok_fb
                                            else {"status": "error", "message": "group_forward_fallback_failed"}
                                        )
                                    else:
                                        response = {"status": "error", "message": "group_chat_open_failed"}
                                if _is_ok(response):
                                    if local_videos:
                                        verified_fb = _verify_in_db(
                                            "video",
                                            "",
                                            timeout_s=max(20.0, 15.0 * len(local_videos)),
                                            expected_count=len(local_videos),
                                        )
                                    elif local_imgs:
                                        verified_fb = _verify_in_db(
                                            "image",
                                            "",
                                            timeout_s=max(6.0, min(18.0, 1.2 * len(local_imgs))),
                                            expected_count=len(local_imgs),
                                        )
                                    else:
                                        verified_fb = _verify_in_db("text", bundle_text, timeout_s=5.0)
                                    if verified_fb:
                                        response = {"status": "success", "message": "group_forward_fallback_verified"}
                                    else:
                                        response = {"status": "error", "message": "group_forward_fallback_unverified"}
                        finally:
                            for vp in local_videos:
                                _cleanup_temp_video(vp)
                    elif kind == "video" and command.get("mediaUrl"):
                        media_url = str(command.get("mediaUrl"))
                        media_file = str(command.get("mediaFile") or "video.mp4")
                        local_vid: Path | None = None
                        try:
                            local_vid = download_outbound_video(media_url, media_file, command_id)
                            with gui_lock:
                                gui_inst = get_gui()
                                if _open_group_ui(gui_inst):
                                    response = gui_inst.send_file(str(local_vid), who=None, verify=False)
                                else:
                                    response = {"status": "error", "message": "group_chat_open_failed"}
                            if _is_ok(response) and _verify_in_db("video", "", timeout_s=25.0):
                                response = {"status": "success", "message": "group_video_verified"}
                            elif _is_ok(response):
                                response = {"status": "error", "message": "group_video_unverified"}
                        finally:
                            _cleanup_temp_video(local_vid)
                    elif kind == "image_batch":
                        try:
                            batch_obj = json.loads(text) if text else {}
                            batch_items = list(batch_obj.get("items") or [])
                        except Exception:
                            batch_items = []
                        local_imgs = download_media_batch(batch_items)
                        if not local_imgs:
                            response = {"status": "error", "message": "empty_image_batch"}
                        else:
                            with gui_lock:
                                gui_inst = get_gui()
                                if _open_group_ui(gui_inst):
                                    response = send_images_batch_to_open_chat(gui_inst, local_imgs)
                                else:
                                    response = {"status": "error", "message": "group_chat_open_failed"}
                            if _is_ok(response) and _verify_in_db(
                                "image",
                                "",
                                timeout_s=max(6.0, min(18.0, 1.2 * len(local_imgs))),
                                expected_count=len(local_imgs),
                            ):
                                response = {"status": "success", "message": "group_image_batch_verified"}
                            elif _is_ok(response):
                                response = {"status": "error", "message": "group_image_batch_unverified"}
                    elif kind == "image" and command.get("mediaUrl"):
                        media_url = str(command.get("mediaUrl"))
                        media_file = str(command.get("mediaFile") or "sticker.png")
                        local_img = download_sticker_cached(media_url, media_file)
                        with gui_lock:
                            gui_inst = get_gui()
                            if _open_group_ui(gui_inst):
                                response = gui_inst.send_image(str(local_img), who=None, verify=False)
                            else:
                                response = {"status": "error", "message": "group_chat_open_failed"}
                        if _is_ok(response) and _verify_in_db("image", "", timeout_s=5.0):
                            response = {"status": "success", "message": "group_image_verified"}
                        elif _is_ok(response):
                            response = {"status": "error", "message": "group_image_unverified"}
                    elif kind == "file" and command.get("mediaUrl"):
                        media_url = str(command.get("mediaUrl"))
                        media_file = str(command.get("mediaFile") or "attachment.bin")
                        local_file = download_outbound_file(media_url, media_file, command_id)
                        with gui_lock:
                            gui_inst = get_gui()
                            if _open_group_ui(gui_inst):
                                response = gui_inst.send_file(str(local_file), who=None, verify=False)
                            else:
                                response = {"status": "error", "message": "group_chat_open_failed"}
                        if _is_ok(response) and _verify_in_db("file", "", timeout_s=10.0):
                            response = {"status": "success", "message": "group_file_verified"}
                        elif _is_ok(response):
                            response = {"status": "error", "message": "group_file_unverified"}
                    else:
                        addressed_verify = {"body": ""}
                        with gui_lock:
                            gui_inst = get_gui()
                            try:
                                stage = _open_group_ui(gui_inst, send_text=True)
                            except Exception:
                                stage = "text_input_missing"
                        if stage in ("submitted", "group_msg_unverified"):
                            v_kind = "addressed_text" if addressed_verify["body"] else "text"
                            v_text = addressed_verify["body"] or text
                            stage = ("sent" if _verify_in_db(v_kind, v_text, timeout_s=5.0)
                                     else "group_msg_unverified")
                        if stage != "sent":
                            print("[group-text]", stage, flush=True)
                            with gui_lock:
                                gui_holder["gui"] = None
                        desktop_status["textInput"] = stage
                        response = {"status": "success" if stage == "sent" else "error", "message": stage}
                elif kind == "video" and command.get("mediaUrl"):
                    media_url = str(command.get("mediaUrl"))
                    media_file = str(command.get("mediaFile") or "video.mp4")
                    local_vid_dm: Path | None = None
                    try:
                        local_vid_dm = download_outbound_video(media_url, media_file, command_id)
                        with gui_lock:
                            gui_inst = get_gui()
                            if gui_inst.open_chat(display_name):
                                response = gui_inst.send_file(str(local_vid_dm), who=None, verify=False)
                            else:
                                response = {"status": "error", "message": "dm_chat_open_failed"}
                        if _is_ok(response) and _verify_in_db("video", "", timeout_s=25.0):
                            response = {"status": "success", "message": "dm_video_verified"}
                        elif _is_ok(response):
                            response = {"status": "error", "message": "dm_video_unverified"}
                    finally:
                        _cleanup_temp_video(local_vid_dm)
                elif kind == "image_batch":
                    try:
                        batch_obj = json.loads(text) if text else {}
                        batch_items = list(batch_obj.get("items") or [])
                    except Exception:
                        batch_items = []
                    local_imgs = download_media_batch(batch_items)
                    if not local_imgs:
                        response = {"status": "error", "message": "empty_image_batch"}
                    else:
                        with gui_lock:
                            gui_inst = get_gui()
                            if gui_inst.open_chat(display_name):
                                response = send_images_batch_to_open_chat(gui_inst, local_imgs)
                            else:
                                response = {"status": "error", "message": "dm_chat_open_failed"}
                        if _is_ok(response) and _verify_in_db(
                            "image",
                            "",
                            timeout_s=max(6.0, min(18.0, 1.2 * len(local_imgs))),
                            expected_count=len(local_imgs),
                        ):
                            response = {"status": "success", "message": "dm_image_batch_verified"}
                        elif _is_ok(response):
                            response = {"status": "error", "message": "dm_image_batch_unverified"}
                elif kind == "file" and command.get("mediaUrl"):
                    media_url = str(command.get("mediaUrl"))
                    media_file = str(command.get("mediaFile") or "attachment.bin")
                    local_file = download_outbound_file(media_url, media_file, command_id)
                    with gui_lock:
                        response = get_gui().send_file(str(local_file), display_name, verify=True)
                    if not _is_ok(response):
                        error_text = (
                            str(response.get("message") or "")
                            if isinstance(response, dict)
                            else ""
                        )
                        if "数据库未确认" in error_text:
                            time.sleep(2.5)
                            recent = db.get_messages(conversation_id, limit=12)
                            confirmed = any(
                                int(row.get("sort_seq") or 0) > before_sort_seq
                                and _is_self_row(row)
                                and str(row.get("type") or "") in ("\u6587\u4ef6/\u94fe\u63a5/\u5361\u7247", "\u6587\u4ef6")
                                for row in recent
                            )
                            if confirmed:
                                response = {"status": "success", "message": "confirmed_after_wait"}
                                print("[outbound:late-confirm]", command_id, flush=True)
                            else:
                                response = {"status": "error", "message": "dm_delivery_unverified"}
                elif kind == "image" and command.get("mediaUrl"):
                    media_url = str(command.get("mediaUrl"))
                    media_file = str(command.get("mediaFile") or "sticker.png")
                    local_img = download_sticker_cached(media_url, media_file)
                    with gui_lock:
                        response = get_gui().send_image(str(local_img), display_name, verify=True)
                    if not _is_ok(response):
                        error_text = (
                            str(response.get("message") or "")
                            if isinstance(response, dict)
                            else ""
                        )
                        if "数据库未确认" in error_text:
                            time.sleep(2)
                            recent = db.get_messages(conversation_id, limit=12)
                            confirmed = any(
                                int(row.get("sort_seq") or 0) > before_sort_seq
                                and _is_self_row(row)
                                and str(row.get("type") or "") == "\u56fe\u7247"
                                for row in recent
                            )
                            if confirmed:
                                response = {"status": "success", "message": "confirmed_after_wait"}
                                print("[outbound:late-confirm]", command_id, flush=True)
                            else:
                                response = {"status": "error", "message": "dm_delivery_unverified"}
                else:
                    with gui_lock:
                        response = submit_direct_text(get_gui(), text, display_name,
                                                      ctypes.windll.user32.IsWindowEnabled)

                    # After a possible submit, verify against new records without clicking again.
                    if not _is_ok(response):
                        error_text = (
                            str(response.get("message") or "")
                            if isinstance(response, dict)
                            else ""
                        )
                        if "数据库未确认" in error_text:
                            time.sleep(2)
                            recent = db.get_messages(conversation_id, limit=12)
                            confirmed = any(
                                int(row.get("sort_seq") or 0) > before_sort_seq
                                and _is_self_row(row)
                                and str(row.get("content") or "") == text
                                for row in recent
                            )
                            if confirmed:
                                response = {"status": "success", "message": "confirmed_after_wait"}
                                print("[outbound:late-confirm]", command_id, flush=True)
                            else:
                                response = {"status": "error", "message": "dm_delivery_unverified"}

                if _is_ok(response):
                    # Persist the receipt before ACK. If the network dies here, a retry of
                    # the same command id will ACK only and will never send WeChat twice.
                    fields = attempt_fields(command, INSTANCE_ID)
                    if forward_server_id:
                        fields["serverMsgId"] = forward_server_id
                    journal.remember(command_id, fields)
                    print("[outbound:sent]", command_id, flush=True)
                    receipt_wake.set()
                else:
                    error = (
                        str(response.get("message") or "send_failed")
                        if isinstance(response, dict)
                        else "send_failed"
                    )
                    print("[outbound:failed]", command_id, error, flush=True)
                    acknowledge_failure(command, error)

            except urllib.error.HTTPError as exc:
                print("[outbound:http]", exc.code, flush=True)
                time.sleep(2)
            except Exception as exc:
                print("[outbound:error]", repr(exc), flush=True)
                time.sleep(2)
            finally:
                photos.release_desktop()

    inbound_thread = threading.Thread(
        target=inbound_worker,
        name="wechat-inbound",
        daemon=True,
    )
    inbound_thread.start()

    if TEST_TARGET:
        mark = int(os.environ.get("WECHAT_TEST_START_SEQ") or 0)
        listener = Listener(db, interval=0.15 if managed else 0.3, watermark={TARGET: mark} if mark else None,
                            watermark_file="")
    else:
        listener = Listener(db, interval=0.3)
    if managed is not None:
        from functools import partial
        for peer, settings in list(managed.items()):
            if peer.endswith("@chatroom"):
                group_names[peer] = settings["name"]
                group_unnamed[peer] = False
                enabled_groups.add(peer)
                attached_groups.add(peer)
                listener.add_listener(peer, make_group_callback(peer))
            else:
                listener.add_listener(peer, partial(on_message, peer=peer))
    elif TEST_TARGET and TARGET.endswith("@chatroom"):
        group_names[TARGET] = os.environ["WECHAT_TEST_GROUP"]
        group_unnamed[TARGET] = False
        enabled_groups.add(TARGET)
        listener.add_listener(TARGET, make_group_callback(TARGET))
    else:
        listener.add_listener(TARGET, on_message)
    if managed is None:
        listener.start()
    print("[listener] active for", TARGET, flush=True)

    def sync_group_listeners(new_enabled: set[str]) -> None:
        with groups_lock:
            to_add = sorted(new_enabled - attached_groups)
            to_remove = sorted(attached_groups - new_enabled)
            enabled_groups.clear()
            enabled_groups.update(new_enabled)
            for room_id in to_add:
                listener.add_listener(room_id, make_group_callback(room_id))
                attached_groups.add(room_id)
                print("[groups] attached", room_id, group_names.get(room_id, ""), flush=True)
            for room_id in to_remove:
                try:
                    listener.remove_listener(room_id)
                except Exception:
                    pass
                attached_groups.discard(room_id)
                print("[groups] detached", room_id, group_names.get(room_id, ""), flush=True)

    def refresh_managed_groups():
        rooms = {cid for cid in list(managed) if cid.endswith("@chatroom")}
        groups, names, members, aliases, unnamed = collect_groups(db, self_username, rooms)
        with groups_lock:
            group_names.update(names)
            group_members.update(members)
            group_member_aliases.update(aliases)
            group_unnamed.update(unnamed)
        if heartbeat:
            heartbeat(startup=False, self_nick=self_nick, groups=groups)
        sync_group_listeners(rooms)

    def run_heartbeat_once(startup: bool) -> None:
        if TEST_TARGET:
            return
        with groups_lock:
            cur_enabled = set(enabled_groups)
        groups_payload, g_names, g_members, g_member_aliases, g_unnamed = collect_groups(
            db, self_username=self_username, enabled_groups=cur_enabled
        )
        with groups_lock:
            group_names.update(g_names)
            group_members.update(g_members)
            group_member_aliases.update(g_member_aliases)
            group_unnamed.update(g_unnamed)
        status = desktop_status.copy()
        if time.monotonic() - status.get("probed", 0) > 30:
            status.clear()
        thread = getattr(listener, "_thread", None)
        payload = {
            "adapterVersion": BUILD_ID,
            "wechatLogin": status.get("login", "unknown"),
            "desktopState": status.get("desktop", "unknown"),
            "wechatWindow": status.get("window", "unknown"),
            "systemFreeMiB": status.get("free"),
            "textInput": status.get("textInput", "unknown"),
            "listenerActive": thread.is_alive() if thread is not None else None,
            "receivingPaused": offline.is_set(),
            "startup": startup,
            "instanceId": INSTANCE_ID,
            "deliveryProtocol": 2,
            "pendingReceipts": len(journal.pending_receipts()),
            "selfNick": self_nick,
            "selfUsername": self_username,
            "groups": groups_payload,
        }
        if handoff:
            payload.update(handoff.fields())
        hb = retry_json("POST", "/wechat/agent/heartbeat", payload, timeout=12, attempts=3 if startup else 2)
        if handoff:
            handoff.apply(hb)
        if startup:
            print(
                "[heartbeat]",
                hb.get("ok"),
                "groups_seen=" + str(len(groups_payload)),
                "enabled=" + str(len(hb.get("enabledGroups") or [])),
                flush=True,
            )
        new_enabled = {
            str(cid)
            for cid in (hb.get("enabledGroups") or [])
            if isinstance(cid, str) and cid.endswith("@chatroom")
        }
        sync_group_listeners(new_enabled)
        if (cache_retention and not startup and not stop.is_set() and hb.get("ok")
                and status.get("login") == "online" and not journal.pending_receipts()):
            try:
                result = cache_retention.step(getattr(db, "account_dir", None))
                if result:
                    print("[cache-retention]", json.dumps(result, sort_keys=True), flush=True)
            except Exception as exc:
                print("[cache-retention:error]", type(exc).__name__, flush=True)

    def heartbeat_loop() -> None:
        while not stop.is_set():
            delay = handoff.wait_time(HEARTBEAT_INTERVAL_SECONDS) if handoff else HEARTBEAT_INTERVAL_SECONDS
            if stop.wait(delay):
                break
            try:
                run_heartbeat_once(startup=False)
            except Exception as exc:
                print("[heartbeat:error]", repr(exc), flush=True)

    # Initial heartbeat BEFORE outbound_loop so enabledGroups whitelist is populated immediately
    try:
        run_heartbeat_once(startup=True)
    except Exception as exc:
        print("[heartbeat:error]", repr(exc), flush=True)

    receipt_worker = threading.Thread(
        target=receipt_loop,
        name="wechat-receipts",
        daemon=True,
    )
    receipt_worker.start()

    worker = threading.Thread(
        target=outbound_loop,
        name="wechat-outbound",
        daemon=True,
    )
    worker.start()
    if managed is not None:
        refresh_managed_groups()
        if not desktop_ready.wait(15) or desktop_failed.is_set():
            stop.set()
            raise TimeoutError("Desktop initialization failed")
        if stop.is_set():
            return
        listener.start()

    hb_worker = threading.Thread(
        target=heartbeat_loop,
        name="wechat-heartbeat",
        daemon=True,
    )
    if not TEST_TARGET:
        hb_worker.start()
    if ready is not None:
        ready()

    stall_since: dict[str, tuple[int, float]] = {}
    last_wd_check = time.time()
    try:
        while not stop.wait(1):
            if managed is not None and attached_groups != {cid for cid in list(managed) if cid.endswith("@chatroom")}:
                refresh_managed_groups()
            now_wd = time.time()
            if (now_wd - last_wd_check) < 15.0:
                continue
            last_wd_check = now_wd
            if not TEST_TARGET and not stop.is_set() and not offline.is_set() and inbound_queue.empty():
                with groups_lock:
                    check = record_check(LOCAL_DIR, enabled_groups, group_names)
                    photo_check = not check and record_check(LOCAL_DIR, enabled_groups, group_names, photo=True)
                if check or photo_check:
                    inbound_queue.put({"_record_check": check or photo_check, "_photo_check": bool(photo_check)})
            # Watchdog 1: listener poll thread died unexpectedly
            l_th = getattr(listener, "_thread", None)
            if l_th is not None and not l_th.is_alive():
                print("[watchdog] listener thread stopped unexpectedly; exiting for restart", flush=True)
                if TEST_TARGET:
                    stop.set()
                    break
                os._exit(2)
            # Watchdog 2: WeChatDB has newer messages than listener watermark for >45s with idle queue
            try:
                wm_map = listener.watermark
                with groups_lock:
                    watch_cids = [*targets, *sorted(attached_groups)]
                for cid in watch_cids:
                    rows = db.get_messages(cid, limit=1)
                    if not rows:
                        continue
                    latest_seq = int(rows[0].get("sort_seq") or 0)
                    cur_wm = int(wm_map.get(cid, 0) or 0)
                    if latest_seq > cur_wm and cur_wm > 0 and inbound_queue.empty():
                        prev = stall_since.get(cid)
                        if prev is None or prev[0] != cur_wm:
                            stall_since[cid] = (cur_wm, now_wd)
                        elif (now_wd - prev[1]) >= 45.0:
                            print(
                                f"[watchdog] listener stalled on {cid}: wm={cur_wm} latest={latest_seq} for {now_wd - prev[1]:.0f}s; exiting for restart",
                                flush=True,
                            )
                            if TEST_TARGET:
                                stop.set()
                                break
                            os._exit(2)
                    else:
                        stall_since.pop(cid, None)
            except Exception:
                pass
    except KeyboardInterrupt:
        stop.set()
    finally:
        listener.stop()
        if handoff and stop.is_set():
            # A listener callback may have been queued while the gateway replied.
            inbound_queue.join()
        if TEST_TARGET:
            worker.join()
            if managed is not None:
                sender.close()
            for cid in journal.pending_receipts():
                if acknowledge_once(cid):
                    journal.mark_acknowledged(cid)
        print("[adapter] stopped", flush=True)


if __name__ == "__main__":
    main()
