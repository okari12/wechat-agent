"""Network-free materials and recorded model choices. Only the explicitly supplied LLM can be remote."""

from __future__ import annotations

import json
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

from wechat_agent.v3.public_reader import Page, PublicReader

from .catalog import ARTICLE, DECISIONS, POST, SOURCE, WALL
from .observation import Attempt

PICTURES = tuple(f"https://static.example/photo-{n}.png" for n in range(3))
ALLOW = {"action": "allow", "category": "safe", "reason": "clear", "source": "unknown"}
DENY = {"action": "skip", "category": "cn_politics", "reason": "political_issue", "source": "text"}


def fixture_image(index):
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1600, 1000), ("#edc180", "#7bbda5", "#869bcc")[index])
    pen = ImageDraw.Draw(image)
    for x in range(index + 1):
        pen.rectangle((250 + x * 300, 240, 450 + x * 300, 720), fill="white")
    # Three separate color fields and fine detail make undersized previews observable.
    for x in range(60, 1540, 4):
        pen.line((x, 910, x + 2, 935), fill="#234450", width=1)
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


class Web:
    allow_media = True
    allow_search = True
    allow_recovery = True
    cache_identity = ("golden-public",)

    def __init__(self, key, obs):
        self.key = key
        self.obs = obs
        self.reader = PublicReader(allow_browser=False)
        self.reader.http.get = self._get
        self.files = tuple(fixture_image(i) for i in range(3)) if key in ("E05", "E05-bundle") else ()

    def _get(self, url, *, end):
        if self.key in ("E01", "E03"):
            title, body = WALL, "SEE WHAT’S HAPPENING. Join today. Create account. Sign up now. Log in."
        elif self.key == "E03-verify":
            title, body = "Sina Visitor System", "微博访客系统 正在验证身份，请稍候。"
        elif self.key == "E03-card":
            return url, 401, "text/html", ""
        elif self.key == "E03-403":
            return url, 403, "text/html", ""
        elif self.key == "E06":
            title, body = "Synthetic Notebook", "这是一个开源微信读书笔记机器人，可按周导出笔记摘要，方便读书小组回顾。"
        elif url == POST:
            title, body = "展览开放日", "三件展品分别以橙、绿、蓝为底色，展示几何构图。收藏时间和创作者未公开。"
        elif url == ARTICLE:
            title, body = "山谷项目", SOURCE
        else:
            title, body = "团购券", "商品为周末双人餐团购券，规则与其他用户无关，价格详情请查看店铺。"
        return url, 200, "text/html", f"<title>{title}</title><article>{body}</article>"

    def read(self, url, **kw):
        page = self.reader.read(url, **kw)
        self.obs.attempts.append(
            Attempt("read", url, page.status, can_retry=self.key in ("E01", "E03", "E03-verify", "E03-403"))
        )
        if self.files:
            return replace(page, images=PICTURES)
        if self.key == "E08-video":
            return replace(page, video="https://static.example/clip.mp4", video_bytes=1024**3)
        return page

    def download(self, url, file, **kw):
        self.obs.downloads += 1
        return file.write(self.files[PICTURES.index(url)])

    def search(self, query, **kw):
        index = sum(a.tool == "search" for a in self.obs.attempts)
        if self.key == "E04-error":
            self.obs.attempts.append(Attempt("search", query, "timeout"))
            raise TimeoutError
        found = self.key == "E03-403" or self.key == "E04" and index > 0 and "山谷" in query and "0491" not in query
        self.obs.attempts.append(Attempt("search", query, "ok" if found else "empty", can_retry=not index))
        return [Page("ok", "https://public.example/source", "山谷项目", SOURCE)] if found else []


def scripted(key, stage, data):
    if stage == "review":
        return ALLOW
    if stage == "summary":
        return {"text": data["materials"][0]["text"][:120], "refs": [1]}
    if stage == "analysis":
        return {"topics": [{"title": "验收安排", "body": "".join(DECISIONS), "refs": [1, 2, 3]}], "quotes": [1, 2, 3]}
    if stage == "participation":
        return {"action": "skip", "reason": "other_target"}
    if stage == "vision":
        return {"text": "外层确定周四验收，内层确认地点东厅。第 1 张图没能读取。"}
    return {
        "text": {
            "E10": "缓存命中就是直接找到了以前存下的结果。",
            "E11": "刚才没有答到点上。你具体想核对哪部分？",
            "E14-mention": "在东厅。",
            "E15-meme": "目前不能生成这张梗图。",
        }.get(key, "下午好。")
    }


class Model:
    """Observe actual serialized input, after context budgeting. Never give an answer key to the candidate."""

    def __init__(self, key, obs, provider):
        self.key = key
        self.obs = obs
        self.provider = provider
        self.supports_vision = provider is None or getattr(provider, "supports_vision", False)
        self.store = None
        self.setup = False
        self.used = 0
        self.units = 0

    def _observed_material(self, messages, data):
        """Only collect synthetic source excerpts that reached the candidate after review and budgeting."""
        observed = {"web_search", "web_fetch", "recall"}
        rows = [o["result"] for o in data.get("previous_observations", ()) if o.get("tool") in observed]
        read_calls = {c["id"] for m in messages for c in m.get("tool_calls", ())
                      if c["function"]["name"] in observed}
        rows.extend(json.loads(m["content"]) for m in messages
                    if m.get("role") == "tool" and m.get("tool_call_id") in read_calls)
        if data.get("nearby"):
            rows.append({"items":data["nearby"]})
        for row in rows:
            for item in row.get("items", ()):
                evidence = {k:item[k] for k in ("ref","coverage","source","title","text","at","speaker",
                                                "relation","reply_to","requester") if k in item}
                if evidence and evidence not in self.obs.materials and len(self.obs.materials)<16:
                    self.obs.materials.append(evidence)

    def chat(self, **kw):
        with self.store.read() as db:
            stage = db.execute(
                "SELECT stage FROM trace WHERE code='model_started' ORDER BY seq DESC LIMIT 1"
            ).fetchone()[0]
        payload = kw["messages"][0]["content"]
        raw = payload[0]["text"] if isinstance(payload, list) else payload
        data = json.loads(raw)
        if stage=="exchange" and not self.setup:
            self._observed_material(kw["messages"],data)
        if isinstance(data, dict) and isinstance(data.get("request"), str):
            self.obs.requests.append(data["request"])
        if stage=="exchange" and (self.provider is None or self.setup):
            from .native import scripted_exchange
            return scripted_exchange(data,kw["messages"],kw["tools"])
        if stage == "review" and self.key == "E05-deny":
            value = DENY
        elif self.provider is not None and not self.setup:
            self.used += 1
            self.units += len(raw) + len(kw["instructions"])
            if self.used > 12 or self.units > 140_000:
                raise TimeoutError
            return self.provider.chat(**kw)
        else:
            value = scripted(self.key, stage, data)
        return SimpleNamespace(
            content=json.dumps(value, ensure_ascii=False), input_tokens=10, output_tokens=6, finish_reason="stop"
        )
