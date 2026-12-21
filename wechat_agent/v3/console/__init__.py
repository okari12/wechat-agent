"""V3 control plane for the shared Mac and mobile console. No agent commands."""


def start(app):
    from wechat_agent.console.hosting import serve

    from . import protocol

    def build():
        from .auth import Sessions
        from .panel import Panel
        sessions = Sessions(app.store)
        return Panel(app, sessions), sessions

    return serve(app.store.root / ".console", build, control=protocol)
