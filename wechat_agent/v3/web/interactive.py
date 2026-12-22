"""One read-only page per task. Keep bounded public replay instructions, never a live browser profile."""

from __future__ import annotations

import time
from functools import partial

from ..activity import diagnostics
from ..context.excerpts import clean
from ..contracts import Rejected, digest
from ..execution.tools import Policy, Tool, schema
from ..policy.egress import redact
from . import evidence, external, navigation, screening, sources
from .browser import MAX_SCROLL, Rendered
from .http import Unsafe
from .reader import Page

_OPERATIONS = ("open", "navigate", "snapshot", "click", "scroll")

_FIELDS = {
    "target": {"type": "string", "maxLength": 2048, "description": "打开时填公开 URL 或来源 ref，默认当前页。"},
    "ref": {"type": "string", "maxLength": 10, "description": "点选时填最近一次快照的 @e 编号。"},
    "scroll": {"type": "integer", "enum": list(range(-MAX_SCROLL, MAX_SCROLL+1)), "description": "滚动屏数，向上为负。"},
    "cursor": {"type": "string", "maxLength": 32, "description": "仅翻页时传上次游标和原 target。"},
}


def offer(public, actions):
    available = list(_OPERATIONS)
    if public.access.may_read and not public.access.denial:
        available.append("screenshot")
    action = {"type": "string", "enum": available, "description": "打开/导航、快照、点选、滚动或截屏。"}
    fields = {"action": action, **_FIELDS}
    if public.access.may_read and not public.access.clip_denial:
        fields["include_media"] = {"type": "boolean", "description": "同时提取页面视频，返回可预览的资产。"}
    spec = schema("browser", "浏览公开动态页面，返回可读结构、控件编号及视频线索。仅限只读操作。", fields,
                  optional=fields.keys() - {"action"})
    yield Tool(spec, partial(invoke, public, actions), Policy(external=True, timeout_s=20, max_chars=4096),
               bind_choices=True, serial=True, canonical=lambda a: (public.viewport.get("revision"), a),
               progress=lambda r: tuple((n["role"], n["name"]) for n in r.get("snapshot", ())))


def _plan(public, args):
    state, op = public.viewport, args["action"]
    target, click = args.get("target"), args.get("ref")
    scroll = args.get("scroll", 1 if op == "scroll" else 0)
    if ((op == "click") != bool(click) or op == "click" and (target or scroll)
            or op in ("open", "navigate") and not target or args.get("cursor") and not target):
        raise Rejected("invalid_arguments")
    steps = []
    if click:
        selected = state.get("refs", {}).get(click)
        if not selected:
            raise Rejected("stale_ref")
        if "target" in selected:
            target = selected["target"]
        else:
            steps.append(selected)
    if target:
        ref = navigation.resolve_target(public, target)
        row = public.sources[ref]
        url = public.egress.open(row["url"], route=sources.shared_request(public.turn.web, public.run, row))
        if "event" in row:
            url = public.turn.web.redact(url)
    elif state.get("url"):
        ref, url = state["ref"], state["url"]
        steps = state["steps"] + steps
    else:
        raise Rejected("invalid_arguments", field="target")
    if scroll < 0:
        steps.extend([{"scroll": -1}] * -scroll)
    if len(steps) + max(scroll, 0) > 6:
        raise Rejected("invalid_arguments", field="scroll")
    return ref, url, steps, max(scroll, 0)


def _snapshot(public, state, view, reply):
    tree, refs = [], {}
    sequence = public.viewport.get("sequence", 0)
    for index, node in enumerate(view.nodes):
        name = clean(redact(node["name"]), 90)
        if not name or screening.denies(name):
            continue
        row = {"role": node["role"], "name": name}
        if node["role"] == "heading":
            row["level"] = node["level"]
        else:
            if node["role"] == "link":
                address = navigation.link_target(public, node["href"])
                if not address:
                    continue
                control = {"target": navigation.register(public, address, name)}
                row["target"] = control["target"]
            elif name == node["name"] and node["role"] in ("button", "tab") and public.egress.search:
                control = {"index": index, "node": node}
            else:
                continue
            sequence += 1
            row["ref"] = f"@e{sequence}"
            refs[row["ref"]] = control
        tree.append(row)
    state.update(sequence=sequence, refs=refs, revision=public.viewport.get("revision", 0)+1)
    public.viewport = state
    reply["snapshot"] = tree


def invoke(public, actions, args, timeout):
    end = time.monotonic() + timeout
    if not public._check(actions, False):
        raise Rejected("permission_denied")
    try:
        ref, url, steps, scroll = _plan(public, args)
        key = digest(ref, url)
        number, token, _ = external.resolve(public.turn, public.run, Rendered, key, args.get("cursor"))
        url = public.egress.open(token or url)
        if screening.screen(public.turn, public.run, url=url):
            return public.deny()
        shot = args["action"] == "screenshot"
        public.access.clip = False
        if shot:
            ordinal = public.offsets.get(ref, 0) + 1
            jobs = public.media.reserve_screen(ref, ordinal, url, digest(scroll, steps))
        guard = partial(sources.require_render, public.turn, public.run)
        view = public.turn.web.browse(url, screenshot=shot, scroll=scroll, steps=steps, timeout_s=timeout,
                                      guard=guard, continuation=bool(token))
    except Unsafe:
        return {"safe_code": "egress_denied"}
    except Rejected as exc:
        if str(exc) in ("already_tried", "media_count_limit", "media_bytes_limit"):
            return {"safe_code": str(exc)}
        if str(exc) != "stale_ref":
            raise
        return {"safe_code": "stale_ref", "hint": "请用当前快照中存在的编号。"}
    if view.status != "ok":
        code = "access_wall" if view.status in ("login_required", "blocked") else view.status
        result = {"safe_code": code, "status": view.status, "ref": ref, "attempts": [diagnostics.attempt("browser", code)]}
        if view.detail:
            result["detail"] = view.detail
        return result
    page = Page("ok", view.url, view.title, view.text, "browser")
    public.include_media = public.fetch_media = public.auto_clip = public.album = False
    guard()
    public.timeout = max(0, end - time.monotonic())
    reply = evidence.collect(public, [(ref, page)], [], search=False, visual=True)
    if reply["safe_code"] != "ok":
        return reply
    reply["ref"] = ref
    state = {"ref": ref, "url": view.url, "steps": steps + [{"scroll": 1}]*scroll}
    _snapshot(public, state, view, reply)
    if view.next_url and public.egress.search and (cursor := external.issue(
            public.turn, public.run, Rendered, key, number, external.Result("ok", cursor=view.next_url))):
        reply["cursor"] = cursor
    if shot:
        public.offsets[ref] = ordinal
        public.media.capture(jobs, view.png, reply)
    if view.videos and public.access.may_read:
        page = public.turn.web.with_videos(page, view.videos)
        if page.video:
            reply["videos"] = [{"url": evidence._citation(u)} for u in page.video_candidates]
            if args.get("include_media"):
                public.media.gather_clip(ref, page, reply, max(0, end - time.monotonic()))
    return reply
