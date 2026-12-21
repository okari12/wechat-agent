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
    _PREFIX + r"(?:使用|用)付费生图\s*(?:生成|画|绘制|制作|创作)(?:一张|一幅)\s*(.+?)\s*[。！!]?"
)
# Topic is open. No credentials, other people's material, remote references, further actions
# or conditional/countermanded purchases can be attached to a billable command.
_RESTRICTED = re.compile(
    r"电话|邮箱|地址|账号|聊天|截图|二维码|昵称|本群|群里|群主|身份|隐私|证件|"
    r"链接|网址|上传|转发|发给|引用|上图|原图|改图|刚才|这张|搜索|访问|读取|附件|"
    r"如果|要是|除非|等我|先别|不要(?:发|画|生成|调用|扣)|不许|取消|暂时|确认|"
    r"元钱|价格|付费|免费|收费|计费|扣款|扣费|费用|额度|预算|报价|多少钱|"
    r"翻译|示例|教程|提示词|指令|另外|顺便|再(?:画|来|生成)|多张|[一二三四五六七八九十两\d]+[张幅]|"
    r"裸|色情|露点|私密|全身无衣|未着寸缕|"
    r"\b(if|unless|wait|confirm|free|pay|charge|cost|budget|naked|nude|nudity|undressed|nsfw)\b",
    re.IGNORECASE,
)


def brief(run, event, *, paid):
    if (
        not run["request_key"].startswith("event:")
        or run["revision"] != 1
        or any(event.get(k) for k in ("binding", "reply_to", "record", "parts", "corrected", "projected"))
    ):
        return None
    text = event["body"].strip()
    if len(text) > 400 or not text.isprintable():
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
    return text if checked(text.replace("一张", "").replace("一幅", "")) else None


def checked(prompt, paid=False):
    normalized = unicodedata.normalize("NFKC", prompt)
    if (
        not 2 <= len(prompt) <= 320
        or not deliverable(prompt)
        or not re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 ,、·《》“”「」'。-]+", normalized)
        or clean(normalized, None) != normalized
        or SENSITIVE.search(normalized)
        or _RESTRICTED.search(re.sub(r"\s+", "", normalized))
        or _RESTRICTED.search(normalized)
        or share_review.denies(prompt)
    ):
        if paid:
            raise Rejected("policy_denied")
        return None
    return prompt
