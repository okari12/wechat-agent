from pathlib import Path

import pytest

from evals.v3.scenarios import MONDAY
from wechat_agent.v3.app import Message
from wechat_agent.v3.reporting.render import FONTS
from wechat_agent.v3.scheduling.calendar import stamp
from wechat_agent.v3.workspace.assets import load_image, render_image, sweep

from .support import ALICE, ROOM, bind, deliver


@pytest.fixture
def png():
    pytest.importorskip("PIL.Image")
    if not any(Path(p).is_file() for p in FONTS):
        pytest.skip("CJK font required")
    from wechat_agent.v3.reporting.render import image_bytes
    from wechat_agent.v3.reporting.reports import Evidence, interpret, select
    now = stamp(MONDAY)
    row = Evidence("id", "author", "校对", now)
    return image_bytes(interpret(select([row]), now, now + 1, {}))


def test_damaged_asset_never_delivered_or_followed(tmp_path, png):
    name = render_image(tmp_path, png)
    assert load_image(tmp_path, name) == png
    file = tmp_path / name
    file.write_bytes(png[:-1] + bytes([png[-1] ^ 1]))
    with pytest.raises(ValueError):
        load_image(tmp_path, name)
    file.unlink()
    other = tmp_path / "external"
    other.write_bytes(png)
    file.symlink_to(other)
    for value in (name, "../external", str(other)):
        with pytest.raises((ValueError, OSError)):
            load_image(tmp_path, value)
    with pytest.raises(ValueError):
        render_image(tmp_path, b"\x89PNG\r\n\x1a\ncorrupt")


def test_sweep_preserves_uncertain_files_and_unrelated_user_files(rig, png):
    import os

    root = rig.app.store.root
    untouched = root / "chat-attachment.png"
    untouched.write_bytes(png)
    rig.app.backfill(ROOM, [Message("a", ALICE, "校对", stamp(MONDAY))])
    bind(rig.app, ROOM, ALICE, "m", {"action": "report", "period": "previous_week", "format": "image"})
    rig.model.replies.extend([{}])
    rig.app.receive(ROOM, Message("m", ALICE, "总结", rig.now[0], True))
    rig.app.work_one()
    packet = deliver(rig, "uncertain")
    retained = root / packet.asset
    original = retained.read_bytes()
    old = root / render_image(root, png)
    fresh = root / render_image(root, png)
    for f in old, retained, untouched:
        os.utime(f, (0, 0))
    assert sweep(rig.app.store, before_ms=1000) == 1
    assert not old.exists()
    assert retained.read_bytes() == original
    assert all(f.read_bytes() == png for f in (fresh, untouched))
