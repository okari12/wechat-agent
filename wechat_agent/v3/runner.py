"""Execute a checked decision. Preparation may block, the commit never calls external services."""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Callable

from . import interrupts, participation, planning, proactive
from .actions import Registry
from .agent import Kernel
from .contracts import Rejected
from .delivery import enqueue
from .hooks import ContextHooks
from .runtime import Deferred, PUBLIC_ACTIONS, RUN_LIMIT, check_lease, claim_run, finish_run
from .turn import Turn

MESSAGES = {
    "chart_data": "没能核对这些数据。请按名称和数值成对列出，像“周一 8，周二 3”。",
    "voice_unavailable": "暂时没能读到这条语音，请重发或改用文字。",
    "voice_reference": "请引用你有权转写的一条原始语音。",
    "speech_limit": "本会话今天的语音额度已用完。",
    "speech_uncertain": "上次处理的语音结果尚不明确，请重新发送。",
    "share_ambiguous": "请直接发链接或引用想让我读的那条分享。",
    "invalid_query": "请写出要公开搜索的关键词，不要包含私人信息。",
    "sticker_unavailable": "没有对应的表情，可以先问我有哪些表情。",
    "image_not_found": "没有找到能确定的图片，请引用原图或转发记录再问。",
    "media_unavailable": "没能读到对应的原图，请稍后引用再问，或重新发图。",
    "media_limit": "这一组图片太多或太大，请分开问，每次最多 9 张、合计 24 MiB。",
    "vision_unavailable": "当前模型没有启用看图，暂时读不了图片。",
    "cost_limit": "今日剩余的模型费用额度不足，这次没有发起模型请求。",
    "unpriced_model": "当前模型与配置的单价不匹配，请联系管理员。",
    "daily_limit": "今天的模型调用额度已用完。",
    "model_limit": "这次请求已到模型调用次数上限，请把任务拆小一点。",
    "turn_budget": "这次请求已到用量预算，请把任务拆小一点。",
    "skill_disabled": "这项能力在这里已关闭。",
    "input_budget": "这条消息过长，请单独说一下需要我做的事。",
    "stale_fact": "请先确认要修改的记录编号，我没有改动。",
    "unknown_member": "没有找到唯一对应的群成员，可能有同名用户，请先确认身份。",
    "missing_quote": "没有找到对应的金句或原话，请确认编号或引用。",
    "invalid_quote": "请引用一句不含联系方式的短消息，或提供要收藏的文案。",
    "invalid_keyword": "请给一个要查的关键词或明确的发言人。",
    "invalid_fact": "请直接告诉我要长期记住的偏好，最多 120 字。",
    "memory_full": "这里的记录已满，请先整理已有记录。",
    "invalid_reminder": "请直接写出要提醒的原话，最多 200 字。",
    "model_unavailable": "模型暂时不可用，这次没有完成操作。",
    "invalid_schedule": "请告诉我具体的日期、北京时间或固定间隔。",
    "time_passed": "提醒时间已过，请换一个未来的时间。",
    "interval_too_short": "提醒间隔低于本会话下限，请增加间隔。",
    "repeat_forbidden": "你还没有在这里创建循环提醒的权限。",
    "invalid_topic": "请写出想持续关注的具体主题，最多 40 字。",
    "watch_forbidden": "根据群消息持续触发需要本群的监听和记录读取权限。",
    "agent_forbidden": "在本群持续跟进问题需要读取记录和委托任务权限。",
    "report_forbidden": "你还没有使用这项群报功能的权限。",
    "schedule_limit": "当前日程数量已达上限。",
    "stale_job": "这条日程已经变更或找不到了，请重新查看日程。",
    "duplicate_job": "已有相同日程，没有重复创建。",
    "ambiguous_job": "需要先确定你要修改哪条日程。",
    "no_report": "没有找到可以复用的群报，请先指定要总结的时间范围。",
    "clarify": "你想让我具体处理哪件事？如果要修改已有记录，也可以告诉我编号。",
}


@dataclass(frozen=True)
class Runner:
    actions: Registry
    kernel: Kernel
    hooks: ContextHooks
    delegates: dict[str, Callable]
    sources: dict[str, Callable]

    def _execute(self, turn, run, lane):
        s, rid = run["s"], run["id"]
        source = self.sources.get(run["request_key"].partition(":")[0])
        if source and source(turn, run):
            return
        candidate = participation.candidate(run)
        if candidate:
            action = "interject"
            prepared = proactive.prepare(turn, run)
        else:
            args = planning.decide(turn, run, self.actions, self.kernel, self.hooks)
            action = args["action"]
            if lane == "chat" and action in PUBLIC_ACTIONS:
                with turn.store.write() as db:
                    now = turn.clock()
                    check_lease(db, run, now)
                    finish_run(db, run, "queued", "waiting_share", now)
                return
            if run["request_key"].startswith("event:"):
                interrupts.check(turn, run)
            if run["job"] and action in self.delegates:
                return self.delegates[action](turn, run, args)
            with turn.store.read() as db:
                check_lease(db, run, turn.clock())
                self.actions.require(db, run, action)
            prepared = self.actions.prepare(turn, run, args)
        try:
            with interrupts.submission(turn, run) as (db, now):
                if candidate:
                    if not prepared:
                        finish_run(db, run, "silent", "skipped", now)
                        return
                    db.execute("INSERT INTO derived_outputs VALUES(?,?,?)", (s, rid, action))
                    reply = prepared
                else:
                    reply = self.actions.apply(db, run, args, now, prepared)
                enqueue(db, s, rid, now, reply.text, reply.asset,
                        deadline=run["deadline"] if run["job"] else None, kind=reply.kind)
                for position, part in enumerate(reply.attachments, 1):
                    enqueue(db, s, rid, now, part.text, part.asset, part=position, kind=part.kind)
                finish_run(db, run, "committed", action, now)
        except BaseException:
            if prepared and prepared.asset:
                (turn.store.root / prepared.asset).unlink(missing_ok=True)
            raise

    def _error(self, turn, run, code, retry=False):
        with turn.store.write() as db:
            now = turn.clock()
            try:
                check_lease(db, run, now)
            except Rejected as exc:
                if str(exc) == "access_changed":
                    finish_run(db, run, "cancelled", "access_changed", now)
                return
            if retry and run["attempts"] < RUN_LIMIT:
                finish_run(db, run, "queued", code, now)
                db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?",
                           (now + 1000 * run["attempts"], run["s"], run["id"]))
            elif run["job"] or participation.candidate(run) or run["request_key"].startswith("ambient:"):
                finish_run(db, run, "failed", code, now)
            else:
                message = MESSAGES.get(code, "这次没有完成，请确认需求后再试。")
                enqueue(db, run["s"], run["id"], now, message)
                finish_run(db, run, "committed", code, now)

    def step(self, turn: Turn, *, lane=None):
        with turn.store.write() as db:
            run = claim_run(db, turn.clock(), lane=lane)
        if not run:
            return None
        try:
            self._execute(turn, run, lane)
        except Deferred:
            pass
        except Rejected as exc:
            self._error(turn, run, str(exc))
        except ValueError:
            self._error(turn, run, "invalid_arguments")
        except sqlite3.Error:
            self._error(turn, run, "storage_error", retry=True)
        except Exception:
            self._error(turn, run, "execution_error")
        return run["id"]
