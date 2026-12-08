"""Links that do not carry a full product address.

Two kinds of link need a lookup before the reviews address can be built:

  * short links        https://www.flipkart.com/p/p/p?pid=TWNHKNS8A6ZCGZSY
                       (no /p/itm... part at all)
  * placeholder links  https://www.flipkart.com/product/p/itme?pid=HNYH7NYUSNYMY6TA
                       ("itme" is not a real item id; real ones are 'itm' + 13 characters)

For both, the scraper opens the link once in the browser and reads the real address from the page,
the same thing you do by hand with "See all reviews": the address bar, the page's canonical address,
or the href of the page's own /product-reviews/... link. The result is remembered (the `links` table).

A product with no reviews has no "See all reviews" link. When the page clearly loaded (looks_like_product_page)
but shows no such link, the scraper records the product as having no reviews instead of failing it.
core.py is not touched: parse_input() is still used for every normal link.
(Your current links.py, reproduced so the tests can run. This update does NOT change links.py.)
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from .core import ProductRef, parse_input

_ITEM = re.compile(r"/([^/]+)/(?:p|product-reviews)/(itm[0-9a-z]+)", re.I)
MIN_ITEM_LEN = 8        # real ids are 16 characters; "itme" (4) is a placeholder
MIN_PAGE_TEXT = 400     # a real Flipkart page has header, footer and product text: well over this many characters
MIN_TITLE_LEN = 6

_BAD_TITLE = re.compile(
    r"access denied|captcha|are you a robot|not a robot|unusual traffic|verify you are|page not found|"
    r"404 not found|error 404|went wrong|oops", re.I)


def is_placeholder_item(item_id: str) -> bool:
    return len(item_id or "") < MIN_ITEM_LEN


def _flipkart_host(host: str) -> bool:
    host = (host or "").lower()
    return host == "flipkart.com" or host.endswith(".flipkart.com")


def parse_link(raw: str) -> ProductRef:
    """Like parse_input(), but also accepts links that need their product address looked up."""
    ref = parse_input(raw)
    if ref.ok:
        if is_placeholder_item(ref.item_id):
            ref.item_id, ref.slug = "", ""
        return ref
    text = (raw or "").strip()
    if not text:
        return ref
    if "://" not in text:
        text = "https://" + text
    parts = urlparse(text)
    if not _flipkart_host(parts.hostname):
        return ref
    pid = (parse_qs(parts.query).get("pid") or [""])[0].strip()
    if not pid:
        return ref
    return ProductRef(raw, pid=pid.upper())


def needs_resolve(ref: ProductRef) -> bool:
    return bool(ref.ok and ref.pid and not ref.item_id)


def ref_from_urls(urls, pid=None):
    """Best flipkart.com address in `urls` that has /<name>/p/itm... (or /product-reviews/itm...)."""
    want = (pid or "").strip().upper()
    first = None
    for u in urls or []:
        text = (u or "").strip()
        if not text:
            continue
        parts = urlparse(text if "://" in text else "https://" + text)
        if not _flipkart_host(parts.hostname) or (parts.hostname or "").lower().startswith("dl."):
            continue
        m = _ITEM.search(parts.path)
        if not m or is_placeholder_item(m.group(2)):
            continue
        got = (parse_qs(parts.query).get("pid") or [""])[0].strip().upper()
        cand = (m.group(1), m.group(2).lower(), got)
        if want and got == want:
            return cand
        if first is None:
            first = cand
    return first


def looks_like_product_page(data) -> bool:
    """True when the browser clearly loaded a real, ordinary flipkart.com page."""
    data = data or {}
    title = (data.get("title") or "").strip()
    if len(title) < MIN_TITLE_LEN or _BAD_TITLE.search(title):
        return False
    try:
        text_len = int(data.get("text_len") or 0)
    except (TypeError, ValueError):
        return False
    if text_len < MIN_PAGE_TEXT:
        return False
    host = urlparse(data.get("final_url") or "").hostname or ""
    return _flipkart_host(host) and not host.lower().startswith("dl.")
