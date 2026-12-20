"""Detect link targets identically in routing, follow-up checks and readers."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ShareCard:
    """Only direct fields from an appmsg. A displayed chat caption is never a source."""
    url: str
    title: str
    description: str

    @classmethod
    def from_fields(cls, url: str, title: str, description: str) -> "ShareCard | None":
        if not url or url.startswith("https://support.weixin.qq.com/") or extract_urls(url) != [url]:
            return None
        return cls(url, title, description if description != title else "")


URL_RE = re.compile(r"https?://[^\s<>'\"）)】，。；！？]+", re.IGNORECASE)


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    for u in URL_RE.findall(text):
        clean = u.rstrip(".,;:!?，。；：！？)）]】")
        if clean and clean not in out:
            out.append(clean)
    return out


def message_urls(text: str, msg_type: str, card: ShareCard | None) -> list[str]:
    """The link of a verified card always takes precedence over URLs in its caption."""
    if msg_type == "card":
        return [card.url] if card else []
    return extract_urls(text)
