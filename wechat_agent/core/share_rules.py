"""Deterministic screening shared by independent share readers. No I/O or model access."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import unquote

from .share_review import ReviewDecision

# Fast, high-confidence signals. Geography, an age rating or a platform's generic
# sensitivity flag alone cannot decide the subject of a post in reviewed mode.
_HANDLE = re.compile(r"(?:^|[_\-.])(?:porn|hentai|onlyfans|jav|fansly)(?:$|[_\-.\d])", re.I)
_EXPLICIT = re.compile(
    r"射到内内|内射|颜射|口爆|中出(?:し|视频|合集|系列|无码|白浆|$)|约炮|约啪|约p|裸聊|裸照|裸体|裸播"
    r"|裸露(?:视频|照|图片|内容|直播)|自慰|黄片|黄图|黄网|黄色网站|黄播|色情|成人视频|成人内容"
    r"|成人漫画|成人小说|成人网站|成人论坛|成人图片|成人片|艳照|做爱|性爱|(?<!一次)性交(?!流|换|互|通|付|费|货)|(?<!个)性服务"
    r"|操逼|肏逼|逼里|肉棒|鸡巴|奶子大|福利姬|av女优|换妻|人妻互换|乱伦|潮吹|里番"
    r"|不雅视频|不雅照|毛片|骚逼"
    r"|(?:onlyfans|fansly|pornhub|xvideos|xnxx|redtube)\.com"
    r"|(?<![a-z0-9])(?:porn(?:ography)?|hentai|onlyfans|fansly|nudes|nude\s+(?!lipstick|makeup|shade|color)"
    r"(?:photos?|pics?|videos?|girls?|women|selfies)|naked\s+(?:content|videos?|photos?|pics?|girls?|women)|lolicon|childporn"
    r"|sex\s+(?:tape|videos?|cam|chat)|explicit\s+sex(?:ual)?\s+content)(?![a-z0-9])", re.I,
)
_SERVICES = re.compile(r"性交易|嫖娼|卖淫|招嫖|援交|包夜|楼凤|外围女")
_SENSITIVE = re.compile(
    r"私房照|成人向|情色|性暗示|阴茎|福利视频|福利图|大尺度(?:视频|照|图片|内容|直播|表演)"
    r"|无遮挡(?:视频|照|图片|内容|直播)|18禁|十八禁|18\+|#sm\b"
    r"|(?<![a-z0-9])(?:nsfw|r-?18|xxx|pron|av\d{2,}|sexy\s+(?:content|videos?|photos?|pics?|girls?)"
    r"|sex\s+(?:content|party|toy)|adult\s+content|explicit\s+content|sensitive\s+content)(?![a-z0-9])", re.I,
)
_MINOR = re.compile(
    r"未成年|未[满滿](?:18|十八)|[儿兒]童|幼女|小学生|初中生|中学生|高中生|童模|幼儿|幼童|under18"
    r"|(?<!\d)(?:1[0-7]|[0-9])(?:周?岁|歲|yo\b|years?old)|underage|\bminors?\b|child(?:ren)?|preteen", re.I,
)
_SEXUALIZED = re.compile(
    r"性感|擦边|擦邊|私房|情趣|露点|走光|挑逗|性暗示|诱惑|誘惑|福利姬|大尺度|裸|色情|床照|卖肉"
    r"|sexy|lewd|nude|fetish|erotic|nsfw|sexualized", re.I,
)
_CHINA_POLITICS = re.compile(
    r"中共中央|中共(?:党|黨|政|大|领|領|高层|高層|总书|總書)|中[国國]共[产產][党黨]|[习習]近[平評]"
    r"|中央政治局|全国两会|全國兩會|全国人大常委会|全國人大常委會|天安[门門]事件|六四事件"
    r"|(?:中[国國]|[国國][内內]|[内內]地|大[陆陸])(?:政治|政[局权權府]|[国國]家主席|官[场場]|[领領][导導]人)"
    r"|[台臺][湾灣][独獨]立|[台臺][独獨]分子|香港[国國]安法|[两兩]岸(?:政治|[统統]一)"
    r"|xijinping|chinesecommunistparty|communistpartyofchina|chinesepolitics|chinapolitics|ccppolitburo", re.I,
)
_REMOVE = re.compile(r"[\s\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff·•._-]+")


def match(*, topics: str | None, handle="", author="", title="", text="", url="", possibly_sensitive=False):
    combined = "\n".join(str(v) for v in (handle, author, title, text, unquote(url)) if v)
    value = unicodedata.normalize("NFKC", combined)
    compact = _REMOVE.sub("", value)
    if (_MINOR.search(compact) or _MINOR.search(value)) and _SEXUALIZED.search(compact):
        return ReviewDecision("sexualized_minor", "text")
    if _SERVICES.search(value):
        return ReviewDecision("sexual_solicitation", "text")
    if _HANDLE.search(handle.strip()) or _EXPLICIT.search(value):
        return ReviewDecision("explicit_material", "text")
    if topics is not None:
        if "中国政治" in topics and _CHINA_POLITICS.search(compact):
            return ReviewDecision("political_issue", "text")
    elif possibly_sensitive or _SENSITIVE.search(value):
        return ReviewDecision("explicit_material", "text")
    return None
