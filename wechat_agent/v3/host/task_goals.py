"""Build one submission from verified observations, never from a guessed action plan."""
from dataclasses import dataclass
from functools import partial

from ..activity.diagnostic_codes import WHY
from ..activity.goal_commit import Outcome, record
from ..context import conversation, scene
from ..contracts import Rejected
from ..execution.submission import CommitPlan, Repair, Reply
from ..media import speech
from ..scheduling.job_tasks import photo_shortfall, unmet
from ..web import reply as public_reply


def outcomes(observed, stop):
    gaps = {}
    reads = [o["result"] for o in observed if o["tool"] in ("recall", "web_fetch", "web_search", "browser") and
           not (o["result"].get("preview") or "data" in o["result"])]
    if reads:
        gaps["reading"] = stop["missing"] if any(r.get("items") or r.get("assets") for r in reads) else reads[-1]["safe_code"]
    if calc := next((o["result"] for o in reversed(observed) if o["tool"] == "sandbox"), None):
        gaps["computation"] = "" if "value" in calc else calc["safe_code"]
    if stop["gap"] == "reminder_not_created" or any(
            o["tool"] == "schedule" and (o["result"].get("operation") == "create" or stop["gap"]) for o in observed):
        if not gaps and (stop["text"] or stop["missing"]):
            gaps["answer"] = stop["missing"]
        gaps["schedule"] = stop["gap"]
    if stop["selected"] or stop["transfer_gap"]:
        gaps["attachment"] = stop["transfer_gap"]
    return partial(record, tuple(Outcome.from_result(k, v) for k, v in gaps.items())) if len(gaps) > 1 else None


@dataclass(frozen=True)
class Session:
    context: object
    tools: object
    batch: object
    basket: object
    public: object
    checks: tuple
    history: object
    disclose: object
    complex: bool
    initial: tuple = ()

    def direct(self, task):
        if (res := public_reply.direct_share(self.public, task.observed)) is None:
            return None
        text, selected = res
        return self.stop(task, text, selected, only=not text) if text or selected else CommitPlan(task.deadline, prepared=None)

    def resolve(self, task, content, *, can_retry):
        obs, data, space = task.observed, self.context.data, self.basket.workspace
        gap, active = self.batch.error, self.batch.items
        explored = any(o["tool"] in ("web_fetch", "web_search", "browser", "sandbox", "recall")
                       and o["result"].get("source") != "memory" for o in obs)
        has_tail = len(active) == 1 and active[0]["args"].get("evidence", data["request"]) != data["request"]
        if self.batch.closing or active and not (explored or has_tail or space.chosen):
            conversation.wechat_text(content)
            return self.stop(task, "")
        selected = tuple(space.chosen or ())
        if task.run["job"]:
            with task.turn.store.read() as db:
                issue = unmet(task.run, obs, space.selection(db, task.turn.clock()))
            if issue and can_retry:
                return Repair(issue)
            if issue:
                raise Rejected("incomplete_material")
        notice = ""
        for check in (partial(public_reply.assess, self.public), *self.checks):
            repair, issue = check(obs)
            if repair and can_retry:
                return Repair(repair)
            notice = notice or issue
        if self.history:
            return self.stop(task, self.history.render(obs))
        if not selected and space.products.latest and can_retry:
            return Repair("尚未选择附件，请用 attach 指明要交付的产物。")
        if not selected and "asset://" in content and space.handles() and can_retry:
            return Repair("微信纯文本不能显示 asset:// 链接，请用 attach 选中要发的 asset_id，并删掉正文里的 asset:// 链接。")
        media = bool(selected and not (notice or gap or active))
        if active and selected and not content.strip():
            content = next((a["summary"] for o in obs for a in o["result"].get("assets", ())
                            if a.get("summary") and a["asset_id"] in selected), "")
            if content:
                content += "\n[参考来源]"
        if scene.candidate(task.run) and content.strip() in ("", "[静默]"):
            return CommitPlan(task.deadline, prepared=None)
        text = "" if media and not content.strip() else conversation.wechat_text(content, can_retry=can_retry, limit=1800 if task.state.get("text_only") else 2000)
        text = self.disclose(text, can_retry, obs) if self.disclose and isinstance(text, str) else text
        if isinstance(text, Repair):
            return text
        price = public_reply.price_issue(obs, text)
        if price == "conflict":
            return (Repair("请核对报价和币种，只用相应来源的数据。") if can_retry else
                    self.stop(task, WHY["price_unverified"] + "。", missing="price_unverified"))
        text = "" if media and text == "[参考来源]" else public_reply.compose(self.public, obs, text)
        only = media and (space.access.audience.only or not text)
        return self.stop(task, "" if only else text, selected, only=only, missing="price_unverified" if price else "incomplete_material" if notice else "")

    def stop(self, task, text, selected=(), *, gap="", missing="", only=False):
        gap = gap or self.batch.error
        if not self.batch.items:
            gap = gap or next((o["result"]["safe_code"] for o in task.observed if o["result"].get("requirement")), "")
        transfer = "attachment_unselected" if not selected and self.basket.workspace.products.latest else ""
        if receipt := photo_shortfall(task.run, selected):
            transfer, only = "media_partial", False
            text = (text[:1999 - len(receipt)] + "\n" + receipt).strip()
        task.state["stopped"] = {"text": text, "selected": selected, "change": bool(self.batch.items), "gap": gap,
                   "missing": missing, "transfer_gap": transfer, "only": only}
        task.save()
        return self.prepare(task)

    def prepare(self, task):
        stop = task.state["stopped"]
        task.run["_summary"] = self.public.auto and any(o["result"].get("items") or o["result"].get("assets") for o in task.observed)
        if stop["change"] != bool(self.batch.items):
            raise Rejected("invalid_output")
        selection = self.basket.prepare(tuple(stop["selected"]), only=stop["only"])
        record_results = outcomes(task.observed, stop)
        if self.batch.items:
            return CommitPlan(task.deadline, self.batch.prepare(), self.batch.checked, selection, stop["text"], record_results)
        text, asset = stop["text"], ""
        if not (selection or self.history or self.public.must_fetch or task.observed or task.run["job"] or scene.candidate(task.run)):
            text, asset = speech.prepare_direct(task.turn, task.run, text)
        reply = Reply(text, asset=asset, derived=True, kind="voice" if asset else None, on_commit=getattr(self.history, "on_commit", None))
        return CommitPlan(task.deadline, reply, selection=selection, record_results=record_results,
                          failure=stop["gap"] if not selection else "")
