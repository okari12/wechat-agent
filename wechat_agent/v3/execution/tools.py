"""A turn-local binding is both the model's offer and its only dispatch route."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Literal

from ..contracts import Rejected, digest
from ..persistence.runtime import NATIVE_LEASE_MS

# Leave time for the external call to record its result before the current lease ends.
SINGLE_SEND_SECONDS = NATIVE_LEASE_MS // 1000 - 5


def choice(description, values):
    return {"type": "string", "enum": list(values), "description": description}


def record(description, fields, required=()):
    return {"type": "object", "description": description, "properties": fields,
            "additionalProperties": False, "required": list(required)}


def schema(name, description, fields, *, optional=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            **({"strict": False} if optional else {}),
            "parameters": {
                "type": "object",
                "properties": fields,
                "additionalProperties": False,
                "required": [k for k in fields if k not in optional],
            },
        },
    }


def normalize(value, spec):
    """Drop unfilled *declared* options. Preserve unknown keys for rejection and explicit array resets."""
    if isinstance(value, list) and "items" in spec:
        return [normalize(v, spec["items"]) for v in value]
    if not isinstance(value, dict) or "properties" not in spec:
        return value
    fields, required = spec["properties"], spec.get("required", ())
    result = {}
    for key, raw in value.items():
        field = fields.get(key)
        if field is None:
            result[key] = raw
            continue
        v = normalize(raw, field)
        if key not in required and (v is None or v == "" or v == [] and field.get("minItems") != 0
                                    or v == {} and "properties" in field):
            continue
        result[key] = v
    return result


_TYPES = {"string": str, "integer": int, "array": list, "object": dict, "boolean": bool}


def _issue(params, args, prefix=""):
    """Check the offered shape without echoing values, arbitrary keys or dynamic choices."""
    fields = params["properties"]
    for key in params.get("required", ()):
        if key not in args or args[key] is None:
            return f"请补充必填字段 {prefix}{key}。"
    if args.keys() - fields.keys():
        return f"{prefix.rstrip('.')}含未声明字段，请仅传本次操作需要的参数。"
    for key, value in args.items():
        rule = fields[key]
        name = prefix + key
        kind = rule.get("type")
        allowed = kind if isinstance(kind, list) else [kind]
        if all(k in _TYPES and type(value) is not _TYPES[k] for k in allowed):
            return f"请检查 {name} 的类型，应为 {'/'.join(allowed)}。"
        if "enum" in rule and value not in rule["enum"]:
            return f"请为 {name} 选择本轮允许的值。"
        if isinstance(value, str) and not rule.get("minLength", 0) <= len(value) <= rule.get("maxLength", len(value)):
            return f"请检查 {name} 的长度。"
        if isinstance(value, list) and not rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", len(value)):
            return f"请检查 {name} 的项数。"
        nested = rule.get("items", rule)
        if "properties" in nested:
            for item in value if isinstance(value, list) else [value]:
                if not isinstance(item, dict):
                    return f"请检查 {name} 的对象结构。"
                if issue := _issue(nested, item, name + "."):
                    return issue
    return ""


def argument_hint(spec, args, field=""):
    params = spec["function"]["parameters"]
    fields = params["properties"]
    if issue := _issue(params, args):
        return issue
    if field in fields:
        return f"请修正 {field}。{fields[field].get('description', '')}"
    return "请核对字段组合并省略无关参数。"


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
    # Eligible to close a run without a subsequent model exchange.
    terminal: bool = False
    # Pure, local invalidation only. No rejected correction can leave an old selection active.
    on_refusal: Callable[[], None] | None = None
    authority: str = ""
    # A host-side estimate, never a parameter supplied by the model.
    intensive: Callable[[dict], bool] | None = None
    # Opt in to bounded lookup recovery. This never grants access to a tool.
    lookup: Literal["local", "public"] | None = None

    def effort(self, args):
        if not self.matches_offer(args):
            return 0
        if self.intensive:
            return 2 if self.intensive(args) else 0
        return int(self.policy.external) * (2 if self.policy.timeout_s > 20 else 1)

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
        return not _issue(self.spec["function"]["parameters"], args)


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
