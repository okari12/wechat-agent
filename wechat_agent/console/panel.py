"""Explicit online operations. No local worker, credentials or process controls."""
from wechat_agent.core.video_limits import video_settings
from wechat_agent.observability.reader import TraceReader

from .diagnostics import inspect, summary
from .server import PublicError


class OnlinePanel:
    def __init__(self, runtime):
        self.rt = runtime
        self.reader = TraceReader(runtime.config, runtime.db)

    def dispatch(self, action, args):
        rt = self.rt
        if action == "load":
            view = summary(rt)
            return dict(online=True, summary=view, settings=dict(peers=view["peers"]))
        if action == "state":
            return summary(rt)
        if action in ("traces", "compare", "detail", "deliveries", "messages"):
            return inspect(self.reader, action, args)
        if action == "video":
            with rt.db.transaction() as c:
                return video_settings(c, rt.config, args)
        raise PublicError("线上控制台不支持此操作")
