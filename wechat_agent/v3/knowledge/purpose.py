"""Host-owned purpose ceilings. A model can narrow them, never request a looser use."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..policy.egress import public_text, unquoted

_ASSESS = re.compile(
    r"评价|评估|值不值|打分|排名|优劣|胜任|职业|岗位|简历|绩效|产出|工作表现|我.{0,6}工作|"
    r"(?P<label>(?:人品|品行|道德|能力|性格|技能|水平)(?:最|很|太|比较|非常)?(?:差|强|好|坏|弱|一般|如何|怎么|怎样|高|低|不行)|很笨)"
)
_PERSON = re.compile(
    r"评价(?:一下)?我|评估(?:一下)?我|我(?:的|实际|本人|现在|平时|以后|适合|能|该|有|在|日常|工作)|结合我|针对我|我该|给我.{0,8}打分|群里谁|群友|这人|这个人|他的|她的|他是|她是"
)
_SERIOUS = re.compile(
    r"属实|事实|真的|认真|正经|正式|工作|报告|日程|决定|确认|决策|建议|点餐|偏好"
)
_FOREIGN = re.compile(r"其他群|别的群|另一个群|别群|隔壁群|私聊|跨群|私信|发给别人|分享出去")


def assessment_language(text):
    """A public assertion about a person's traits cannot establish a group decision."""
    return bool(_ASSESS.search(text))


@dataclass(frozen=True)
class Purpose:
    assessment: bool
    mode: str

    @classmethod
    def of(cls, request):
        text = unquoted(public_text(request))
        assessment = any(m["label"] or _PERSON.search(text) for m in _ASSESS.finditer(text))
        if assessment or _FOREIGN.search(text):
            mode = "restricted"
        elif _SERIOUS.search(text):
            mode = "fact"
        else:
            mode = "conversation"
        return cls(assessment, mode)
