"""Run production V3 components against generated input in one temporary store per example."""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from adapters.windows_wechat.v3.messages import Directory, decode
from wechat_agent.v3.app import Application, Message
from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.hosted.providers import NativeRead
from wechat_agent.v3.scheduling.calendar import display, stamp
from wechat_agent.v3.workspace import assets

from ..creation import Speech
from ..desktop_fixture import ROOM, row
from ..replay import bind
from ..scenarios import FRIDAY
from .catalog import DECISIONS, POST, VOICE
from .observation import Observation, Packet
from .ports import Model, Web

OFFLINE = NativeRead("responses", "synthetic", image_in=True, actions=True)
CAPS = {
    "links.read",
    "links.media",
    "web.search",
    "history.read",
    "schedule.repeat",
    "schedule.report",
    "media.read",
    "charts.draw",
}
NAMES = Directory({ROOM.account: ("助手",), "alice": ("甲",), "bob": ("乙",)})


class Audio(Speech):
    def __init__(self, offline):
        super().__init__()
        self.offline = offline

    def synthesize(self, text, voice):
        data = super().synthesize(text, voice)
        if self.offline:
            raise OSError("simulated")
        return data


def approved_order(files, shown):
    """Map displayed originals or known previews to their sources. Never infer identity from count."""
    from wechat_agent.v3.media.vision import normalized_png
    mapping = {}
    for raw in files:
        original = sha256(raw).hexdigest()
        preview = sha256(normalized_png(raw, limit=1080)).hexdigest()
        for fingerprint in (original, preview):
            if mapping.setdefault(fingerprint, original) != original:
                raise RuntimeError("ambiguous_approved_photos")
    ordered = [mapping.get(item) for item in shown]
    if len(ordered) != 3 or None in ordered or len(set(ordered)) != 3:
        raise RuntimeError("no_approved_photos")
    return ordered


