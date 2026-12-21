"""Existing loopback console and pinned phone relay share credentials, commands and validation."""
from contextlib import contextmanager

import httpx

from wechat_agent.console.hosting import Hosting
from wechat_agent.console.server import make_server

from .support import ALICE, ROOM
from .test_operator_commands import OTHER
from .test_operator_commands import panel as panel  # noqa: PLC0414 - shared pytest fixture

PATH = "/v3/scopes/" + ROOM.key


@contextmanager
def running(r, *, phone=False):
    from wechat_agent.v3.console import protocol
    origin = "https://private.invalid" if phone else ""
    hosting = Hosting()
    server = make_server(r.panel, r.auth, port=0, mobile_origin=origin, control=protocol)
    hosting.add(server)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        assert server.server_address[0] == "127.0.0.1"
        with httpx.Client(base_url=url, trust_env=False, headers={
                "Origin":origin or url, "Host":(origin or url).split("//")[1]}) as client:
            yield client
    finally:
        hosting.close()


def login(client, r):
    ticket = r.auth.ticket()
    session = client.post("/api/login", json={"ticket": ticket}).json()["token"]
    client.headers["Authorization"] = "Bearer "+session
    return session


def test_rest_and_private_relay_share_the_same_scope_revision(panel):
    r = panel
    with running(r) as mac, running(r, phone=True) as mobile:
        assert mac.get(PATH).status_code == 403
        token = login(mac, r)
        mobile.headers["Authorization"] = "Bearer "+token
        assert mobile.get(PATH).status_code == 403
        mobile.headers["Authorization"] = "Bearer "+r.phone.token
        state = mac.get(PATH)
        assert state.status_code == 200 and state.headers["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in state.headers
        rev = state.json()["revision"]
        args = {"request_id": "update", "revision": rev, "section": "persona", "values": {"name":"角色甲"}}
        assert mac.patch(PATH, json=args, headers={"Origin":"null"}).status_code == 403
        response = mac.patch(PATH, json=args)
        assert response.status_code == 200 and response.json()["request_id"] == "update"
        stale = mobile.post("/api/control", json={"method":"PATCH", "path":PATH, "args":args})
        assert stale.status_code == 409 and stale.json()["revision"] == response.json()["revision"]
        assert stale.json()["code"] == "stale_revision" and "角色甲" not in stale.text
        fresh = mobile.post("/api/control", json={"method":"GET", "path":PATH, "args":{}})
        assert fresh.json()["data"]["settings"]["persona"]["name"] == "角色甲"
        assert mobile.post("/api/exit", json={}).status_code == 200
        assert mobile.get(PATH).status_code == 403 and mac.get(PATH).status_code == 200


def test_unknown_cross_scope_and_malformed_inputs_stay_closed(panel):
    r = panel
    with running(r) as client:
        ticket = r.auth.group_ticket(ROOM, ALICE, {"observe"})
        session = client.post("/api/login", json={"ticket":ticket}).json()["token"]
        client.headers["Authorization"] = "Bearer "+session
        for path in ("/v3/scopes/"+OTHER.key, "/v3/scopes/"+"1"*64, "/v3/devices"):
            response = client.get(path)
            assert response.status_code == 404 and response.json()["code"] == "unavailable"
        assert client.get("/v3/runs/"+ROOM.key+"?before=5").status_code == 200
        assert client.get("/v3/runs/"+ROOM.key+"?before=4&before=5").status_code == 400
        for path in ("/v3/events", "/v3/heartbeat", "/api/load", "/api/enroll", "/api/state"):
            assert client.post(path, json={}).status_code == 404
        for body in [b'{"method":"GET","method":"PATCH"}', b'{"private":NaN}', b'[]',
                     b'{"method":"GET","path":"/v3/scopes","args":{},"token":"secret"}', b'{"path":null}']:
            response = client.post("/api/control", headers={"Content-Type":"application/json"}, content=body)
            assert response.status_code == 400 and b"secret" not in response.content
        assert client.post("/api/control", json={"body": "a"*70_000}).status_code == 413
        assert client.get(PATH, headers={"Host":"localhost"}).status_code in (403,404)
        assert not r.model.calls


def test_background_status_checks_never_extend_an_idle_session(panel):
    from wechat_agent.console.access import IDLE_TTL
    r = panel
    with running(r) as mac:
        login(mac,r)
        args = {"method":"GET","path":"/v3/live/"+ROOM.key,"args":{}}
        r.now[0] += (IDLE_TTL-10)*1000
        status = mac.post("/api/control", json=args)
        assert status.status_code == 200 and "settings" not in status.json()["data"]
        assert status.json()["data"]["now"] == r.now[0]
        r.now[0] += 10_000
        assert mac.post("/api/control", json=args).status_code == 403
