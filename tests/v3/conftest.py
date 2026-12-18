import pytest

from .support import build


@pytest.fixture
def rig(tmp_path):
    setup = build(tmp_path)
    yield setup
    for app in setup.apps:
        app.close()
