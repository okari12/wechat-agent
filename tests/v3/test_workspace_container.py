"""Local command/cleanup contracts. A separate opt-in test actually uses Docker."""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.workbench import container
from wechat_agent.v3.workbench.backend import MontyBackend

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Unix container runner")
LIGHT = SimpleNamespace(identity="test")
IMAGE = "sha256:"+"a"*64


def backend(tmp_path, cli=("/bin/false",), workers=1):
    return container.DockerBackend(LIGHT, cli, IMAGE, tmp_path/"pool", workers)


def test_docker_flags_and_only_one_host_mount(tmp_path):
    args = container.command(("docker",), IMAGE, "v3-work-example", tmp_path/"in")
    assert args[-1] == IMAGE
    assert {"--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--user=65532:65532", "--cpus=1.0", "--memory=384m", "--memory-swap=512m",
            "--pids-limit=64", "--pull=never", "--rm", "--log-driver=none"} <= set(args)
    mounts = [args[i+1] for i,x in enumerate(args) if x == "--tmpfs"]
    assert len(mounts) == 2
    assert mounts[0].startswith("/tmp:rw,noexec,nosuid,nodev,size=64m")
    assert mounts[1].startswith("/work/out:rw,noexec,nosuid,nodev,size=16m")
    assert args.count("--mount") == 1 and args[args.index("--mount")+1] == (
        f"type=bind,source={tmp_path}/in,target=/work/in,readonly,bind-propagation=rprivate")
    assert not any(x in str(args) for x in ("docker.sock", "/Users/", "xwechat", "--privileged", "--volume", "--env"))


def test_plain_arithmetic_never_needs_docker(tmp_path):
    pytest.importorskip("pydantic_monty")
    runtime = container.DockerBackend(MontyBackend.installed(), ("absent",), IMAGE, tmp_path/"pool")
    assert runtime.compute("2*3", {}, anchor=1000, timeout=2).value == 6
    assert not runtime.root.exists()
    assert runtime.compute("import pandas", {}, anchor=1000, timeout=2).code == "service_unavailable"


@pytest.mark.parametrize("mode,expected", [
    ("ok", "ok"), ("timeout", "compute_limit"), ("oversize", "compute_limit"),
    ("crash", "service_unavailable"), ("bad_json", "compute_error"), ("oom", "compute_limit"),
])
def test_bounded_cli_transport_and_cleanup(tmp_path, mode, expected, monkeypatch):
    """The probe is not Docker. It checks process lifetime, host staging and cleanup."""
    monkeypatch.setenv("WECHAT_V3_MODEL_KEY", "sentinel-not-for-the-child")
    test_cli = tmp_path/"inspect.py"
    log = tmp_path/"events"
    test_cli.write_text('''
import json, os, pathlib, sys, time
log, mode, cmd = sys.argv[1:4]
with open(log, "a") as f:
    f.write(json.dumps(sys.argv[3:])+"\\n")
if cmd=="rm":
    sys.exit(0)
assert not os.environ.get("WECHAT_V3_MODEL_KEY")
directory = pathlib.Path(sys.argv[sys.argv.index("--mount")+1].split(",")[1][7:])
p, = directory.iterdir()
assert p.name == "1.txt" and p.read_bytes()==b"only allowed input"
assert not directory.stat().st_mode & 0o222 and not p.stat().st_mode & 0o222
assert json.load(sys.stdin)["code"] == "fixture"
if mode=="timeout":
    time.sleep(8)
if mode=="oversize":
    sys.stdout.write("a"*500000)
elif mode=="crash":
    sys.exit(125)
elif mode=="oom":
    sys.exit(137)
elif mode=="bad_json":
    print("invalid")
else:
    print('{"value":5,"files":[]}')
''')
    runtime = backend(tmp_path, (sys.executable, "-I", str(test_cli), str(log), mode))
    monkeypatch.setattr(container, "MAX_REPLY", 4000)
    start = time.monotonic()
    result = runtime.compute("fixture", {}, files=(("txt", b"only allowed input"),), timeout=1.5, anchor=0)
    assert time.monotonic()-start < 6
    assert result.code == expected
    run, cleanup = map(json.loads, log.read_text().splitlines())
    assert cleanup == ["rm", "-f", run[run.index("--name")+1]]
    assert [p.name for p in runtime.root.iterdir()] == ["slot-0"]
    assert not any("fixture" in a for a in run)


