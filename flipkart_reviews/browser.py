"""Attach to YOUR Chrome (started with start_chrome.bat) and read Flipkart review pages.

By default it opens a fresh browser context inside that Chrome, with no Flipkart login.
Your tests showed signed-in and signed-out pages give the same reviews, so no login is used.

Pages are read as soon as their review cards have appeared, instead of always waiting 4.5 seconds
(Settings.fast_page_read = False brings the fixed wait back). resolve_link() opens a link that has
no full product address and reports what the page shows, so the scraper can find the real address.
"""
from __future__ import annotations

import re

from .core import JS_PAGE

JS_CANONICAL = r"""
() => [document.querySelector('link[rel="canonical"]'), document.querySelector('meta[property="og:url"]')]
      .map(e => e ? (e.href || e.content || '') : '')
"""

# The page's own "See all reviews" link: every anchor that points to a /product-reviews/ page.
JS_REVIEW_LINKS = r"""
() => [...document.querySelectorAll('a[href*="/product-reviews/"]')]
      .map(a => a.href).filter(Boolean).slice(0, 20)
"""

_REAL_ADDRESS = re.compile(r"/(?:p|product-reviews)/itm[0-9a-z]{6,}", re.I)


def settled_read(page, js, poll_ms=500, empty_after_ms=3500, settle_ms=700, max_ms=10000):
    """Read the page once its review cards have appeared and stopped growing.

    * cards found  -> read again after settle_ms; keep reading while the list is still growing
                      (up to 3 times), and never return fewer cards than were seen.
    * no cards, but the page's "N ratings and M reviews" line is there for empty_after_ms
                      -> the page is genuinely empty (past the end of the list).
    * nothing at all for max_ms -> give up and return what is there (the scraper treats it as a problem).
    """
    waited = 0
    while True:
        data = page.evaluate(js)
        n = len(data.get("cards") or [])
        if n:
            for _ in range(3):
                page.wait_for_timeout(settle_ms)
                again = page.evaluate(js)
                m = len(again.get("cards") or [])
                if m < n:                      # a list that redraws can briefly show fewer cards: keep the fuller read
                    break
                grew = m > n
                data, n = again, m
                if not grew:
                    break
            return data
        if waited >= max_ms or (data.get("count_line") and waited >= empty_after_ms):
            return data
        page.wait_for_timeout(poll_ms)
        waited += poll_ms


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
        if getattr(self.s, "fast_page_read", True):
            return settled_read(self.page, JS_PAGE)
        self.page.wait_for_timeout(4500)
        return self.page.evaluate(JS_PAGE)

    def _review_links(self):
        try:
            return [h for h in (self.page.evaluate(JS_REVIEW_LINKS) or []) if h]
        except Exception:
            return []

    def resolve_link(self, url: str) -> dict:
        """Open a link and report what the page shows:
        {"final_url": ..., "canonical": [...], "review_links": [...]}.

        Waits up to about 6 seconds for either a redirect to a real product address or the page's own
        "See all reviews" link to appear, then reads the page's <link rel="canonical">, og:url and every
        link to a /product-reviews/ page. Any one of them is enough to build the reviews address.
        """
        self._ensure_page()
        self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        for _ in range(12):
            if _REAL_ADDRESS.search(self.page.url):
                break
            if self._review_links():
                break
            self.page.wait_for_timeout(500)
        canonical = []
        try:
            canonical = [c for c in (self.page.evaluate(JS_CANONICAL) or []) if c]
        except Exception:
            pass
        return {"final_url": self.page.url, "canonical": canonical, "review_links": self._review_links()}

    def page_html(self) -> str:
        try:
            return self.page.content()
        except Exception:
            return ""
