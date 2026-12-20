"""A turn-local binding is both the model's offer and its only dispatch route."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from ..contracts import Rejected, digest
from ..runtime import NATIVE_LEASE_MS

# Leave time for the external call to record its result before the current lease ends.
SINGLE_SEND_SECONDS = NATIVE_LEASE_MS // 1000 - 5


def schema(name, description, fields, *, optional=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": fields,
                "additionalProperties": False,
                "required": [k for k in fields if k not in optional],
            },
        },
    }


@dataclass(frozen=True)
class Policy:
    """Execution semantics, fixed by trusted code. A model cannot opt itself into retries."""

    exclusive: bool = False
    repeatable: bool = False
    external: bool = False
    retry_read: bool = False
    max_chars: int = 2048
    timeout_s: int = 15

    def __post_init__(self):
        single_send = self.external and self.exclusive and not (self.retry_read or self.repeatable)
        if (
            self.retry_read
            and not self.external
            or not 0 < self.max_chars <= 16_384
            or not 0 < self.timeout_s <= (SINGLE_SEND_SECONDS if single_send else 30)
        ):
            raise ValueError("invalid_tool_policy")


READ = Policy()
REMOTE_READ = Policy(external=True, retry_read=True)
STAGE = Policy(exclusive=True)
LOCAL_CHANGE = Policy(repeatable=True, max_chars=8192)
SELECT = Policy(exclusive=True, repeatable=True)


@dataclass(frozen=True)
class Tool:
    spec: dict
    invoke: Callable[[dict, float], dict]
    policy: Policy = READ
    after: Callable[[dict, dict], None] | None = None
    version: int = 1
    bind_choices: bool = False
    specialize: Callable[[dict], Tool | None] | None = None
    canonical: Callable[[dict], object] | None = None
    progress: Callable[[dict], tuple] | None = None
    # Only explicitly independent, idempotent reads may overlap a different group’s backoff.
    read_group: Callable[[dict], str] | None = None
    # Ask capable providers to serialize a turn with a required exclusive operation.
    serial: bool = False
    # Pure, local invalidation only. A refused mixed batch must not leave an older choice active.
    on_split: Callable[[], None] | None = None
    authority: str = ""

    def resolve(self, args):
        """Bind a trusted, argument-specific implementation before accounting or dispatch."""
        variant = self.specialize(args) if self.specialize else None
        if variant and variant.name != self.name:
            raise Rejected("invalid_skill")
        return replace(variant, authority=self.authority) if variant and self.authority else variant or self

    def signature(self, args):
        return digest(self.name, self.canonical(args) if self.canonical else args)

    @property
    def name(self) -> str:
        return self.spec["function"]["name"]

    @property
    def binding(self) -> str:
        return digest(self.name, self.version, vars(self.policy), self.bind_choices, self.authority)

    def offered(self, args):
        """A batch may only refer to the choices already shown when that batch was requested."""
        if not self.bind_choices:
            return True
        return self.matches_offer(args)

    def matches_offer(self, args):
        parameters = self.spec["function"]["parameters"]
        fields = parameters["properties"]
        return args.keys() >= set(parameters["required"]) and all(
            k in fields and ("enum" not in fields[k] or v in fields[k]["enum"]) for k, v in args.items()
        )


@dataclass(frozen=True)
class State:
    """Only task-local, JSON-safe observations and proposals belong here."""

    key: str
    dump: Callable[[], dict]
    restore: Callable[[dict], None]
    synchronize: Callable[[tuple], None] | None = None


class Toolset:
    """Bind already authorized services. No permissions or business handlers are stored here."""

    def __init__(self, offers: Iterable[Callable[[tuple], Iterable[Tool]]], *, states: Iterable[State] = (), authority="", refusal=None):
        self.refusal = refusal
        self.authority = authority
        self._offers = tuple(offers)
        self._states = {}
        for part in states:
            if not part.key or part.key in self._states:
                raise ValueError("duplicate_state")
            self._states[part.key] = part

    def current(self, observations=()) -> dict[str, Tool]:
        result = {}
        for offer in self._offers:
            for tool in offer(tuple(observations)):
                if not tool.name or tool.name in result:
                    raise Rejected("ambiguous_catalog")
                result[tool.name] = replace(tool, authority=digest(self.authority, tool.authority)) if self.authority else tool
        return result

    def synchronize(self, observations):
        for part in self._states.values():
            if part.synchronize:
                part.synchronize(tuple(observations))

    def snapshot(self):
        return {key: part.dump() for key, part in self._states.items()}

    def restore(self, state):
        if state.keys() != self._states.keys():
            raise Rejected("service_unavailable")
        for key, part in self._states.items():
            part.restore(state[key])
