"""O01. Mac and phone authenticate independently, then share scoped management authority."""
import pytest

from wechat_agent.console.access import mobile_code
from wechat_agent.v3.contracts import Rejected, Scope

from .support import ALICE, ROOM


def login(rig):
    from wechat_agent.v3.console.auth import Sessions
    return Sessions(rig.app.store, clock=lambda: rig.now[0]/1000)


def owner(auth):
    return auth.redeem(auth.ticket(), "mac")


def phone(auth):
    seed = b"test-only-mobile-seed-for-console"
    path = auth.home/"mobile.key"
    path.write_bytes(seed)
    path.chmod(0o600)
    return auth.mobile(mobile_code(seed, auth.clock()))


def test_revoke_session_invalidates_a_request_after_its_entrypoint_check(rig):
    auth = login(rig)
    mac, mobile = owner(auth), phone(auth)
    assert auth.valid(mobile, "phone")
    with rig.app.store.write() as db:
        first = auth.authority(db, mac, "mac")
        second = auth.authority(db, mobile, "phone")
        devices = auth.devices(db, first)
        assert {r["id"] for r in devices} == {first.device, second.device}
        assert all(v not in str(devices) for v in [mac, mobile, "test-only"])
        with pytest.raises(Rejected):
            auth.revoke_device(db, first, first.device)
        auth.revoke_device(db, first, second.device)
    assert not auth.valid(mobile, "phone") and auth.valid(mac, "mac")
    with rig.app.store.read() as db, pytest.raises(Rejected):
        auth.authority(db, mobile, "phone")
    assert not auth.valid(mac, "adapter")


OTHER = Scope("account", "group", "another")
PRIVATE = Scope("account", "dm", ALICE)


class Client:
    def __init__(self, panel, token, audience="mac"):
        self.panel, self.token, self.audience = panel, token, audience

    def request(self, method, path, data=None):
        return self.panel.request(method, path, data or {}, token=self.token, audience=self.audience)

    def show(self, scope=ROOM):
        return self.request("GET", "/v3/scopes/"+scope.key)

    def patch(self, key, revision, section, values, scope=ROOM):
        return self.request("PATCH", "/v3/scopes/"+scope.key,
                            {"request_id": key, "revision": revision, "section": section, "values": values})


@pytest.fixture
def panel(rig):
    from wechat_agent.v3.console.panel import Panel
    rig.auth = login(rig)
    rig.panel = Panel(rig.app, rig.auth)
    rig.mac = Client(rig.panel, owner(rig.auth))
    rig.phone = Client(rig.panel, phone(rig.auth), "phone")
    rig.app.configure(OTHER, enabled=True)
    rig.app.configure(PRIVATE, enabled=True)
    return rig
