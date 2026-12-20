from dataclasses import replace
from hashlib import sha256

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.plugins import material, schedules

from .native_support import tools
from .support import ALICE, ROOM, ask, enable_tools


def test_greeting_and_disabled_native_skill_never_read_files(rig, monkeypatch):
    def unexpected(*args):
        pytest.fail("unexpected material read")

    monkeypatch.setattr(material, "_read", unexpected)
    assert schedules.material_fingerprint()
    assert not schedules.native_guidance({"schedules"}, None)
    assert not schedules.native_guidance(set(), "create")
    assert not schedules.native_guidance({"schedules"}, "answer")
    enable_tools(rig)
    ask(rig, "hello", "你好", "你好呀")
    assert len(rig.model.calls) == 1


def test_native_uses_only_current_reference():
    create = schedules.native_guidance({"schedules"}, "create")
    listing = schedules.native_guidance({"schedules"}, "list")
    edit = schedules.native_guidance({"schedules"}, "edit")
    assert "trigger" in create and "trigger" not in listing + edit
    assert "本人" in listing and "候选" in edit
    assert all(
        "open_skill" not in text and "material.schedules" not in text for text in (create, listing, edit)
    )


def test_changed_guide_invalidates_decision_after_expansion(rig, monkeypatch):
    def change():
        monkeypatch.setattr(schedules, "_GUIDE", replace(schedules._GUIDE, version=2))
        return tools(("list", "schedule", {"action": "list"}))

    old = schedules.material_fingerprint()
    enable_tools(rig)
    rig.model.replies = [change]
    run = ask(rig, "open", "查看我的提醒", "好")
    assert old != schedules.material_fingerprint()
    assert rig.app.status(ROOM, ALICE, run)["reason"] == "invalid_skill"


@pytest.mark.parametrize(
    "target",
    [
        "../other.md",
        "/tmp/x.md",
        "https://example.org",
        "file.md#footer",
        "file.md?x",
        "unlisted.md",
        "folder/file.md",
        "C:\\folder\\file.md",
    ],
)
def test_rejects_out_of_directory_and_undeclared_references(tmp_path, monkeypatch, target):
    monkeypatch.setattr(material, "_ROOT", tmp_path)
    body = f"[规则]({target})".encode()
    (tmp_path / "main.md").write_bytes(body)
    guide = material.Guide(1, (("main.md", sha256(body).hexdigest()),))
    with pytest.raises(Rejected, match="invalid_skill"):
        guide.load("main.md")


def test_rejects_symlink_tampering_and_oversized_content(tmp_path, monkeypatch):
    root = tmp_path / "guides"
    root.mkdir()
    monkeypatch.setattr(material, "_ROOT", root)
    external = tmp_path / "external.md"
    external.write_bytes(b"body")
    path = root / "main.md"
    path.symlink_to(external)
    guide = material.Guide(1, (("main.md", sha256(b"body").hexdigest()),))
    with pytest.raises(Rejected, match="invalid_skill"):
        guide.load("main.md")
    path.unlink()
    path.write_bytes(b"changed")
    with pytest.raises(Rejected, match="invalid_skill"):
        guide.load("main.md")
    large = b"a" * 10000
    path.write_bytes(large)
    with pytest.raises(Rejected, match="invalid_skill"):
        material.Guide(1, (("main.md", sha256(large).hexdigest()),)).load("main.md")


@pytest.mark.parametrize("mode", ["commit", "disable", "version"])
def test_native_schedule_entry_and_commit_revalidation(trial, monkeypatch, mode):
    from .native_support import run, tools

    trial.app.native_read = replace(trial.app.native_read, actions=True)
    read = material._read
    opened = []

    def record(name, checksum):
        opened.append(name)
        return read(name, checksum)

    monkeypatch.setattr(material, "_read", record)
    trial.model.replies.append("你好")
    run(trial, key="hello")
    assert not opened and len(trial.model.calls) == 1

    def finish():
        if mode == "disable":
            trial.app.set_skill(ROOM, "schedules", enabled=False)
        elif mode == "version":
            monkeypatch.setattr(schedules, "_GUIDE", replace(schedules._GUIDE, version=2))
        return "好的"

    decision = {"action": "create", "trigger": {"kind": "at", "after_minutes": 30}, "text": "发月报"}
    trial.model.replies.extend([tools(("order", "schedule", decision)), finish])
    rid = run(trial, "半小时后提醒我发月报", key="remind")
    assert opened == ["create.md", "native.md"]
    assert "日程操作只通过本轮提供的" in str(trial.model.calls[2]["messages"])
    assert len(trial.model.calls) == 3
    assert len(trial.app.jobs(ROOM, ALICE)) == (1 if mode == "commit" else 0)
    status = trial.app.status(ROOM, ALICE, rid)
    if mode == "disable":
        assert status["state"] == "cancelled"
    elif mode == "version":
        assert status["reason"] == "invalid_skill"
    else:
        assert status["reason"] == "create"


def test_legacy_catalog_revision_cannot_open_replaced_material(rig, monkeypatch):
    def change():
        monkeypatch.setattr(schedules, "_GUIDE", replace(schedules._GUIDE, version=2))
        return tools(("list", "schedule", {"action": "list"}))

    enable_tools(rig)
    rid = ask(rig, "open", "查看我的提醒", change)
    assert len(rig.model.calls) == 1
    assert rig.app.status(ROOM, ALICE, rid)["reason"] == "invalid_skill"


@pytest.mark.parametrize("child", ["[循环](main.md)", "[下一级](more.md)", "x" * 8100])
def test_reference_must_be_a_leaf_within_total_budget(tmp_path, monkeypatch, child):
    monkeypatch.setattr(material, "_ROOT", tmp_path)
    files = {"main.md": "a" * 150 + "\n[规则](rules.md)", "rules.md": child, "more.md": "其他内容"}
    pins = []
    for name, text in files.items():
        data = text.encode()
        (tmp_path / name).write_bytes(data)
        pins.append((name, sha256(data).hexdigest()))
    with pytest.raises(Rejected, match="invalid_skill"):
        material.Guide(1, tuple(pins)).load("main.md")
