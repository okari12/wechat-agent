"""Only the author's explicit, current, standalone image brief may leave the host."""

from __future__ import annotations

import re
import unicodedata

from ..context.excerpts import clean
from ..contracts import Rejected
from ..policy.egress import SENSITIVE
from ..web import screening as share_review
from ..workspace.derived import deliverable

_PREFIX = r"(?:请|帮我|给我|请帮我|麻烦|麻烦帮我)?\s*"
_PAID = re.compile(
    _PREFIX + r"(?:(?:使用|用)付费生图|(?:我)?(?:确认|同意)付费(?:生图)?[，,:：]?\s*(?:请|帮我)?)"
    r"\s*(?:生成|画|绘制|制作|创作)(?:一张|一幅)\s*(.+?)\s*[。！!]?"
)
# Check the actual outbound payload on all routes. Pricing and the scope of a
# purchase matter only on a metered route, not when illustrating e.g. a tutorial.
_RESTRICTED = re.compile(
    r"群聊截图|聊天记录|我的(?:电话|地址|证件|密码|账号)|裸|色情|露点|私密|全身无衣|未着寸缕|"
    r"\b(?:naked|nude|nudity|undressed|nsfw)\b", re.IGNORECASE,
)
_PURCHASE = re.compile(
    r"如果|要是|除非|等我|先别|不要(?:发|画|生成|调用|扣)|不许|取消|暂时|确认|"
    r"元钱|价格|付费|免费|收费|计费|扣款|扣费|费用|额度|预算|报价|多少钱|"
    r"上传|转发|发给|引用|上图|原图|改图|刚才|这张|搜索|访问|读取|附件|"
    r"另外|顺便|再(?:画|来|生成)|多张|[一二三四五六七八九十两\d]+[张幅]|"
    r"\b(?:if|unless|wait|confirm|free|pay|charge|cost|budget)\b", re.IGNORECASE,
)


def brief(run, event, *, paid):
    if (
        not run["request_key"].startswith("event:")
        or run["revision"] != 1
        or any(event.get(k) for k in ("binding", "reply_to", "record", "parts", "corrected", "projected"))
    ):
        return None
    text = event["body"].strip()
    if paid and (len(text) > 400 or not text.isprintable()):
        return None
    # The paid path requires an explicit one-image cost mandate. Included service
    # validates the chosen excerpt again before dispatch, without predicting intent.
    if paid:
        order = _PAID.fullmatch(text)
        if not order:
            raise Rejected("policy_denied")
        text = order[1].strip()
        return checked(text, paid)
    # Included billing uses the model's excerpt. Validate the actual payload again in create().
    return text


def checked(prompt, paid=False):
    normalized = unicodedata.normalize("NFKC", prompt)
    if (
        not 2 <= len(prompt) <= 320
        or not deliverable(prompt)
        or not normalized.isprintable() or "[已隐藏]" in normalized
        or clean(normalized, None) != normalized
        or SENSITIVE.search(normalized)
        or _RESTRICTED.search("".join(normalized.split()))
        or paid and _PURCHASE.search("".join(normalized.split()))
        or share_review.denies(prompt)
    ):
        if paid:
            raise Rejected("policy_denied")
        return None
    return prompt
