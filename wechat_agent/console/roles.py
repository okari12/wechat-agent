"""Use the same private persona text and voice binding as the running conversation."""
import os
from pathlib import Path
import re
import tempfile
import threading

from wechat_agent.core.voice_bindings import bound_voice
from wechat_agent.core.voice_profile import SYSTEM_VOICES, load_profile
from wechat_agent.memory.context import list_available_personas

from . import demo
from .policies import check_version, version
from .server import PublicError

_LOCK = threading.RLock()
_DEMOS = threading.BoundedSemaphore(2)


def _installed(cfg):
    return [key for key in list_available_personas(cfg.personas_dir)
            if re.fullmatch(r"[\w-]+", key) and any(
                (cfg.personas_dir / (key + ext)).is_file() and not (cfg.personas_dir / (key + ext)).is_symlink()
                for ext in (".md", ".txt"))]


def people(cfg):
    result = {}
    for key in _installed(cfg):
        profile = load_profile(cfg, key)
        result[key] = dict(name=profile.display_name, voice=profile.voice if profile.voice in SYSTEM_VOICES else "",
                           bound=bool(bound_voice(cfg, key)), locked=profile.locked, rate=profile.rate)
    return result


def _path(cfg, name, scene):
    if name not in _installed(cfg) or scene not in ("group", "dm"):
        raise PublicError("请选择有效的人设和场景")
    folder = cfg.data_dir / "persona_prompts"
    path = folder / f"{name}.{scene}.txt"
    if (folder.is_symlink() or (folder.exists() and not folder.is_dir()) or path.is_symlink()
            or (path.exists() and not path.is_file())):
        raise PublicError("人设目录或文件无效")
    return path


def _snapshot(rt, name, scene, path):
    custom = path.is_file() and bool(path.read_text("utf-8-sig").strip())
    return version(dict(persona=name, scene=scene, custom=custom, prompt=rt.context_builder._persona_body(name, scene)))


def _store(path, prompt):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        temp = Path(f.name)
        try:
            f.write(prompt + "\n")
            f.flush()
            os.fsync(f.fileno())
            f.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def persona(rt, args):
    name, scene = args.get("persona"), args.get("scene")
    with _LOCK:
        path = _path(rt.config, name, scene)
        view = _snapshot(rt, name, scene, path)
        if args.keys() == {"persona", "scene"}:
            return view
        check_version(view, args)
        if args.keys() == {"persona", "scene", "revision", "reset"} and args["reset"] is True:
            path.unlink(missing_ok=True)
        elif args.keys() == {"persona", "scene", "revision", "prompt"}:
            prompt = args["prompt"]
            if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 30000 or "\x00" in prompt:
                raise PublicError("提示词需为 1 至 30000 字")
            _store(path, prompt.strip())
        else:
            raise PublicError("请选择一个要更新的场景")
        return _snapshot(rt, name, scene, path)


def sample(rt, action, args):
    name = args.get("persona")
    if name not in _installed(rt.config):
        raise PublicError("请先选择人设")
    if not _DEMOS.acquire(blocking=False):
        raise PublicError("正在处理其他试听或模拟请求，请稍后重试")
    try:
        if action == "preview":
            if args.get("emotion") not in demo.LINES or not rt.config.dashscope_api_key:
                raise PublicError("请检查情绪选项和百炼配置")
            result = demo.preview(rt.config, rt.billing, name, args["emotion"])
        else:
            text = args.get("text")
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 1000:
                raise PublicError("模拟消息需为 1 至 1000 字")
            scene = "group" if args.get("group") is True else "dm"
            current = persona(rt, dict(persona=name, scene=scene))
            result = demo.simulate(rt.config, rt.billing, args, rt.config.data_dir, prompt=current["prompt"])
            result.pop("items", None)
        result.pop("voice", None)
        return result
    finally:
        _DEMOS.release()
