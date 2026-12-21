"""C01–C18. Trusted management operations share the actual runtime settings and job service."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from wechat_agent.v3.contracts import Message, Rejected, Scope

from .support import ALICE, MONTH, ROOM, ask, deliver
from .test_operator_access import login, owner, phone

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


def test_two_clients_cannot_overwrite_or_duplicate_a_committed_change(panel):
    mac, phone = panel.mac, panel.phone
    rev = mac.show()["revision"]
    assert rev == phone.show()["revision"]

    def update(client, name):
        try:
            return client.patch("commit", rev, "persona", {"name": name, "style": "干练", "voice": "approved"})
        except Rejected as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as executor:
        replies = list(executor.map(update, [mac, phone], ["角色甲", "角色乙"]))
    assert replies.count("stale_revision") == 1
    winner = 1 - replies.index("stale_revision")
    client, name = [mac, phone][winner], ["角色甲", "角色乙"][winner]
    assert update(client, name) == replies[winner]
    assert update(client, "其他") == "request_conflict"
    assert panel.app.persona(ROOM) == {"name": name, "style": "干练", "voice": "approved"}
    assert panel.app.persona(OTHER)["name"] == "助手"
    assert mac.show()["revision"] == replies[winner]["revision"] != rev
    with panel.app.store.read() as db:
        audit = [dict(r) for r in db.execute("SELECT * FROM console_operations")]
        assert len(audit) == 1 and name not in str(audit) and "干练" not in str(audit)


def test_scoped_operator_never_reads_another_scope_or_unauthorized_fields(panel):
    auth = panel.auth
    scoped = Client(panel.panel, auth.redeem(auth.group_ticket(ROOM, ALICE, {"voice"}), "mac"))
    shown = scoped.request("GET", "/v3/scopes")["data"]
    assert [s["id"] for s in shown["scopes"]] == [ROOM.key]
    actual = scoped.show()
    assert set(actual["data"]["settings"]) == {"voice"}
    assert "account" not in actual["data"] and OTHER.key not in str(actual)
    for path in ["/v3/scopes/"+OTHER.key, "/v3/scopes/"+"f"*64, "/v3/devices"]:
        with pytest.raises(Rejected, match="^unavailable$"):
            scoped.request("GET", path)
    with pytest.raises(Rejected, match="unavailable"):
        scoped.patch("no", actual["revision"], "grants", {"actor": ALICE, "capabilities": ["quotes.manage"]})
    scoped.patch("voice", actual["revision"], "voice", {"input_enabled": True, "transcribe_all": True})
    assert panel.app.voice_settings(ROOM)["transcribe_all"]
    assert not panel.app.voice_settings(OTHER)["transcribe_all"]
    with pytest.raises(Rejected):
        panel.mac.patch("direct", panel.mac.show(PRIVATE)["revision"], "voice",
                        {"input_enabled": True, "transcribe_all": True}, PRIVATE)


def test_configuration_changes_use_existing_services_and_never_create_a_chat_admin_tool(panel):
    client = panel.phone
    sections = {
        "web": {"enabled": True, "auto": True}, "video": {"enabled": True, "send_mb": 35},
        "skills": {"fortune": True, "schedules": False}, "media": {"enabled": True, "indexing": "new"},
        "participation": {"free": True, "bubble": True, "echo": True, "max_daily": 2},
        "schedule_policy": {"per_member": 2, "per_scope": 8, "min_interval": 30},
        "watch_policy": {"daily_checks": 80, "max_daily": 6}, "recall": {"mode": "off"},
        "profile": {"enabled": True},
    }
    for name, values in sections.items():
        client.patch(name, client.show()["revision"], name, values)
        current = client.show()["data"]["settings"][name]
        assert all(current[k] == v for k, v in values.items()), name
    assert panel.app.video_settings(ROOM)["send_mb"] == 35
    assert panel.app.media.status(ROOM)["indexing"] == "new"
    assert panel.app.skill_settings(ROOM)["fortune"] and not panel.app.skill_settings(ROOM)["schedules"]
    assert panel.app.schedule_policy(ROOM)["per_scope"] == 8
    assert panel.app.watch_policy(ROOM)["daily_checks"] == 80
    assert panel.app.participation(ROOM)["echo"]
    assert not panel.app.skill_settings(OTHER)["fortune"]
    assert not set(panel.app.skill_settings(ROOM)) & {"admin", "grant", "console"}


def test_refuse_unknown_or_unsafe_fields_and_partial_commits(panel):
    mac = panel.mac
    rev = mac.show()["revision"]
    for i, (section, obj) in enumerate([
        ("skills", {"fortune": True, "not_present": False}), ("web", {"site": "unknown"}),
        ("grants", {"actor": "someone", "capabilities": ["media.read"]}),
        ("video", {"enabled": True, "send_mb": 2}),
        ("voice", {"api_key": "anything"}), ("scope", {"enabled": 0}),
        ("persona", {"style": 12}), ("unknown", {"enabled": True}), ("scope", {"scope": OTHER.key}),
    ]):
        with pytest.raises(Rejected):
            mac.patch(f"bad-{i}", rev, section, obj)
    assert not panel.app.skill_settings(ROOM)["fortune"]
    assert panel.app.video_settings(ROOM)["send_mb"] == 24
    assert mac.show()["revision"] == rev
    assert not panel.model.calls


def test_permission_change_cancels_queued_plan_and_disabled_scope_keeps_its_identity(panel):
    ask(panel, "create", "每个月4号提醒发月报", MONTH)
    deliver(panel)
    mac = panel.mac
    panel.app.receive(ROOM, Message("unlisted", "bob", "普通发言", panel.now[0], author="同名"))
    panel.app.receive(ROOM, Message("listed", ALICE, "普通发言", panel.now[0], author="同名"))
    members = mac.show()["data"]["members"]
    assert {m["actor"] for m in members} >= {ALICE, "bob"}
    mac.patch("grant-one", mac.show()["revision"], "grants", {"actor": "bob", "capabilities": ["media.read"]})
    members = {m["actor"]: m for m in mac.show()["data"]["members"]}
    assert members["bob"]["explicit_grants"] == ["media.read"]
    assert "schedule.repeat" in members[ALICE]["capabilities"]
    mac.patch("withdraw", mac.show()["revision"], "grants", {"actor": ALICE, "capabilities": []})
    assert panel.app.jobs(ROOM, ALICE)[0].state == "paused"
    off = mac.patch("close", mac.show()["revision"], "scope", {"enabled":False})
    assert not mac.show()["data"]["enabled"] and mac.show(OTHER)["data"]["enabled"]
    with pytest.raises(Rejected):
        mac.patch("stale", off["revision"], "web", {"enabled":True})
    mac.patch("open", off["revision"], "scope", {"enabled":True})
    assert mac.show()["data"]["enabled"]
    assert panel.app.jobs(ROOM, ALICE)[0].state == "paused"


def test_restoring_a_setting_does_not_make_an_old_edit_current(panel):
    mac = panel.mac
    baseline = {"per_member": 4, "per_scope": 25}
    rev = mac.patch("setup", mac.show()["revision"], "schedule_policy", baseline)["revision"]
    panel.app.receive(ROOM, Message("new", ALICE, "日常对话", panel.now[0]))
    assert mac.show()["revision"] == rev
    updated = panel.phone.patch("change", rev, "schedule_policy", {"per_member": 3})
    panel.phone.patch("restore", updated["revision"], "schedule_policy", baseline)
    with pytest.raises(Rejected, match="stale_revision"):
        mac.patch("too_late", rev, "schedule_policy", {"per_member": 2})


def test_every_member_is_reachable_by_identity_without_enumerating_another_room(panel):
    for i in range(104):
        panel.app.receive(ROOM, Message(f"k{i}", f"member-{i:03}", "普通发言", panel.now[0], author="同名"))
    panel.app.receive(OTHER, Message("other", "other-member", "另一条发言", panel.now[0]))
    path = "/v3/members/"+ROOM.key
    initial = panel.mac.show()["data"]
    assert len(initial["members"]) == 100 and initial["after"] == initial["members"][-1]["actor"]
    rest = panel.phone.request("GET", path, {"after": initial["after"]})["data"]
    assert not rest["after"] and rest["members"][-1]["actor"] == "member-103"
    actors = [r["actor"] for r in initial["members"] + rest["members"]]
    assert "other-member" not in actors and len(actors) == len(set(actors)) == 105
    restricted = Client(panel.panel, panel.auth.redeem(panel.auth.group_ticket(ROOM, ALICE, {"observe"}), "mac"))
    with pytest.raises(Rejected, match="unavailable"):
        restricted.request("GET", path)
    with pytest.raises(Rejected):
        panel.mac.request("GET", path, {"after": 1})


def test_video_controls_only_take_profiles_advertised_by_the_reading_extension(panel):
    from wechat_agent.v3.public_reader import PublicReader
    from wechat_agent.v3.sites import Adapter, Registry
    r, client = panel, panel.mac
    r.app.web = PublicReader()
    assert client.show()["data"]["services"]["web"]["durations"] == {}
    r.app.web = PublicReader(sites=Registry((Adapter(("example.org",), duration=("demo_video", 240)),)))
    current = client.show()
    assert current["data"]["services"]["web"]["durations"] == {"demo_video":240}
    with pytest.raises(Rejected):
        client.patch("unknown", current["revision"], "video", {"site_duration_s":{"other":12}})
    client.patch("tune", current["revision"], "video", {"site_duration_s":{"demo_video":310}})
    assert r.app.video_settings(ROOM)["site_duration_s"] == {"demo_video":310}
    assert not r.app.video_settings(OTHER)["site_duration_s"]
    assert not r.model.calls
