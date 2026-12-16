"""Live limits for automatic link cards, shared by the console and worker."""
import json
import sqlite3
import time
from dataclasses import asdict, dataclass

from wechat_agent.config import AgentConfig

_KEY = "settings:link_video_limits"
_RANGES = {
    "max_video_mb": (0, 200),
    "video_target_mb": (0, 100),
    "video_send_max_mb": (1, 200),
    "video_max_duration_s": (0, 3600),
    "bilibili_video_max_duration_s": (0, 1800),
}


@dataclass(frozen=True)
class VideoLimits:
    max_video_mb: int
    video_target_mb: int
    video_send_max_mb: int
    video_max_duration_s: int
    bilibili_video_max_duration_s: int

    @classmethod
    def parse(cls, values):
        _validate(values, _RANGES)
        return cls(**values)


_READ_KEY = "settings:link_read_limits"
_READ_RANGES = {"download_mb": (0, 100), "duration_s": (1, 1800), "timeout_s": (0, 120)}


@dataclass(frozen=True)
class ReadLimits:
    download_mb: int
    duration_s: int = 180
    timeout_s: int = 0

    @classmethod
    def parse(cls, values):
        _validate(values, _READ_RANGES)
        return cls(**values)


def _validate(values, ranges):
    if not isinstance(values, dict) or values.keys() != ranges.keys():
        raise ValueError("请提交完整的视频设置")
    for key, (low, high) in ranges.items():
        if type(values[key]) is not int or not low <= values[key] <= high:
            raise ValueError("视频设置超出范围，请检查时长和大小")


def _stored(conn, key, cls, default):
    row = conn.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
    if row:
        try:
            return cls.parse(json.loads(row[0])), True
        except (TypeError, ValueError):
            pass
    return default, False


def read_analysis_limits(conn, cfg) -> tuple[ReadLimits, bool]:
    defaults = ReadLimits(download_mb=min(30, max(0, int(getattr(cfg, "max_video_mb", 30)))))
    return _stored(conn, _READ_KEY, ReadLimits, defaults)


def read_video_limits(conn: sqlite3.Connection, cfg: AgentConfig) -> tuple[VideoLimits, bool]:
    defaults = VideoLimits(**{key: getattr(cfg, key) for key in _RANGES})
    return _stored(conn, _KEY, VideoLimits, defaults)


def video_settings(conn: sqlite3.Connection, cfg: AgentConfig, args: dict) -> dict:
    """Old consoles edit transfer limits alone. Extended requests validate and apply both together."""
    if not isinstance(args, dict):
        raise ValueError("无效的视频设置")
    args = dict(args)
    extended = args.pop("with_read", False)
    if type(extended) is not bool:
        raise ValueError("无效的视频设置")
    if args.keys() == ({"limits", "read_limits"} if extended else {"limits"}):
        updates = {_KEY: VideoLimits.parse(args["limits"])}
        if extended:
            updates[_READ_KEY] = ReadLimits.parse(args["read_limits"])
        conn.executemany(
            "INSERT INTO kv_state(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            [(key, json.dumps(asdict(value)), time.time()) for key, value in updates.items()],
        )
    elif args.keys() == {"reset"} and args["reset"] is True:
        conn.execute("DELETE FROM kv_state WHERE key=?", (_KEY,))
        if extended:
            conn.execute("DELETE FROM kv_state WHERE key=?", (_READ_KEY,))
    elif args:
        raise ValueError("无效的视频设置")
    current, overridden = read_video_limits(conn, cfg)
    result = {"limits": asdict(current), "overridden": overridden}
    if extended:
        analysis, changed = read_analysis_limits(conn, cfg)
        result.update(read_limits=asdict(analysis), read_overridden=changed)
    return result
