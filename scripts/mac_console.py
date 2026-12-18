#!/usr/bin/python3
"""Open the shared console on a Mac. No local worker and no credentials on disk."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys

BASE = Path(__file__).resolve().parent
HELPER = BASE / "ConsoleWindow"


def v3_directory(cfg):
    root = cfg["v3_data"]
    if (not isinstance(root, str) or len(root) > 512
            or not re.fullmatch(r"(?:/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)+", root)):
        raise ValueError("请检查 V3 数据目录")
    return root


def settings(path):
    if (path.is_symlink() or not path.is_file() or path.stat().st_size > 2048 or
            os.name != "nt" and (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077)):
        raise ValueError("配置文件权限无效")
    cfg = json.loads(path.read_text("utf-8"))
    if not isinstance(cfg, dict) or set(cfg) - {"v3_data"} != {"target","jump","port"}:
        raise ValueError("配置字段无效")
    for key in ("jump", "target"):
        value = cfg[key]
        if key == "jump" and value == "":
            continue
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_@.-]{0,254}", value):
            raise ValueError("请检查 SSH 地址")
    if type(cfg["port"]) is not int or not 1024 <= cfg["port"] <= 65535:
        raise ValueError("请检查 SSH 端口")
    if "v3_data" in cfg:
        v3_directory(cfg)
    return cfg


def ssh(cfg, action):
    if action not in {"attach", "pair"}:
        raise ValueError("无效操作")
    cmd = ["/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=12", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=20",
           "-o", "ServerAliveCountMax=3", "-o", "ControlPath=none"]
    if cfg["jump"]:
        cmd += ["-J", cfg["jump"]]
    if action == "attach":
        addr = f"127.0.0.1:{cfg['port']}"
        cmd += ["-L", f"{addr}:{addr}"]
    module = ("wechat_agent.v3.console " + action + " --data " + v3_directory(cfg)
              if "v3_data" in cfg else "wechat_agent.console " + action)
    return cmd + [cfg["target"], "cd /opt/wechat-agent && exec .venv/bin/python -I -B -m " + module]


def window(data):
    # Neither login material nor the pairing key should appear in process arguments.
    subprocess.run([str(HELPER)], input=json.dumps(data).encode(), check=True)


@contextmanager
def session(cfg, video=False):
    proc = subprocess.Popen(ssh(cfg, "attach"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    try:
        if not select.select([proc.stdout], [], [], 40)[0]:
            raise RuntimeError("连接超时，请检查私网和 SSH 连接。")
        raw = proc.stdout.readline(46).strip()
        if proc.poll() is not None or not re.fullmatch(rb"[a-zA-Z0-9_-]{43}", raw):
            raise RuntimeError("无法建立专用连接。若已打开控制台，请先在原窗口退出登录。")
        link = f"http://127.0.0.1:{cfg['port']}/#" + raw.decode("ascii")
        yield link + (".video" if video else ""), proc
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=7)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait()
        proc.stdout.close()


def pair(cfg):
    result = subprocess.run(ssh(cfg, "pair"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=40, check=True)
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or set(data) != {"otp", "url"}:
        raise ValueError("配对码不可用")
    window(data)


def main(action):
    cfg = settings(BASE / "config.json")
    print("正在连接线上微信机器人…", flush=True)
    if action == "pair":
        pair(cfg)
        return
    if action not in {"open","video"}:
        raise ValueError("不支持的操作")
    with session(cfg, action == "video") as (link, proc):
        window({"open":link})
        print("请保留本窗口。网页上退出登录或按 Control-C 可断开连接，机器人会继续运行。", flush=True)
        if proc.wait():
            raise RuntimeError("连接已断开，请重新打开控制台。")
        print("已结束本次连接。")


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) > 1 else "open")
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:
        sys.exit(str(e))
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("无法打开控制台，请检查本机配置、私网和 SSH 连接。")
