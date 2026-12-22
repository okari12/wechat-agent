"""Fast local run with the dev extras: pytest -q -n 4 --dist=loadfile tests/v3."""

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


@pytest.fixture(autouse=True, scope="session")
def worker_directory(tmp_path_factory):
    """Independent simulated hosts under xdist. Spawned children still share each host's locks."""
    import os
    import tempfile

    if "PYTEST_XDIST_WORKER" not in os.environ:
        yield
        return
    with pytest.MonkeyPatch.context() as patch:
        directory = str(tmp_path_factory.mktemp("host"))
        patch.setenv("TMPDIR", directory)
        patch.setattr(tempfile, "tempdir", directory)
        yield
