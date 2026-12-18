from contextlib import contextmanager
import secrets
from threading import Thread

import httpx

from evals.v3.scenarios import MONTHLY
from wechat_agent.v3.contracts import digest
from wechat_agent.v3.gateway import LocalGateway
from .support import ALICE, ROOM


@contextmanager
def running_gateway(app):
    token = secrets.token_urlsafe(32)
    with LocalGateway(app, ROOM, "desk", token, port=0) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}/v3/", trust_env=False,
                              headers={"Authorization": "Bearer " + token,
                                       "X-V3-Binding": digest(ROOM.key, "desk")}, timeout=3) as client:
                yield client
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def event(rig):
    return {"key": "msg", "actor": ALICE, "addressed": True, "at": rig.now[0], "text": MONTHLY}
