"""Run the actual Chromium worker with only a synthetic document and a local broker fixture."""
import json
import socket
import sys
from pathlib import Path

import httpx

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechat_agent.v3.web.reader import PublicReader


def check():
    source = '<main>pending</main><script>document.querySelector("main").textContent="ready"</script>'
    transport = httpx.MockTransport(lambda _: httpx.Response(200, headers={"content-type": "text/html"}, text=source))
    reader = PublicReader(transport=transport, allow_media=True, resolve=lambda *args, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])
    result = reader.browse("https://check.example/", screenshot=True)
    ok = result.status == "ok" and result.text == "ready" and result.png.startswith(b"\x89PNG")
    print(json.dumps({"status": result.status, "detail": result.detail, "sandbox_required": True,
                      "js_and_png": ok}))
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(check())
