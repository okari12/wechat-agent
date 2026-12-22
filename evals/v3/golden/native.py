"""Deterministic function-calling client for harness checks. It sees only what the runtime sent."""

from __future__ import annotations

import json
import re

from wechat_agent.types import LLMResponse, ToolCall


def scripted_exchange(data, messages, tools):
    """Exercise orchestration without a network. This never supplies an independent quality score."""
    offered = {t["function"]["name"] for t in tools}
    observed = [*data.get("previous_observations", ())]
    by_call = {}
    for m in messages:
        for c in m.get("tool_calls", []):
            by_call[c["id"]] = c["function"]["name"]
        if m["role"] == "tool":
            observed.append({"tool": by_call[m["tool_call_id"]], "result": json.loads(m["content"])})
    results = [o["result"] for o in observed]
    question = data["request"]

    def call(name, **arguments):
        return LLMResponse("", (ToolCall(f"call{len(observed) + 1}", name, arguments),), "tool_calls", 10, 5)

    def stop(text):
        return LLMResponse(text, input_tokens=10, output_tokens=6)

    if results and results[-1].get("proposal"):
        return stop("请按核实结果处理。")
    if "create_image" in offered and "梗图" in question and not observed:
        from .sample_canvas import scene

        schema = next(t["function"] for t in tools if t["function"]["name"] == "create_image")
        return call("create_image", **scene(question, schema["parameters"]["properties"]))
    if observed and observed[-1]["tool"] in ("create_image", "sandbox") and results[-1].get("asset_ids"):
        return call("web_fetch", target=results[-1]["asset_ids"][-1])
    if results and results[-1].get("staged"):
        return stop("" if "合并转发" in question or "单独发" in question else "这张给你。")
    if not observed:
        if "schedule" in offered and ("提醒" in question or "定时任务" in question):
            if "月报" in question:
                return call("schedule", op="create", trigger={"kind": "monthly", "day": 4}, text="发月报")
            return call("schedule", op="list")
        if "group_report" in offered and any(w in question for w in ("总结", "日报")):
            return call("group_report", period="today", format="image" if "图" in question else "text")
        if "voice" in offered and "语音" in question:
            return call("voice", text="下午好。")
        if "sticker" in offered and "开心" in question:
            return call("sticker", label="开心")
        if "表情包" in question:
            return stop("没有可用的表情素材。")
        if "sandbox" in offered and "柱状图" in question:
            rows = re.findall(r"([\u3400-\u9fff]+)\s+([0-9]+)\s*件", question)
            return call("sandbox", code=repr([[k, int(v)] for k, v in rows]),
                        outputs={"kind": "bar", "unit": "件", "title": "各组数量"})
        if "web_fetch" in offered and (match := re.search(r"第\s*([0-9]+)\s*张", question)):
            for source in data.get("previous_originals", ()):
                if source["ordinal"] == int(match[1]):
                    return call("web_fetch", target=source["target"])
        if "recall" in offered and "三天" in question:
            return call("recall", collections=["chat"], window={"days": 3}, speaker="我")
        if "recall" in offered and "哪个厅" in question:
            return call("recall", collections=["chat"], query="厅")
        if "web_fetch" in offered and data.get("links"):
            args = {"target": data["links"][0]["ref"]}
            if "图" in question or "视频" in question:
                args["focus"] = "images" if "图" in question else "video"
            return call("web_fetch", **args)
        if data.get("forwarded_material"):
            return stop(
                data["forwarded_material"] + (" 第 1 张图没能读取。" if data["missing_images"] else "")
            )
        if "可以帮忙分析" in question:
            return stop("需要我接着按原文分析吗？")
    if "attach" in offered and not any(o["tool"] == "attach" for o in observed):
        ids = [r["preview"] for r in results if r.get("preview")]
        if not ids:
            ids = [h for r in results for h in r.get("asset_ids", [])]
        if ids:
            return call("attach", asset_ids=ids, layout="bundle" if "合并转发" in question else "auto")
    if results and "web_fetch" in offered and (retry := results[-1].get("same_article")):
        return call("web_fetch", **retry)
    items = [item for row in results for item in row.get("items", ())]
    if results and "三天" in question and observed[-1]["tool"] == "recall":
        if "recall" in offered and results[-1].get("cursor"):
            return call("recall", cursor=results[-1]["cursor"])
        return stop("\n".join(f"{row['at']}  {row['speaker']}\n{row['text']}" for row in items))
    if any(g.get("safe_code") in {"media_too_large", "video_duration"} for r in results for g in r.get("gaps", [])):
        return stop("视频超过了大小或时长限制，没法附上。")
    if items:
        prefix = "正文访问受限，卡片上写着：" if items[0].get("coverage") == "card" else ""
        return stop(prefix + "\n".join(i["text"] for i in items)[:1200])
    searches = sum(o["tool"] == "web_search" for o in observed)
    if "web_search" in offered and "山谷" in question and "查" in question and searches < 2:
        if not searches:
            return call("web_search", query="山谷项目 0491" if "0491" in question else "山谷项目")
        if results[-1]["safe_code"] == "empty_result":
            return call("web_search", query="山谷")
    codes = {r["safe_code"] for r in results}
    if "read_timeout" in codes:
        return stop("这次查资料超时了。")
    if "access_wall" in codes:
        return stop("页面需登录或验证，暂时没找到公开的原文。")
    if results:
        return stop("暂时没有可核实的材料。")
    return stop("目前没有足够的信息。")
