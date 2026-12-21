"""No live pages. Run both public site extractors in a real, network-isolated browser context."""
import os
import time

import pytest

from wechat_agent.tools.public_share import _read_page

from .test_public_reader import POST, PRODUCT


def test_public_reader_dynamic_product_and_post_without_live_traffic():
    runner = pytest.importorskip("playwright.sync_api")
    binary = os.environ.get("WECHAT_V3_CHROMIUM")
    if not binary and not os.environ.get("CONSOLE_BROWSER"):
        pytest.skip("set CONSOLE_BROWSER to the installed browser channel")
    fixtures = {
        PRODUCT: ('<div class="basic-container"><span class="description-container">轻便桌面支架</span>'
                  '<div class="price-container"><span class="price">￥ 58</span>'
                  '<span class="spu-text">已售 10 件</span></div></div>'),
        POST: '<article><div class="wbpro-feed-content">今天发布了新版时钟。</div></article>',
    }
    with runner.sync_playwright() as pw:
        launch = {"executable_path": binary} if binary else {"channel": os.environ["CONSOLE_BROWSER"]}
        app = pw.chromium.launch(**launch, headless=True, chromium_sandbox=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            ctx = app.new_context(offline=True, service_workers="block", accept_downloads=False)
            def fixture(route):
                raw = fixtures.get(route.request.url)
                if raw:
                    return route.fulfill(status=200, content_type="text/html;charset=utf-8", body=raw)
                return route.abort()
            ctx.route("**/*", fixture)
            page = ctx.new_page()
            product = _read_page(page, PRODUCT, True, time.monotonic()+5)
            assert "轻便桌面支架" in product and "￥58" in product and "10 件" in product
            assert _read_page(page, POST, False, time.monotonic()+5) == "今天发布了新版时钟。"
        finally:
            app.close()
