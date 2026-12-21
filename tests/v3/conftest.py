import pytest

from .native_support import build_trial
from .support import build


@pytest.fixture
def rig(tmp_path):
    setup = build(tmp_path)
    yield setup
    for app in setup.apps:
        app.close()


@pytest.fixture
def trial(tmp_path):
    yield from build_trial(tmp_path)
