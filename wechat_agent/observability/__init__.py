"""Message diagnostics are optional. Delivery and routing never depend on this store."""
from dataclasses import replace

from .events import point, span, timed
from .reader import TraceReader
from .writer import Recorder


def _turn(event):
    point("turn_commit", count=len(event.outbound_ids))


def _command(event):
    point("command_commit", name=event.command_name, count=len(event.outbound_ids),
          status="ok" if event.ok else "failed" if event.authorized else "rejected",
          reason="" if event.authorized else "permission_denied")


def enable(runtime, **kwargs):
    if runtime.telemetry is None:
        stream = Recorder(runtime.config, **kwargs)
        hooks = runtime.hooks
        runtime.hooks = replace(hooks, after_turn_commit=hooks.after_turn_commit + (_turn,),
                                after_command_commit=hooks.after_command_commit + (_command,))
        runtime.telemetry = runtime.delivery.telemetry = stream
    return runtime.telemetry
