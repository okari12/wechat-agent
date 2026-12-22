"""Optional, offline yt-dlp parser. Operates on delivered HTML only, never downloads a page or a stream."""

from __future__ import annotations

import json
import sys
from urllib.parse import urlsplit


def _deny_network(event, _args):
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn", "os.fork", "os.system")):
        raise PermissionError("offline_parser")


def extract(url, html):
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.generic import GenericIE

    class Offline(YoutubeDL):
        def urlopen(self, *args, **kwargs):
            raise PermissionError("offline_parser")

    options = {"cachedir": False, "quiet": True, "no_warnings": True, "noprogress": True,
               "skip_download": True, "enable_file_urls": False, "js_runtimes": {}, "plugin_dirs": []}
    with Offline(options, auto_init=False) as client:
        # Deliberately do not call extract_info or follow playlists, manifests or other extractors.
        entries = GenericIE(client)._extract_embeds(url, html, info_dict={"id": "page", "title": "page"})
        for item in entries or ():
            if item.get("has_drm") or item.get("_type") in ("playlist", "url_transparent"):
                continue
            for fmt in item.get("formats") or [item]:
                src = fmt.get("url", "")
                if (isinstance(src, str) and 0 < len(src) <= 2048 and not fmt.get("has_drm")
                        and not fmt.get("fragments") and urlsplit(src).scheme == "https"
                        and urlsplit(src).path.lower().endswith(".mp4")):
                    yield src


def main():
    import resource
    from itertools import islice

    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))
    sys.addaudithook(_deny_network)
    url = sys.stdin.buffer.readline(4096).decode("utf-8").strip()
    html = sys.stdin.buffer.read(2 << 20).decode("utf-8", errors="replace")
    try:
        return list(islice(extract(url, html), 5))
    except Exception:  # noqa: BLE001 - Optional parser failures must never echo the page.
        return []


if __name__ == "__main__":
    print(json.dumps(main()))
