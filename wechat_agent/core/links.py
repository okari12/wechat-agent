"""Detect link targets identically in routing, follow-up checks and readers."""
import re

URL_RE = re.compile(r"https?://[^\s<>'\"）)】，。！？]+", re.IGNORECASE)


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    for u in URL_RE.findall(text):
        clean = u.rstrip(".,;:!?，。；：！？)）]】")
        if clean and clean not in out:
            out.append(clean)
    return out
