"""Voice replies, quoted speech, stickers and local image generation."""

from ..context import conversation
from ..contracts import Rejected
from ..execution.submission import Reply
from ..host.skills import Handler, Skill
from ..media import library as media
from ..media import speech, stickers, voice
from ..policy import egress
from ..workspace import derived

SPEAK = Skill("voice_output", "语音回复", ("speak",))


TRANSCRIBE = Skill("voice_input", "语音转写", ("transcribe",))


STICKERS = Skill("stickers", "人设表情", ("stickers", "sticker"))


def _transcribe(app, run, args):
    if set(args) != {"action"}:
        raise Rejected("invalid_arguments")
    return Reply("语音转写\n" + speech.transcript(app, run, quote=True), derived=True)


def _sticker(app, run, args):
    text, asset = stickers.read(app, run, args)
    return Reply(text=text, asset=asset, derived=True)


def speak(app, run, args):
    if set(args) == {"action", "text"} and run.get("read") and app.native_read.actions:
        text, asset = speech.reply(app, run, text=args["text"])
    elif set(args) == {"action"}:
        from ..persistence.runtime import inputs

        with app.store.read() as db:
            request = inputs(db, run)[-1]["body"]
        raw = app.infer(
            run, "answer", "直接回答。只输出适合朗读的简短口语，不要承诺操作。", {"request": request}
        )
        text, asset = speech.reply(app, run, text=conversation.wechat_text(raw))
    else:
        raise Rejected("invalid_arguments")
    return Reply(text, asset, derived=True, kind="voice" if asset else None)


def labels(db, run):
    return list(stickers.collection(db, run["s"]))


TRANSCRIBE_HANDLER = Handler(
    TRANSCRIBE,
    prepare=_transcribe,
    when=lambda db, s: voice.enabled(db, s, "input"),
    examples=("把我引用的这条语音转成文字",),
)


SPEAK_HANDLER = Handler(
    SPEAK,
    prepare=speak,
    enabled_with=("dialogue",),
    when=lambda db, s: voice.enabled(db, s, "output"),
    examples=("用语音和我打个招呼",),
)


STICKERS_HANDLER = Handler(
    STICKERS,
    prepare=_sticker,
    when=media.enabled,
    examples=("你有哪些表情",),
)


ILLUSTRATIONS_HANDLER = Handler(
    Skill("illustrations", "本地插画与通知卡", ("create_image", "render_card")),
    requires=("images.create",),
    native_only=True,
    examples=("画一只捧着咖啡的小狗，上面写“早上好”",),
)


def voice_requested(body):
    """Paid synthesis requires a direct request for spoken output, never a quoted instruction."""
    return (derived.deliverable(body) and not egress.indirect_order(body) and "不要" not in body
            and any(marker in body for marker in ("用语音", "语音回答", "语音回复", "语音说", "语音朗读",
                                                 "条语音", "个语音", "读给我听", "念给我听")))


def voice_spec(schema):
    return schema("voice", "用当前角色的音色回复或朗读，返回语音暂存结果。",
                  {"text": {"type": "string", "minLength": 1, "maxLength": 120, "description": "简短自然的口语，不承诺未执行的操作。"}})


def voice_proposal(body, args):
    text = args.get("text")
    if not voice_requested(body) or set(args) != {"text"} or not isinstance(text, str):
        raise Rejected("missing_authorization")
    if (not 1 <= len(text) <= 120 or not text.isprintable() or conversation.wechat_text(text) != text
            or egress.redact(text) != text or "[已隐藏]" in text or "://" in text
            or any(term in text for term in ("转账", "汇款", "付款码", "验证码"))
    ):
        raise Rejected("invalid_output")
    return {"action": "speak", "text": text}


def sticker_spec(schema, approved):
    return schema("sticker", "选用当前角色的一张已审核表情，返回暂存结果。没有合适的就用文字。",
                  {"label": {"type": "string", "enum": list(approved), "description": "与当前语境相符的候选标签。"}})


def sticker_proposal(db, run, args):
    label = args.get("label")
    if set(args) != {"label"} or not isinstance(label, str) or label not in labels(db, run):
        raise Rejected("sticker_unavailable")
    return {"action": "sticker", "label": label}
