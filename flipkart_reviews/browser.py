"""Attach to YOUR Chrome (started with start_chrome.bat) and read Flipkart review pages.

By default it opens a fresh browser context inside that Chrome, with no Flipkart login.
Your tests showed signed-in and signed-out pages give the same reviews, so no login is used.
"""
from __future__ import annotations

from .core import JS_PAGE


class FlipkartSession:
    def __init__(self, settings):
        self.s = settings
        self._pw = None
        self.ctx = None
        self.page = None
        self._own_ctx = False

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        try:
            browser = self._pw.chromium.connect_over_cdp(self.s.cdp_url)
        except Exception as e:
            self._pw.stop()
            raise RuntimeError("Could not connect to Chrome at " + self.s.cdp_url +
                               ". Start it with start_chrome.bat and keep it open.") from e
        if self.s.signed_in and browser.contexts:
            self.ctx = browser.contexts[0]
        else:
            self.ctx = browser.new_context()
            self._own_ctx = True
        self.page = self.ctx.new_page()
        return self

    def __exit__(self, *exc):
        try:
            if self.page is not None and not self.page.is_closed():
                self.page.close()
        except Exception:
            pass
        try:
            if self._own_ctx and self.ctx is not None:
                self.ctx.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass

    def _ensure_page(self):
        if self.page is None or self.page.is_closed():
            self.page = self.ctx.new_page()

    def read_page(self, url: str) -> dict:
        self._ensure_page()
        self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        self.page.wait_for_timeout(4500)
        return self.page.evaluate(JS_PAGE)

    def page_html(self) -> str:
        try:
            return self.page.content()
        except Exception:
            return ""
