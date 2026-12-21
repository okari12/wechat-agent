"""Transcription is material. Only a verified direct utterance becomes the user's request."""

from __future__ import annotations

from ..context import conversation
from ..contracts import Rejected
from ..intake import interrupts
from ..persistence.runtime import (
    Deferred,
    check_lease,
    finish_run,
    inputs,
    read_deadline,
)
from ..reporting.reports import clean
from . import voice


def _take(turn, run, *, quote):
    s, rid = run["s"], run["id"]
    with turn.store.write() as db:
        now = turn.clock()
        check_lease(db, run, now)
        if not voice.enabled(db, s, "input") or not voice.available(turn.speech, "input"):
            raise Rejected("voice_unavailable")
        if quote:
            event = voice.quoted(db, run, inputs(db, run)[-1]["reply_to"])
            if not event:
                raise Rejected("voice_reference")
            voice.request(db, s, rid, event, "quote", now)
        row = db.execute(
            "SELECT v.*,a.until_ms,a.mode,e.actor,e.kind,e.request,e.origin FROM voice_requests a "
            "JOIN voice_sources v ON a.s=v.s AND a.event=v.event "
            "JOIN events e ON e.s=a.s AND e.key=a.event WHERE a.s=? AND a.run=? AND NOT e.excluded",
            (s, rid),
        ).fetchone()
        if not row or quote and (row["event"] != event or row["mode"] != "quote"):
            raise Rejected("voice_unavailable")
        if not quote:
            direct = run["request_key"].startswith("voice:")
            if (
                row["mode"] != ("direct" if direct else "ambient")
                or row["event"] != run["event"]
                or row["actor"] != run["actor"]
                or row["kind"] != "voice"
                or row["origin"] != "live"
                or bool(row["request"]) != direct
            ):
                raise Rejected("voice_unavailable")
        if row["state"] == "done":
            return row
        if row["state"] == "ready" and now < row["expires"] and row["wav"]:
            voice.reserve(db, run, "asr", now)
            db.execute(
                "UPDATE voice_sources SET state='processing',wav=NULL WHERE s=? AND event=?",
                (s, row["event"]),
            )
            return row
        until = min(row["expires"], row["until_ms"], run["deadline"] - 1000)
        if row["state"] not in ("pending", "processing") or now >= until:
            raise Rejected("voice_unavailable")
        db.execute("UPDATE runs SET ready=? WHERE s=? AND id=?", (until, s, rid))
        finish_run(db, run, "queued", "waiting_voice", now)
    raise Deferred()


def transcript(turn, run, *, quote=False):
    source = _take(turn, run, quote=quote)
    if source["state"] == "done":
        return source["transcript"]
    try:
        text = clean(turn.speech.transcribe(source["wav"]), 2001)
        # A trailing restriction must not be clipped off a request or its cached transcript.
        if len(text) > 2000:
            text = ""
    except Exception:  # noqa: BLE001 - adapters can fail with provider-specific errors
        text = ""
    s, event = run["s"], source["event"]
    with turn.store.write() as db:
        now = turn.clock()
        voice.complete(db, run, "asr", "finished" if text else "failed", now)
        try:
            check_lease(db, run, now)
        except Rejected:
            text = ""
        db.execute(
            "UPDATE voice_sources SET state=?,transcript=? WHERE s=? AND event=? AND ticket=? AND state='processing'",
            ("done" if text else "failed", text, s, event, source["ticket"]),
        )
        voice.wake(db, s, event, now)
    if not text:
        raise Rejected("voice_unavailable")
    return text


def prime(turn, run):
    transcript(turn, run)
    if run["request_key"].startswith("ambient:"):
        with turn.store.write() as db:
            now = turn.clock()
            check_lease(db, run, now)
            finish_run(db, run, "silent", "transcribed", now)
        return True
    interrupts.check(turn, run)
    return False


def prepare_direct(turn, run, text):
    """Only direct, short conversational replies may inherit the room speech preference."""
    if not run["request_key"].startswith("voice:") or len(text) > 120 or run["revision"] != 1:
        return text, ""
    return reply(turn, run, text=text)


def reply(turn, run, *, text):
    from ..workspace.assets import render_voice

    with turn.store.read() as db:
        check_lease(db, run, turn.clock())
        enabled = voice.enabled(db, run["s"], "output")
        role = conversation.persona(db, run["s"])
        config = voice.settings(db, run["s"])
    if not enabled:
        return text, ""
    fallback = "语音暂不可用，先发文字。\n" + text
    if not voice.available(turn.speech, "output") or len(text) > 120:
        return fallback, ""
    with turn.store.write() as db:
        now = turn.clock()
        check_lease(db, run, now)
        if run.get("read") and now + 3000 >= read_deadline(run):
            return fallback, ""
        try:
            voice.reserve(db, run, "tts", now)
        except Rejected as exc:
            if str(exc) not in ("speech_limit", "speech_uncertain"):
                raise
            return fallback, ""
    try:
        data = turn.speech.synthesize(text, voice=role["voice"] or "longanyang")
        asset = render_voice(turn.store.root, data, config["max_duration"])
    except Exception:  # noqa: BLE001 - preserve the approved text on synthesis failure
        asset = ""
    with turn.store.write() as db:
        voice.complete(db, run, "tts", "finished" if asset else "failed", turn.clock())
    return (text, asset) if asset else (fallback, "")
