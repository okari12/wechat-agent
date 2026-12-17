"""Explicit online operations. No local worker, credentials or process controls."""
from wechat_agent.core.video_limits import video_settings
from wechat_agent.observability.reader import TraceReader

from . import voices
from .budgets import budget, report, restore
from .diagnostics import inspect, summary
from .policies import check_version, permissions, room, version
from .server import PublicError
from .roles import people, persona, sample


class OnlinePanel:
    def __init__(self, runtime):
        self.rt = runtime
        restore(runtime)
        voices.restore(runtime)
        self.reader = TraceReader(runtime.config, runtime.db)

    def dispatch(self, action, args):
        rt = self.rt
        if action == "load":
            view = summary(rt)
            return dict(online=True, summary=view, settings=dict(peers=view["peers"]),
                        people=people(rt.config), defaultPersona=rt.config.default_persona)
        if action == "system":
            cfg = rt.config
            return dict(settings=cfg.public_settings(), voice=bool(cfg.dashscope_api_key),
                        search=bool(cfg.tavily_api_key), sandbox=bool(cfg.sandbox_bay_url),
                        planner=bool(cfg.planner_model), admin=bool(cfg.admin_user_id))
        if action == "usage":
            from wechat_agent.observability.feature_usage import report as feature_usage
            return feature_usage(rt.config, days=args.get("days", 7))
        if action == "state":
            return summary(rt)
        if action in ("traces", "compare", "detail", "deliveries", "messages"):
            return inspect(self.reader, action, args)
        if action in ("voice", "register", "enroll"):
            return voices.dispatch(rt, action, args)
        if action == "persona":
            return persona(rt, args)
        if action in ("preview", "simulate"):
            return sample(rt, action, args)
        if action == "budget":
            return budget(rt, args)
        if action == "report":
            return report(rt, args)
        if action == "room":
            return room(rt, args)
        if action in ("permissions", "grant"):
            return permissions(rt, action, args)
        if action == "video":
            read = {"with_read": args.get("with_read", False)}
            write = bool(args.keys() - read.keys())
            with (rt.db.transaction() if write else rt.db.read()) as c:
                current = version(video_settings(c, rt.config, read))
                if not write:
                    return current
                check_version(current, args)
                updates = {k:v for k, v in args.items() if k != "revision"}
                return version(video_settings(c, rt.config, updates))
        raise PublicError("线上控制台不支持此操作")