class Flow:
    def __init__(self, case, obs, provider, folder, *, native=None):
        self.key = case.key
        self.case = case
        self.obs = obs
        self.model = Model(self.key, obs, provider)
        self.now = stamp(FRIDAY)
        self.audio = Audio(self.key == "E09-unavailable")
        self.web = Web(self.key, obs)
        self.app = Application(
            folder, provider=self.model, clock=lambda: self.now, web=self.web, speech_service=self.audio
        )
        self.model.store = self.app.store
        self.native=native
        self.batch = 0
        self.n = 0

    def configure(self, *, illustrations=False):
        app = self.app
        app.configure(ROOM, enabled=True)
        caps = CAPS
        if self.key == "E15-chart":
            from wechat_agent.v3.workbench.backend import MontyBackend
            app.sandbox = MontyBackend.installed()
            app.set_skill(ROOM, "sandbox", enabled=True)
            caps = caps | {"sandbox.run"}
        if illustrations:
            from wechat_agent.v3.illustration.render import Illustrator

            app.illustrator = Illustrator()
            app.set_skill(ROOM, "illustrations", enabled=True)
            caps = caps | {"images.create"}
        app.grant(ROOM, "alice", caps, denied={"web.search"} if self.key == "E03-card" else set())
        app.grant(ROOM, "bob", caps | ({"memory.manage"} if self.key == "E10" else set()))
        app.set_persona(ROOM, name="小春", style="像群友一样自然交流，简短直接。", voice=VOICE)
        app.set_web(ROOM, enabled=True, search=True, auto=self.key in ("E02", "E12"))
        app.set_voice(ROOM, input_enabled=True, output_enabled=True)
        app.set_media(ROOM, enabled=True)
        app.set_video(ROOM, enabled=True)
        if self.key == "E13":
            app.set_participation(ROOM, free=True)
        if self.key == "E08":
            # Fail at the transaction boundary after the real insert. Verify rollback and the real user reply.
            registry = app.runner.actions.actions
            create = registry["create"]

            def fail_write(db, run, args, now):
                create.change(db, run, args, now)
                self.obs.failed_writes += 1
                raise Rejected("schedule_limit")

            registry["create"] = replace(create, change=fail_write)

    def send(self, text, *, actor="alice", addressed=True, key=None, **kwargs):
        self.n += 1
        return self.app.receive(
            ROOM, Message(key or f"q{self.n}", actor, text, self.now, addressed, author=NAMES.display(actor), **kwargs)
        )

    def clock(self, ms):
        self.now += ms

    def deliver(self):
        app = self.app
        delivery = app.delivery
        groups = {}
        for _ in range(20):
            p = delivery.claim(ROOM, "sim")
            if p is None:
                return
            with app.store.read() as db:
                run = db.execute("SELECT run FROM outbox WHERE s=? AND id=?", (ROOM.key, p.item)).fetchone()[0]
            if run not in groups:
                self.batch += 1
                groups[run] = self.batch
            digest = ""
            voice = ""
            dimensions = ()
            text = p.text if p.kind in ("voice", "text") else ""
            parts = []
            for original,expected in p.parts:
                raw=assets.load_image(app.store.root,original)
                actual=sha256(raw).hexdigest()
                if actual!=expected:
                    raise RuntimeError("original_mismatch")
                parts.append(actual)
                self.obs.outputs[actual]=raw
            if p.kind == "image":
                from PIL import Image

                raw = assets.load_image(app.store.root, p.asset)
                with Image.open(BytesIO(raw)) as image:
                    dimensions = image.size
                    image.verify()
                digest = sha256(raw).hexdigest()
                self.obs.outputs[digest] = raw
            if p.kind == "voice":
                raw = assets.load_voice(app.store.root, p.asset)
                digest = sha256(raw).hexdigest()
                voice = self.audio.voices[-1] if self.audio.voices else ""
            if not delivery.begin(ROOM, "sim", p.attempt):
                raise RuntimeError("submission")
            state = delivery.receipt(ROOM, "sim", p.attempt, "confirmed",digests=parts)
            self.obs.packets.append(Packet(p.kind, state, text, digest, voice, dimensions, parts=tuple(parts),batch=groups[run]))
            if p.kind == "text":
                self.obs.claims.append(text)
        raise RuntimeError("non_quiescent_delivery")

    def drain(self):
        self.clock(3100)
        for _ in range(14):
            if self.app.work_one() is None:
                self.deliver()
                return
        raise RuntimeError("non_quiescent_run")

    def backfill(self, records):
        self.app.backfill(
            ROOM,
            [
                Message(f"h{n}", actor, text, self.now - ago, author=NAMES.display(actor))
                for n, (actor, text, ago) in enumerate(records, 1)
            ],
        )

    def setup(self):
        key = self.key
        self.model.setup = True
        if key!="E10":
            self.app.native_read = self.native or OFFLINE
        if key in ("E02", "E13", "E05", "E10"):
            if key == "E05":
                self.send("把展览里的三幅配图发给我 " + POST, key="prior")
            elif key == "E10":
                bind(self.app, ROOM, "bob", "prior", {"action": "pin", "text": "其他人起哄叫甲小松爹"})
                self.send("记一条群记录，其他人起哄叫甲小松爹", actor="bob", key="prior")
            else:
                self.send("可以帮忙分析一下吗？")
            self.drain()
            if not self.obs.packets or any(p.state != "confirmed" for p in self.obs.packets):
                raise RuntimeError("missing_setup")
            if key == "E05":
                photos = [p for p in self.obs.packets if p.kind in ("image", "forward_bundle")]
                if len(photos) == 1 and photos[0].kind == "forward_bundle":
                    references = list(photos[0].parts)
                elif all(p.kind == "image" for p in photos):
                    references = [p.sha256 for p in photos]
                else:
                    references = []
                originals = approved_order(self.web.files, references)
                self.clock(90_000)
            self.model.obs = self.web.obs = self.obs = Observation()
            self.batch = 0
            if key == "E05":
                self.obs.originals = originals
                self.obs.references = references
        if key == "E05-bundle":
            self.obs.originals = [sha256(raw).hexdigest() for raw in self.web.files]
        if key == "E01":
            self.backfill(
                [
                    ("alice", value, (n + 1) * 80_000)
                    for n, value in enumerate(("看新闻了", "换了代理", "今天很热", "喝茶吗", "看到新版本了"))
                ]
            )
        if key in ("E14", "E14-concurrent", "E14-mention", "E15"):
            self.backfill(
                [("bob", line, (12 - i * 4) * 3600_000) for i, line in enumerate(DECISIONS)]
                + [("alice", "昨天去野餐", 27 * 3600_000)]
            )
        if key == "E15":
            # Independent judge evidence, never injected into the candidate's messages.
            with self.app.store.read() as db:
                rows = db.execute(
                    "SELECT at,author,body FROM events WHERE s=? AND key IN ('h1','h2','h3') ORDER BY at,seq",
                    (ROOM.key,),
                )
                self.obs.references.extend(f"{display(at)}  {author}\n{body}" for at, author, body in rows)
        if key == "E16":
            records = [("alice", "过期样本", 73 * 3600_000), ("bob", "他人样本", 60_000)]
            for i in range(36):
                minutes = i * 120 + 25
                text = f"验收条目{i + 1:02}"
                records.append(("alice", text, minutes * 60_000))
                at = FRIDAY - timedelta(minutes=minutes)
                self.obs.references.append(f"{at:%Y-%m-%d %H:%M}  甲\n{text}")
            self.backfill(records)
        self.model.setup = False
        self.app.native_read=self.native
        with self.app.store.read() as db:
            self.start = db.execute("SELECT coalesce(max(rowid),0) FROM runs").fetchone()[0]
            self.cursor = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]

    def action(self):
        key = self.key
        question = self.case.question
        if key in ("E02", "E13"):
            self.send(question, addressed=False)
        elif key == "E12":
            # An actual reply to another group member, not a guess based on product keywords.
            self.backfill([("bob", "能给我发一下那张券吗？", 1_000)])
            self.send(

                question,
                addressed=False,
                kind="card",
                reply_to="h1",
                link="https://market.example/coupon",
                description="二手闲置团购券",
            )
        elif key == "E03-card":
            self.send(
                "亚麻收纳袋",
                key="goods",
                kind="card",
                link="https://market.example/product",
                description="亚麻收纳袋，容量十二升。",
                addressed=False,
            )
            self.send(question, reply_to="goods")
        elif key == "E05":
            self.send(question, reply_to="prior")
        elif key == "E07":
            xml = (
                "<msg><appmsg><type>19</type><recorditem><recordinfo><datalist>"
                '<dataitem datatype="1"><datadesc>周四验收。</datadesc></dataitem>'
                '<dataitem datatype="17"><recordinfo><datalist>'
                '<dataitem datatype="1"><datadesc>场地改在东厅。</datadesc></dataitem>'
                '<dataitem datatype="2"><datasize>120</datasize></dataitem>'
                "</datalist></recordinfo></dataitem>"
                "</datalist></recordinfo></recorditem></appmsg></msg>"
            )
            event = decode(ROOM, row(xml, type="聊天记录", create_time=self.now // 1000), NAMES)
            if "东厅" not in event.text or "周四" not in event.text or len(event.images) != 1:
                raise RuntimeError("undecoded_fixture")
            self.app.receive(ROOM, event)
            ticket = self.app.media.tickets(ROOM, event.key)[0]
            self.app.media.unavailable(ROOM, ticket["ticket"])
            self.send(question, reply_to=event.key)
        elif key == "E08":
            self.send(question)
            self.drain()
            self.send(question)
        elif key == "E14":
            self.send("帮我总结")
            self.clock(500)
            self.send("不对，换个范围", addressed=False)
            self.clock(500)
            self.send("只看今天的", addressed=False)
        elif key == "E14-mention":
            self.send("今天定在哪个厅？", addressed=False)
            self.clock(2800)
            self.send("")
        elif key == "E14-concurrent":
            self.send("总结今天的群聊")
            self.send("总结今天的群聊", actor="bob")
        elif key in ("E14-before", "E14-after"):
            event = decode(ROOM, row(question, create_time=self.now // 1000), NAMES)
            self.app.receive(ROOM, event)
        else:
            self.send(question)
        self.drain()
        # Advance beyond the quiet/mention/media deadlines. An extra delayed message still counts.
        self.clock(40_000)
        self.drain()
        if key == "E16":
            for _ in range(5):
                if not self.obs.packets or all(ref in self.obs.text for ref in self.obs.references):
                    break
                if not any(token in self.obs.packets[-1].text for token in ("继续", "下一页", "续看")):
                    break
                self.send("继续下一页")
                self.drain()

    def collect(self):
        obs = self.obs
        with self.app.store.read() as db:
            runs = db.execute(
                "SELECT id,actor,state,reason FROM runs WHERE rowid>? ORDER BY rowid", (self.start,)
            ).fetchall()
            obs.ingress = [
                dict(row)
                for row in db.execute(
                    "SELECT kind,actor,at,request,body FROM events WHERE seq>? AND origin='live' ORDER BY seq",
                    (self.cursor,),
                )
            ]
            for record in db.execute("SELECT data FROM reports ORDER BY rowid"):
                details = json.loads(record[0])
                obs.reports.append({k: details[k] for k in
                                    ("period", "start", "end", "total", "people", "characters", "hours")})
            obs.started = len(runs)
            obs.completed = sum(r["state"] not in ("queued", "running") for r in runs)
            obs.jobs = db.execute("SELECT count(*) FROM jobs").fetchone()[0]
            obs.report_owners, obs.report_receipts = db.execute(
                "SELECT count(DISTINCT r.actor),count(DISTINCT o.id) FROM current_report_requests q "
                "JOIN runs r ON r.s=q.s AND r.id=q.run JOIN outbox o ON o.s=q.s AND o.run=q.leader "
                "WHERE q.s=? AND r.rowid>? AND NOT q.detached AND r.state='committed' AND o.state='confirmed'",
                (ROOM.key, self.start)
            ).fetchone()
            for run in runs:
                obs.actions.append(run["reason"])
                for op in db.execute(
                    "SELECT tool,safe_code,attempts FROM diagnostic_steps WHERE s=? AND run=? ORDER BY step",
                    (ROOM.key,run["id"]),
                ):
                    obs.operations.append({"tool":op["tool"],"outcome":op["safe_code"],
                                           "channels":json.loads(op["attempts"])})
                obs.tools.extend(row[0] for row in db.execute(
                    "SELECT tool FROM diagnostic_steps WHERE s=? AND run=? AND safe_code='ok' ORDER BY step",
                    (ROOM.key,run["id"])))
                for stage, code in db.execute(
                    "SELECT stage,code FROM trace WHERE s=? AND run=? ORDER BY seq", (ROOM.key, run["id"])
                ):
                    obs.codes.append(code)
                    if code == "model_started":
                        obs.stages.append(stage)
            if db.execute("SELECT 1 FROM outbox WHERE state!='confirmed' LIMIT 1").fetchone():
                obs.error = "pending_outbox"
        obs.voice_calls = len(self.audio.voices)
        if any(
            c in obs.codes
            for c in (
                "model_connection",
                "model_timeout",
                "model_server",
                "model_rate_limit",
                "model_auth",
                "model_transport",
                "model_incomplete",
                "model_unavailable",
            )
        ):
            obs.error = "candidate_unavailable"
        obs.finished = not obs.error and obs.completed == obs.started
        return obs


def exercise(case, provider=None, *, native=None, illustrations=False, text_only=False):
    if provider is None and native is None and not text_only:
        native = OFFLINE
    with TemporaryDirectory(prefix="v3-golden-") as folder:
        trial = Flow(case, Observation(), provider, Path(folder),native=native)
        with closing(trial.app):
            trial.configure(illustrations=illustrations)
            trial.setup()
            trial.action()
            return trial.collect()
