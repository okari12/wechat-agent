"""Build one submission from verified observations, never from a guessed action plan."""
from dataclasses import dataclass
from functools import partial

from . import conversation, public_reply, reminder_time, reply_claims, speech
from .activity import view
from .contracts import Rejected
from .diagnostic_codes import WHY, code
from .failures import MESSAGES
from .goal_commit import Outcome, record
from .job_tasks import unmet
from .knowledge.purpose import Purpose
from .public_values import unsupported
from .submission import CommitPlan, Partial, Repair, Reply


def outcomes(observed, stop):
    entries = []
    def add(kind, gap=""):
        status = "needs_input" if gap in ("reminder_conditional", "reminder_missing_time", "reminder_missing_text") else "failed"
        entries.append(Outcome(kind, status if gap else "completed", code(gap or "ok")))
    reads = [o["result"] for o in observed if o["tool"] in ("recall", "web_fetch", "web_search") and
           not (o["result"].get("preview") or "data" in o["result"])]
    if reads:
        add("reading", stop["missing"] if any(r.get("items") for r in reads) else reads[-1]["safe_code"])
    if calc := next((o["result"] for o in reversed(observed) if o["tool"] == "sandbox"), None):
        add("computation", "" if "value" in calc else calc["safe_code"])
    if stop["gap"] == "reminder_not_created" or any(
            o["tool"] == "schedule" and (o["result"].get("operation") == "create" or stop["gap"]) for o in observed):
        if not entries and (stop["text"] or stop["missing"]):
            add("answer", stop["missing"])
        add("schedule", stop["gap"])
    if stop["selected"] or stop["transfer_gap"]:
        add("attachment", stop["transfer_gap"])
    return partial(record, tuple(entries)) if len(entries) > 1 else None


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
    caption: object = None

    def resolve(self, task, content, *, can_retry):
        obs, data, space = task.observed, self.context.data, self.basket.workspace
        gap, active = self.batch.error, self.batch.items
        explored = any(o["tool"] in ("web_fetch", "web_search", "sandbox", "recall")
                       and o["result"].get("source") != "memory" for o in obs)
        if not explored and not active and any("requirement" in o["result"] for o in obs):
            return self.stop(task, "")
        if gap and not explored:
            raise Rejected(gap)
        has_tail = len(active) == 1 and active[0]["args"].get("evidence", data["request"]) != data["request"]
        if self.batch.closing or active and not (explored or has_tail or space.chosen):
            conversation.wechat_text(content)
            return self.stop(task, "")
        selected = tuple(space.chosen or ())
        if task.run["job"] and (issue := unmet(task.run, obs, selected)):
            if can_retry:
                return Repair(issue)
            raise Rejected("incomplete_material")
        notice = ""
        for check in (partial(public_reply.assess, self.public, local=bool(data.get("nearby")), draft=content), *self.checks):
            repair, fallback = check(obs)
            if repair and can_retry:
                return Repair(repair)
            if isinstance(fallback, Partial):
                notice = fallback.notice
            elif fallback:
                return self.stop(task, Purpose.of(data["request"]).missing(fallback), missing="incomplete_material")
        if data.get("quote_unavailable") and not obs:
            return self.stop(task, "引用的内容现在无法读取，请把需要处理的材料再发一次。")
        if self.history:
            return self.stop(task, self.history.render(obs))
        if not selected and space.products.latest and can_retry:
            return Repair("尚未选择附件，请用 attach 指明要交付的产物。")
        media = bool(selected and not (notice or gap or active))
        if active and selected and not content.strip():
            content = next((a["summary"] for o in obs for a in o["result"].get("assets", ())
                            if a.get("summary") and a["asset_id"] in selected), "已选附件，未能完成文字说明。")
        text = "" if media and not content.strip() else conversation.wechat_text(content, can_retry=can_retry, limit=1800 if task.state.get("text_only") else 2000)
        text = self.disclose(text, can_retry, obs) if self.disclose and isinstance(text, str) else text
        if isinstance(text, Repair):
            return text
        if selected and self.caption:
            text = self.caption() or text
        elif not selected and space.products.latest:
            text = reply_claims.analysis(text, data["request"])
        public_reply.check_reply(self.public, obs, text)
        if unsupported(self.public, obs, text):
            return (Repair("请核对报价和币种，只用相应来源的数据。") if can_retry else
                    self.stop(task, WHY["price_unverified"] + "。", missing="price_unverified"))
        checked = reply_claims.honest(text, data["request"], has_attachments=bool(selected))
        if checked != text:
            if not obs and data.get("last_activity"):
                checked = view.verified_previous(self.context) or checked
            elif not selected and "coverage" in (first := next((i for o in obs for i in o["result"].get("items", ())), {})):
                checked = "资料摘录「" + first["text"][:160] + "」"
                if not (gap or active) and reminder_time._intervals(data["request"]):
                    return self.stop(task, public_reply.compose(self.public, obs, checked), gap="reminder_not_created")
            elif active and not selected:
                return self.stop(task, "", missing="incomplete_material")
            elif not obs and can_retry:
                return Repair("还没有可核实的操作回执。核对工具和授权，不能口头代替执行。")
            elif not obs:
                reply_claims.require_receipt(task, data["request"], content)
        text = public_reply.compose(self.public, obs, checked, missing=notice, media=media)
        only = media and (space.access.audience.only or not text or space.access.clip and self.basket.route.layout != "bundle")
        return self.stop(task, "" if only else text, selected, only=only, missing="incomplete_material" if notice else "")

    def stop(self, task, text, selected=(), *, gap="", missing="", only=False):
        gap = gap or self.batch.error
        failures = {o["result"]["requirement"]: o["result"] for o in task.observed if "requirement" in o["result"]}
        if "schedules" in failures:
            gap = failures["schedules"]["safe_code"]
        elif gap:
            text += "\n" + ("这次没有新建提醒。" if gap == "reminder_not_created" else MESSAGES.get(gap, "本批更改未执行。"))
        if failures.keys() & {"schedules", "grounded_memory"} and not self.batch.items:
            text += "\n本批更改均未执行。"
        text += "".join("\n" + err["hint"] for err in failures.values())
        transfer = "attachment_unselected" if not selected and self.basket.workspace.products.latest else ""
        if transfer and not missing:
            text += "\n图片尚未选中，这次没有发送。"
        task.state["stopped"] = {"text": text, "selected": selected, "change": bool(self.batch.items), "gap": gap,
                   "missing": missing, "transfer_gap": transfer, "only": only}
        task.save()
        return self.prepare(task)

    def prepare(self, task):
        stop = task.state["stopped"]
        if stop["change"] != bool(self.batch.items):
            raise Rejected("invalid_output")
        selection = self.basket.prepare(tuple(stop["selected"]), only=stop["only"])
        record_results = outcomes(task.observed, stop)
        if self.batch.items:
            return CommitPlan(task.deadline, self.batch.prepare(), self.batch.checked, selection, stop["text"], record_results)
        text, asset = stop["text"], ""
        if not (selection or self.history or self.public.must_fetch or task.observed or task.run["job"]):
            text, asset = speech.prepare_direct(task.turn, task.run, text)
        reply = Reply(text, asset=asset, derived=True, kind="voice" if asset else None, on_commit=getattr(self.history, "on_commit", None))
        return CommitPlan(task.deadline, reply, selection=selection, record_results=record_results)
