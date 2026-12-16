"""Voice bindings survive deployment, legacy rollback and local simulations."""
import os
from dataclasses import replace

import pytest

from wechat_agent.config import AgentConfig
from wechat_agent.core import voice_bindings as bindings
from wechat_agent.core.voice_profile import load_profile


@pytest.fixture
def cfg(tmp_path):
    root = tmp_path / "bundle" / "personas"
    root.mkdir(parents=True)
    for name in ("klee", "keqing", "custom"):
        (root / (name + ".md")).write_text("---\nvoice_id: longanyang\n---\n", "utf8")
    return AgentConfig(data_dir=tmp_path / "persistent", personas_dir=root)


def legacy(cfg, name="klee", value="test-clone"):
    path = cfg.personas_dir / ".voices" / (name + ".txt")
    path.parent.mkdir(exist_ok=True)
    path.write_text(value, encoding="utf8")
    return path


def stable(cfg, name="klee"):
    return cfg.data_dir / ".voices" / (name + ".txt")


def test_new_profile_is_private_and_independent(cfg):
    cfg.personas_dir.chmod(0o555)
    try:
        bindings.bind_voice(cfg, "klee", "test-first")
        assert stable(cfg).is_file() and bindings.binding_path(cfg, "klee") == stable(cfg)
        assert load_profile(cfg, "klee").locked
        assert not (cfg.personas_dir / ".voices").exists()
        if os.name != "nt":
            assert stable(cfg).stat().st_mode & 0o777 == 0o600
            assert stable(cfg).parent.stat().st_mode & 0o777 == 0o700
        independent = replace(cfg, data_dir=cfg.data_dir / "other")
        assert not load_profile(independent, "klee").locked
        assert load_profile(independent, "klee").voice == "longanyang"
    finally:
        cfg.personas_dir.chmod(0o755)


def test_copy_recover_legacy_and_rebind_both(cfg):
    old = legacy(cfg)
    assert load_profile(cfg, "klee").voice == "test-clone"
    assert bindings.migrate_bindings(cfg) == 1
    assert bindings.migrate_bindings(cfg) == 0
    assert old.read_bytes() == stable(cfg).read_bytes()
    old.unlink()
    old.parent.rmdir()
    assert load_profile(cfg, "klee").voice == "test-clone"
    assert bindings.migrate_bindings(cfg, restore_legacy=True) == 1
    assert bindings.migrate_bindings(cfg, restore_legacy=True) == 0
    bindings.bind_voice(cfg, "klee", "test-second")
    assert old.read_text() == stable(cfg).read_text() == "test-second"
    assert bindings.is_bound(cfg, "test-second")
    bindings.unbind_voice(cfg, "klee")
    assert not bindings.is_bound(cfg, "test-second") and not old.exists() and not stable(cfg).exists()
    assert load_profile(cfg, "klee").voice == "longanyang"


def test_read_only_fallback_and_no_overwrite_on_conflict(cfg):
    other = legacy(cfg, "custom", "test-third")
    target = legacy(cfg, "keqing", "test-second")
    assert bindings.is_bound(cfg, "test-third")
    assert load_profile(cfg, "custom").voice == "test-third" and not cfg.data_dir.exists()
    stable(cfg).parent.mkdir(parents=True)
    stable(cfg, "keqing").write_text("test-new")
    assert load_profile(cfg, "keqing").voice == "test-new"
    assert bindings.is_bound(cfg, "test-second") and bindings.is_bound(cfg, "test-new")
    for mode in (False, True):
        with pytest.raises(ValueError, match="冲突") as error:
            bindings.migrate_bindings(cfg, restore_legacy=mode)
        assert "test-" not in str(error.value)
        assert other.exists() and not stable(cfg, "custom").exists() and target.read_text() == "test-second"


@pytest.mark.parametrize("bad", ["", "../external", "x\ny"])
def test_invalid_bindings_do_not_silently_switch_to_another_voice(cfg, bad):
    legacy(cfg, value=bad)
    with pytest.raises(ValueError):
        bindings.migrate_bindings(cfg)
    with pytest.raises(ValueError):
        load_profile(cfg, "klee")
    assert not stable(cfg).exists()


def test_no_link_traversal_or_invalid_names(cfg, tmp_path):
    outside = tmp_path / "target"
    outside.write_text("hidden-value", "utf8")
    try:
        legacy(cfg).unlink()
        path = cfg.personas_dir / ".voices" / "klee.txt"
        path.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not available")
    for action in (lambda: load_profile(cfg, "klee"), lambda: bindings.migrate_bindings(cfg),
                   lambda: bindings.bind_voice(cfg, "klee", "value"), lambda: bindings.unbind_voice(cfg, "klee"),
                   lambda: load_profile(cfg, "../target")):
        with pytest.raises(ValueError):
            action()
    assert outside.read_text() == "hidden-value"
    assert not stable(cfg).exists()


def test_simulation_keeps_one_read_only_profile_source(tmp_path, cfg):
    bindings.bind_voice(cfg, "keqing", "d-test")
    simulation = replace(cfg, data_dir=tmp_path / "scratch", voice_bindings_dir=bindings.binding_dir(cfg))
    assert load_profile(simulation, "keqing").voice == "d-test"
    assert not simulation.data_dir.exists()


def test_legacy_reset_and_delete_checks(cfg):
    old = legacy(cfg, name="custom")
    assert bindings.is_bound(cfg, "test-clone")
    bindings.unbind_voice(cfg, "custom")
    assert not old.exists()
    assert not bindings.is_bound(cfg, "test-clone")
    assert not stable(cfg).exists()


def test_failed_mirror_change_and_dry_run_keep_both_sources(cfg, monkeypatch):
    old = legacy(cfg)
    assert bindings.migrate_bindings(cfg, dry_run=True) == 1 and not stable(cfg).exists()
    bindings.migrate_bindings(cfg)
    original_write = bindings._write

    def fail(path, value, **kwargs):
        if path == stable(cfg):
            raise OSError("disk full")
        original_write(path, value, **kwargs)

    monkeypatch.setattr(bindings, "_write", fail)
    with pytest.raises(OSError):
        bindings.bind_voice(cfg, "klee", "test-second")
    assert old.read_text() == stable(cfg).read_text() == "test-clone"


def test_copy_loses_race_to_explicit_rebind_and_keeps_the_new_value(cfg, monkeypatch):
    legacy(cfg)
    original_link = os.link

    def raced(source, target):
        target.write_text("user-choice")
        original_link(source, target)

    monkeypatch.setattr(bindings.os, "link", raced)
    with pytest.raises(FileExistsError):
        bindings.migrate_bindings(cfg)
    assert stable(cfg).read_text() == "user-choice"
    assert list(stable(cfg).parent.iterdir()) == [stable(cfg)]
