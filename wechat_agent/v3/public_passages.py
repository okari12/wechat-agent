"""Bound a page before review. A passage is a revision-local read, never a new network target."""

from __future__ import annotations

from functools import partial

from . import public_browser, share_review
from .contracts import Rejected, digest, encode
from .excerpts import focused
from .execution.tools import READ, REMOTE_READ, Policy, Tool, schema

# A single public reader can return ten long texts. Allow for the
# title, protocols, citations and the reviewer's instructions even on a full page.
PAGE_CHARS = 8_000
PASSAGE_BYTES = 192 * 1024


def project(public, items, *, search):
    """Apportion spare space from short posts to longer ones. Preserve the source order."""
    available = PAGE_CHARS
    byte_limit = PASSAGE_BYTES - len(encode(public.passages).encode())
    pending = {}
    for remaining, item in zip(range(len(items), 0, -1), sorted(items, key=lambda i: len(i["text"]))):
        size = min(len(item["text"]), available // remaining)
        available -= size
        if len(item["text"]) <= size:
            continue
        entry = {"search": search, "item": dict(item)}
        item.update(text=focused(item["text"], size, public.routes.request), coverage="excerpt")
        cost = len(encode(entry).encode()) + 32
        if cost > byte_limit:
            continue
        byte_limit -= cost
        public.passage_seq += 1
        handle = f"body{public.passage_seq}"
        pending[handle] = entry
        item["expand_ref"] = handle
    return pending


def expand(public, actions, revisits, args, _timeout):
    handle = args.get("ref")
    if set(args) != {"ref"} or not isinstance(handle, str):
        return {"safe_code": "invalid_arguments"}
    entry = public.passages.get(handle) or revisits.get(handle)
    if not entry:
        return {"safe_code": "invalid_arguments"}
    review = handle in public.passages and public.review_text
    if public._check(actions, entry["search"], review=review) is None:
        return {"safe_code": "budget_exhausted"}
    material = [entry["item"]]
    if review and share_review.review(public.turn, public.run, material):
        return public.deny()
    public.passages.pop(handle, None)
    return {"safe_code": "ok", "expanded_from": handle, "items": material}


MIN_REOPEN = 720


def reference(item):
    """Identify the observed text, not the current location behind its URL."""
    return "part" + digest(item)[:12]


def revisits(observations):
    """Open an already reviewed article from the original observation, without another copy on disk."""
    used = {o["result"].get("expanded_from") for o in observations}
    refs = {}
    for op in observations:
        if op["tool"] not in ("web_search", "web_fetch") or op["result"].get("expanded_from"):
            continue
        for item in op["result"].get("items", ()):
            if "expand_ref" in item or item["coverage"] != "article" or len(item["text"]) <= MIN_REOPEN:
                continue
            key = reference(item)
            if key not in used:
                refs[key] = {"search": op["tool"] == "web_search", "item": item}
    return refs


def bounds(value, *, maximum=12000):
    if value is None:
        return None
    if not (isinstance(value, list) and len(value) == 2 and all(type(n) is int for n in value)
            and 0 <= value[0] < value[1] <= maximum):
        raise Rejected("invalid_arguments", field="range")
    return slice(*value)


def slice_reply(reply, limits, focus):
    items = reply.get("items", ())
    if not items or not limits and focus in ("", "images", "video", "text", "public_permalink", "public_index"):
        return reply
    def section(item):
        text = item["text"]
        part = text[limits] if limits else focused(text, 2000, focus)
        return item if text == part else dict(item, text=part, coverage="excerpt")
    return dict(reply, items=list(map(section, items)))


def local(public, actions, spec, revisits, handles, args):
    handle, workspace = args.get("target"), public.workspace
    if public.profile and handle == "link1" and not args.get("cursor"):
        hint = "首次须独立读图，target 填图中唯一公开账号名或主页 URL。看不清请澄清，引用代号仅用于续页。"
        return Tool(spec, lambda *_: {"safe_code": "invalid_arguments", "hint": hint}, canonical=lambda _: "unverified_ref")
    if not isinstance(handle, str):
        return None
    opaque = len(handle) == 32 and set(handle) <= set("0123456789abcdef")
    if not opaque and handle not in public.passages and handle not in revisits:
        return None

    def read(a, timeout):
        if bad := next((k for k in ("cursor", "render", "screenshot", "scroll") if a.get(k)), ""):
            raise Rejected("invalid_arguments", field=bad)
        document = workspace.files and workspace.files.is_document(handle)
        limits = bounds(a.get("range"), maximum=768 << 10 if document else 12000)
        if not opaque:
            reply = expand(public, actions, revisits, {"ref": handle}, timeout)
            return slice_reply(reply, limits, a.get("focus", ""))
        if handle not in handles and handle not in workspace.data_ids():
            return {"safe_code": "invalid_asset", "local": True}
        if document:
            return workspace.files.view(handle, limits, a.get("focus", ""))
        kind, value = ("preview", handle) if handle in handles else workspace.read(handle)
        if limits and kind not in ("preview", "original") and not isinstance(value, (list, str)):
            raise Rejected("invalid_arguments", field="range")
        if kind == "preview":
            return {"safe_code": "ok", "preview": handle}
        if kind == "original":
            with workspace.turn.store.write() as db:
                issued = workspace.reissue(db, workspace.turn.clock(), value)
            return {"safe_code": "ok", "asset_ids": [issued], "preview": issued, "verified_original": True}
        return {"safe_code": "ok", "kind": kind, "data": value[limits] if limits else value, "asset_id": handle}

    policy = Policy(external=True) if handle in public.passages and public.review_text else READ
    return Tool(spec, read, policy, bind_choices=True, version=2, progress=lambda r: (r["data"],) if "data" in r else ())


def offer(public, actions, observations):
    reviewed, handles = revisits(observations), public.workspace.handles()
    remote = public.can_fetch and (not public.hosted or not observations or public.sources)
    if not (remote or handles or public.workspace.data_ids() or reviewed):
        return
    fields = {"target": {"type": "string", "minLength": 1, "maxLength": 2048, "description": "本轮 URL、ref、expand_ref 或 asset_id。"},
              "cursor": {"type": "string", "maxLength": 32, "description": "仅续页用上次游标，保持原读取方式，首次省略。"},
              "range": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 2, "maxItems": 2, "description": "从零起，左闭右开。文件按字符、数据行或页，图片省略。"},
              "focus": {"type": "string", "maxLength": 120, "description": "阅读重点，metadata 查元信息，sheet:2 选第 2 张表，images 取图，video 取视频。"},
              "include_media": {"type": "boolean", "description": "同时提取图片或视频。"}}
    if remote and not public.profile and public.access.may_read:
        fields["purpose"] = {"type": "string", "enum": ["inspect", "deliver"], "description": "默认 inspect，仅查看。用户明确要求发原图才填 deliver，不授予发送权限。"}
    if public.can_render:
        fields["render"] = {"type": "boolean", "description": "按需渲染公开动态网页，静态页面省略。"}
        fields["scroll"] = {"type": "integer", "enum": list(range(public_browser.MAX_SCROLL + 1)), "description": "渲染后从页首向下滚动的屏数，最多 3 屏。"}
        if public.access.may_read and not public.access.denial and not public.access.clip:
            fields["screenshot"] = {"type": "boolean", "description": "渲染并截取当前一屏，返回 PNG 图片句柄。"}
    spec = schema("web_fetch", "读公开来源或本轮产物，返回正文、媒体句柄或预览。", fields, optional=fields.keys() - {"target"})
    yield Tool(spec, partial(public.run_one, actions, "web_fetch"), REMOTE_READ, bind_choices=True,
               specialize=partial(local, public, actions, spec, reviewed, handles), canonical=public.identify,
               progress=lambda r: ("access_wall",) if r["safe_code"] == "access_wall" else (),
               read_group=partial(_read_group, public))


def _read_group(public, args):
    ref = args.get("target")
    if (public.profile or public.review_text or public.permalinks or public.blocked or public.access.clip
            or set(args) != {"target"} or ref not in ("link1", "link2") or ref not in public.sources):
        return ""
    return public.routes.parallel_key(public.sources[ref]["url"])
