"""Only facts observed at a synthetic boundary. Never accept model claims as receipts."""

from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class Packet:
    kind: str
    state: str
    text: str = ""
    sha256: str = ""
    voice: str = ""
    dimensions: tuple[int, int] = ()
    parts: tuple[str, ...] = ()
    batch: int = 1


@dataclass(frozen=True)
class Attempt:
    tool: str
    query: str
    result: str
    can_retry: bool = False


@dataclass
class Observation:
    ingress: list[dict] = field(default_factory=list)
    reports: list[dict] = field(default_factory=list)
    packets: list[Packet] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    materials: list[dict] = field(default_factory=list)
    operations: list[dict] = field(default_factory=list)
    stages: list[str] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)
    claims: list[str] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    originals: list[str] = field(default_factory=list)
    outputs: dict[str, bytes] = field(default_factory=dict, repr=False)
    started: int = 0
    completed: int = 0
    jobs: int = 0
    failed_writes: int = 0
    report_owners: int | None = None
    report_receipts: int | None = None
    downloads: int = 0
    voice_calls: int = 0
    finished: bool = False
    error: str = ""

    @property
    def text(self):
        return "\n".join(p.text for p in self.packets if p.kind in ("text", "voice") and p.state == "confirmed")

    def evidence(self):
        return {
            key: [asdict(i) for i in value] if key in ("packets", "attempts") else value
            for key, value in vars(self).items()
            if key != "outputs"
        }
