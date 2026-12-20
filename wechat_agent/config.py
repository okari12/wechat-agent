"""Configuration loading for wechat-agent."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

DEFAULT_VIDEO_SEND_MAX_MB = 24


@dataclass(frozen=True)
class BlipbirdKey:
    """A selected Blipbird credential, kept distinct from legacy plain strings."""
    value: str = field(repr=False)


def _dotenv_values(env_path: Path) -> dict[str, str]:
    values = {}
    if env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip():
                values.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return values


def _load_dotenv(env_path: Path) -> None:
    """Explicit export for the standalone Windows test process only."""
    for key, value in _dotenv_values(env_path).items():
        os.environ.setdefault(key, value)


# Service settings use AGENT_<FIELD> except for these established names.
_ENV_NAMES = {
    "dashscope_api_key": "DASHSCOPE_API_KEY",
    "voice_input": "VOICE_INPUT_ENABLED",
    "voice_output": "VOICE_OUTPUT_ENABLED",
    "voice_group_all": "VOICE_GROUP_TRANSCRIBE_ALL",
    "voice_max_duration": "VOICE_MAX_DURATION",
    "voice_id": "VOICE_ID",
    "codex_auth_path": "CODEX_AUTH_PATH",
    "codex_model": "CODEX_MODEL",
    "codex_reasoning_effort": "CODEX_REASONING_EFFORT",
    "codex_url": "CODEX_URL",
    "openai_base_url": "OPENAI_BASE_URL",
    "openai_api_key": "OPENAI_API_KEY",
    "openai_model": "OPENAI_MODEL",
    "agent_token": "WECHAT_AGENT_TOKEN",
    "admin_user_id": "WECHAT_ADMIN_ID",
    "image_batch_enabled": "AGENT_IMAGE_BATCH",
    "link_merge_forward_staging_chat": "AGENT_FORWARD_STAGING_CHAT",
    "sandbox_bay_url": "SANDBOX_BAY_URL",
    "sandbox_bay_token": "SANDBOX_BAY_TOKEN",
    "sandbox_profile": "SANDBOX_PROFILE",
    "sandbox_ttl_s": "SANDBOX_TTL_S",
    "sandbox_timeout_s": "SANDBOX_TIMEOUT_S",
    "deepseek_api_key": "DEEPSEEK_API_KEY",
    "tavily_api_key": "TAVILY_API_KEY",
    "twitterapi_io_key": "TWITTERAPI_IO_KEY",
    "blipbird_api_key": "BLIPBIRD_API_KEY",
    "wordcloud_font_path": "WORDCLOUD_FONT_PATH",
}
_RUNTIME_ONLY = frozenset(("voice_profiles", "voice_chances", "managed_console", "voice_bindings_dir"))
_BOUNDS = {
    "voice_max_duration": (1, 30), "max_video_mb": (0, 200),
    "video_target_mb": (0, 100), "video_send_max_mb": (1, 200),
    "video_max_duration_s": (0, 3600), "bilibili_video_max_duration_s": (0, 1800),
    "heartflow_talk_value": (0., 1.), "heartflow_view_floor": (0., 1.),
    "url_cache_ttl_s": (0., None), "auto_url_dedup_window_s": (0., None),
    "repeater_min_senders": (2, None), "ambient_probe_every_n": (2, None),
    "diagnosis_first_lookback_messages": (1, None), "diagnosis_scan_max_messages": (1, None),
    "diagnosis_max_turns_per_scope": (1, None), "double_reply_window_s": (0., None),
    "sandbox_ttl_s": (60, None), "sandbox_timeout_s": (1, 60),
}
_PUBLIC = """
provider default_persona max_model_turns max_tool_calls turn_timeout_s history_max_turns
history_max_chars group_cooldown_s group_hourly_cap command_lease_s in_dialog_window_s
proactive_cooldown_s ambient_probe_every_n auto_image_caption diagnosis_interval_s
consolidation_interval_s heartflow_mode image_batch_enabled link_merge_forward max_video_mb
video_target_mb video_send_max_mb video_max_duration_s bilibili_video_max_duration_s
auto_url_async url_cache_ttl_s auto_url_dedup_window_s trace_enabled voice_input
voice_output voice_group_all voice_max_duration
""".split()


def _parse(name, raw, default):
    value = raw.strip()
    if isinstance(default, bool):
        if name in ("image_batch_enabled", "link_merge_forward", "auto_url_async", "auto_image_caption"):
            return value.lower() not in ("0", "false", "off", "no")
        return value.lower() in ("1", "true", "yes", "on")
    if isinstance(default, Path):
        return Path(raw).expanduser()
    if name == "optional_skills":
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    if isinstance(default, (int, float)):
        number = type(default)(value)
        if not math.isfinite(number) or (name == "port" and not 0 <= number <= 65535):
            raise ValueError()
        if name in _BOUNDS:
            low, high = _BOUNDS[name]
            number = max(low, number)
            if high is not None:
                number = min(high, number)
        return number
    if name in ("budget_daily", "budget_monthly", "group_budgets", "budget_holidays"):
        return raw
    if name == "heartflow_mode":
        return value.lower() if value.lower() in ("legacy", "soft", "shadow") else default
    if name == "provider":
        return value.lower()
    if name in ("openai_base_url", "sandbox_bay_url"):
        return value.rstrip("/")
    if name in ("voice_id", "sandbox_profile"):
        return value or default
    return value


@dataclass(frozen=True)
class AgentConfig:
    provider: str = "codex"  # "codex" | "openai_compat"
    codex_auth_path: Path = Path.home() / ".codex" / "auth.json"
    codex_model: str = "gpt-5.3-codex"
    codex_reasoning_effort: str = "low"
    codex_url: str = field(default="https://chatgpt.com/backend-api/codex/responses", repr=False)

    openai_base_url: str = field(default="https://api.openai.com/v1", repr=False)
    openai_api_key: str = field(default="", repr=False)
    openai_model: str = "gpt-4o-mini"

    host: str = field(default="127.0.0.1", repr=False)
    port: int = 8787
    agent_token: str = field(default="", repr=False)
    admin_user_id: str = field(default="", repr=False)
    budget_daily: str = "5"
    budget_monthly: str = "50"
    group_budgets: str = field(default="{}", repr=False)
    budget_holidays: str = ""

    data_dir: Path = Path("./data")
    personas_dir: Path = Path("./personas")
    skills_dir: Path = Path("./skills")
    default_persona: str = "assistant"

    max_model_turns: int = 4
    max_tool_calls: int = 6
    turn_timeout_s: float = 45.0
    history_max_turns: int = 12
    history_max_chars: int = 12000

    group_cooldown_s: float = 6.0
    group_hourly_cap: int = 40
    command_lease_s: float = 25.0
    burst_quiet_s: float = 0.0
    burst_max_wait_s: float = 4.0
    empty_mention_quiet_s: float = 2.5
    stale_event_s: float = 0.0
    output_dedup_window_s: float = 45.0
    group_prompt_dedup_window_s: float = 15.0
    planner_model: str = ""
    in_dialog_window_s: float = 45.0
    proactive_cooldown_s: float = 150.0
    repeater_min_senders: int = 3
    ambient_probe_every_n: int = 12
    media_max_bytes: int = 500 * 1024 * 1024
    media_max_age_s: float = 7 * 86400.0
    auto_image_caption: bool = False
    diagnosis_interval_s: float = 21600.0
    diagnosis_first_lookback_messages: int = 200
    diagnosis_scan_max_messages: int = 400
    diagnosis_max_turns_per_scope: int = 20
    double_reply_window_s: float = 10.0
    consolidation_interval_s: float = 21600.0
    consolidation_max_groups: int = 5
    sandbox_bay_url: str = field(default="", repr=False)
    sandbox_bay_token: str = field(default="", repr=False)
    sandbox_profile: str = "python-default"
    sandbox_ttl_s: int = 900
    sandbox_timeout_s: int = 20

    # Layer-0 Heartflow. Appended last so positional construction of all
    # pre-existing fields stays backward compatible. Dataclass default stays
    # `legacy`; only `from_env()` defaults to `soft`.
    heartflow_mode: str = "legacy"
    heartflow_talk_value: float = 0.85
    heartflow_view_floor: float = 0.20
    heartflow_silence_wake: bool = False

    # Outbound media delivery options (all parameter-driven, no hardcoded chat names).
    image_batch_enabled: bool = True
    link_merge_forward: bool = False
    link_merge_forward_staging_chat: str = field(default="", repr=False)
    max_video_mb: int = 100
    video_target_mb: int = 14
    video_send_max_mb: int = DEFAULT_VIDEO_SEND_MAX_MB
    video_max_duration_s: int = 480
    bilibili_video_max_duration_s: int = 300
    auto_url_async: bool = False
    link_review_topics: str = field(default="", repr=False)
    url_cache_ttl_s: float = 3600.0
    auto_url_dedup_window_s: float = 1800.0
    dashscope_api_key: str = field(default="", repr=False)
    voice_input: bool = True
    voice_output: bool = True
    voice_group_all: bool = False
    voice_max_duration: int = 30
    voice_id: str = field(default="longanyang", repr=False)
    voice_profiles: dict = field(default_factory=dict, compare=False, repr=False)
    voice_chances: tuple[int, int] | None = None
    managed_console: bool = False
    trace_enabled: bool = True
    optional_skills: tuple[str, ...] = ()

    # None is reserved for legacy embedded callers that supply process-level overrides.
    deepseek_api_key: str | None = field(default=None, repr=False, compare=False)
    tavily_api_key: str | None = field(default=None, repr=False, compare=False)
    twitterapi_io_key: str | None = field(default=None, repr=False, compare=False)
    x_provider: str = "twitterapi_io"
    blipbird_api_key: str = field(default="", repr=False, compare=False)
    wordcloud_font_path: str | None = field(default=None, repr=False, compare=False)
    voice_bindings_dir: Path | None = field(default=None, repr=False)
    _sources: tuple[tuple[str, str], ...] = field(default=(), repr=False, compare=False)

    @property
    def x_read_key(self) -> str | BlipbirdKey | None:
        # Keep even a missing selected key distinct from a process-level fallback.
        if self.x_provider == "blipbird":
            return BlipbirdKey(self.blipbird_api_key.strip())
        return self.twitterapi_io_key

    @property
    def db_path(self) -> Path:
        return self.data_dir / "agent.db"

    @property
    def stickers_dir(self) -> Path:
        return self.data_dir / "stickers"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @classmethod
    def service_defaults(cls) -> "AgentConfig":
        """Production profile. Direct construction keeps the embedded/synchronous profile."""
        return cls(
            max_model_turns=8, max_tool_calls=12, history_max_turns=24, history_max_chars=24000,
            in_dialog_window_s=120., proactive_cooldown_s=60., ambient_probe_every_n=4,
            auto_image_caption=True, diagnosis_interval_s=3600., consolidation_interval_s=3600.,
            heartflow_mode="soft", link_merge_forward=True, auto_url_async=True,
            deepseek_api_key="", tavily_api_key="", twitterapi_io_key="", wordcloud_font_path="",
        )

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "AgentConfig":
        """Read a complete instance configuration without consulting other instances."""
        return cls._resolve(dict(values), {})

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "AgentConfig":
        local = _dotenv_values(env_file if env_file is not None else Path.cwd() / ".env")
        environment = dict(os.environ)
        sources = {key: "file" for key in local}
        sources.update(dict.fromkeys(environment, "environment"))
        return cls._resolve({**local, **environment}, sources)

    @classmethod
    def _resolve(cls, values, sources):
        profile = cls.service_defaults()
        settings = {}
        used = []
        for item in fields(profile):
            name = item.name
            if name.startswith("_") or name in _RUNTIME_ONLY:
                continue
            key = _ENV_NAMES.get(name, "AGENT_" + name.upper())
            if key not in values:
                continue
            try:
                settings[name] = _parse(name, values[key], getattr(profile, name))
            except (TypeError, ValueError, OverflowError, AttributeError, RuntimeError):
                raise ValueError(f"Invalid setting {key}") from None
            if name in _PUBLIC:
                used.append((name, sources.get(key, "mapping")))
        return replace(profile, _sources=tuple(used), **settings)

    def public_settings(self) -> dict:
        """Only documented runtime controls. Never export the complete config."""
        sources = dict(self._sources)
        return {key: {"value": getattr(self, key), "source": sources.get(key, "default")}
                for key in _PUBLIC}
