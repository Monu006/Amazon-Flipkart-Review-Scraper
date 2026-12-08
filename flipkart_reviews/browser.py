"""Attach to YOUR Chrome (started with start_chrome.bat) and read Flipkart review pages.
(Your current browser.py, reproduced so the tests can run. This update does NOT change browser.py.)
"""
from __future__ import annotations

import re

from .core import JS_PAGE

JS_CANONICAL = r"""
() => [document.querySelector('link[rel="canonical"]'), document.querySelector('meta[property="og:url"]')]
      .map(e => e ? (e.href || e.content || '') : '')
"""

JS_REVIEW_LINKS = r"""
() => [...document.querySelectorAll('a[href*="/product-reviews/"]')]
      .map(a => a.href).filter(Boolean).slice(0, 20)
"""

JS_PAGE_INFO = r"""
() => ({title: document.title || '', text_len: document.body ? (document.body.innerText || '').length : 0})
"""

_REAL_ADDRESS = re.compile(r"/(?:p|product-reviews)/itm[0-9a-z]{6,}", re.I)


def settled_read(page, js, poll_ms=500, empty_after_ms=3500, settle_ms=700, max_ms=10000):
    waited = 0
    while True:
        data = page.evaluate(js)
        n = len(data.get("cards") or [])
        if n:
            for _ in range(3):
                page.wait_for_timeout(settle_ms)
                again = page.evaluate(js)
                m = len(again.get("cards") or [])
                if m < n:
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

    def _page_info(self):
        try:
            info = self.page.evaluate(JS_PAGE_INFO) or {}
            return str(info.get("title") or ""), int(info.get("text_len") or 0)
        except Exception:
            return "", 0

    def resolve_link(self, url: str) -> dict:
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
        title, text_len = self._page_info()
        return {"final_url": self.page.url, "canonical": canonical, "review_links": self._review_links(),
                "title": title, "text_len": text_len}

    def page_html(self) -> str:
        try:
            return self.page.content()
        except Exception:
            return ""