def test_host_concurrency_shared_by_instances(tmp_path):
    run = backend(tmp_path)
    with container._slot(run.root, 1), ThreadPoolExecutor(max_workers=1) as pool:
        busy = pool.submit(backend(tmp_path).compute, "import pandas", {}, anchor=0, timeout=2).result()
        assert busy.code == "compute_limit"
        with (
            container._slot(run.root, 2),
            pytest.raises(Rejected, match="compute_limit"),
            container._slot(run.root, 2),
        ):
            pytest.fail("third admitted")
    with container._slot(run.root, 1):
        pass


@pytest.mark.parametrize("bad", [["../x.csv"], ["/tmp/m.png"], ["a.tar.gz"], ["a.py"], ["a.xlsm"],
                                 ["a.png","a.png"], ["x.txt"]*4, ["x\0.pdf"], [1], [], ["a.xls"]])
def test_outputs_are_declarations_not_paths(bad):
    with pytest.raises(Rejected, match="invalid_arguments"):
        container.validate_names(bad)


def test_reply_is_untrusted_and_errors_do_not_expose_details():
    assert container._unpack(b'{"files":[],"value":1}', ["a.txt"]).code == "compute_error"
    assert container._unpack(b'{"error":"private content","line":-1}', ()).error == "RuntimeError"
    assert container._unpack(b'{"value":1,"files":["???"]}', ["a.txt"]).code == "compute_error"
    assert container._unpack(b'{"value":0,"files":[],"debug":"raw"}', ()).code == "compute_error"
    big = base64.b64encode(b"x" * (container.formats.MAX_BYTES + 1)).decode()
    assert container._unpack(json.dumps({"value":1, "files":[big]}).encode(), ["a.csv"]).code == "compute_limit"


@pytest.mark.skipif(not (shutil.which("docker") and Path("/var/run/docker.sock").is_socket()),
                    reason="Requires local Docker and prebuilt wechat-v3-workspace:1")
def test_live_docker_isolation_and_recovery():
    runtime = container.DockerBackend.installed(LIGHT)
    probe = """import os, socket, pathlib, subprocess
assert os.geteuid() == 65532 and not os.path.exists('/var/run/docker.sock')
cg = pathlib.Path('/sys/fs/cgroup')
if (cg/'cgroup.controllers').exists():
    assert int((cg/'memory.max').read_text()) == 384 * 1024**2
    assert int((cg/'memory.swap.max').read_text()) == 128 * 1024**2
    assert int((cg/'pids.max').read_text()) == 64
    quota, period = (cg/'cpu.max').read_text().split()
    assert int(quota) == int(period)
assert set(os.listdir('/sys/class/net')) == {'lo'}
assert 'CapEff:\\t0000000000000000' in open('/proc/self/status').read()
assert 'NoNewPrivs:\\t1' in open('/proc/self/status').read()
for p in ('/work/in/1.txt','/blocked'):
    try:
        open(p, 'wb')
    except OSError:
        pass
    else:
        raise AssertionError()
assert pathlib.Path('/work/in/1.txt').read_text() == 'test'
assert os.statvfs('/work/out').f_blocks * os.statvfs('/work/out').f_frsize <= 16*1024*1024
assert os.statvfs('/tmp').f_blocks * os.statvfs('/tmp').f_frsize <= 64*1024*1024
subprocess.run(['ffmpeg','-version'],check=True,capture_output=True)
'isolated'"""
    assert runtime.compute(probe, {}, files=(("txt", b"test"),), anchor=0, timeout=12).value == "isolated"
    from .file_support import xlsx
    from .test_file_computation import PROGRAM

    data = {"inputs": ["/work/in/1.xlsx"], "sources": [[{"title": "A17", "text": "100"}],
                                                      [{"title": "B24", "text": "115"}]]}
    computed = runtime.compute(PROGRAM, data, files=(("xlsx", xlsx()),), outputs=("total.png", "summary.csv"),
                               anchor=0, timeout=25)
    assert computed.value == [300, 315, 15]
    assert computed.outputs[0].startswith(b"\x89PNG") and b"300,315,15" in computed.outputs[1]
    assert runtime.compute("import time; time.sleep(20)", {}, anchor=0, timeout=2).code == "compute_limit"
    assert not subprocess.check_output([*runtime.cli,"ps","-aq","--filter", "name=^/v3-work-"]).strip()
