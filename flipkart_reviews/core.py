"""Flipkart-specific pieces: links, sort orders, relative dates, review-card parsing.

Flipkart's class names are scrambled and change often, so review cards are found from their
TEXT (the date line such as "· 3 days ago"), and each card's text is parsed line by line.
"""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qs, urlencode, urlparse

# Sort code used in the address -> label used in the Excel "Found in sorts" column.
SORTS = {
    "MOST_RECENT": "Most Recent",
    "MOST_HELPFUL": "Most Helpful",
    "POSITIVE_FIRST": "Positive First",
    "NEGATIVE_FIRST": "Negative First",
}
SORT_CODES = list(SORTS)
SORT_LABELS = list(SORTS.values())


# ----------------------------------------------------------------------------- links
@dataclass
class ProductRef:
    raw: str
    pid: str = ""
    item_id: str = ""
    slug: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


_ITEM_PATH = re.compile(r"/([^/]+)/(?:p|product-reviews)/(itm[0-9a-z]+)", re.I)


def parse_input(raw: str) -> ProductRef:
    """Accepts a Flipkart product link (/p/itm...) or reviews link (/product-reviews/itm...)."""
    text = (raw or "").strip()
    if not text:
        return ProductRef(raw, error="empty line")
    if "://" not in text:
        text = "https://" + text
    parts = urlparse(text)
    host = (parts.hostname or "").lower()
    if not (host == "flipkart.com" or host.endswith(".flipkart.com")):
        return ProductRef(raw, error="not a Flipkart link (" + (host or "no host") + ")")
    if host.startswith("dl."):
        return ProductRef(raw, error="short share link: open it in Chrome and paste the full address")
    match = _ITEM_PATH.search(parts.path)
    if not match:
        return ProductRef(raw, error="no /p/itm... or /product-reviews/itm... part in the link")
    pid = (parse_qs(parts.query).get("pid") or [""])[0].strip()
    if not pid:
        return ProductRef(raw, error="the link has no pid= (copy it from the product page)")
    return ProductRef(raw, pid=pid.upper(), item_id=match.group(2).lower(), slug=match.group(1))


def reviews_url(ref: ProductRef, sort_code: str, page: int) -> str:
    query = {"pid": ref.pid, "lid": "", "aid": "overall", "certifiedBuyer": "false", "sortOrder": sort_code}
    if page > 1:
        query["page"] = page
    return "https://www.flipkart.com/" + ref.slug + "/product-reviews/" + ref.item_id + "?" + urlencode(query)


def product_url(ref: ProductRef) -> str:
    return "https://www.flipkart.com/" + ref.slug + "/p/" + ref.item_id + "?pid=" + ref.pid


# ----------------------------------------------------------------------------- dates
_LEAD = re.compile(r"^[^A-Za-z0-9]+")
_REL = re.compile(r"^(\d+|a|an)\s+(second|minute|hour|day|week|month|year)s?\s+ago$", re.I)
_ABS = re.compile(r"^(?:(\d{1,2})\s+)?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[,\s]+(\d{4})$", re.I)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_UNIT_DAYS = {"second": 0, "minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}


def clean_date(text: str) -> str:
    return _LEAD.sub("", text or "").strip()


def is_date_line(text: str) -> bool:
    t = clean_date(text).lower()
    if not t or len(t) > 40:
        return False
    return t in ("today", "yesterday", "just now") or bool(_REL.match(t)) or bool(_ABS.match(t))


def age_days(text: str, today: date | None = None) -> int | None:
    """'· 3 days ago' -> 3, '2 months ago' -> 60, 'Today' -> 0. None if unreadable. Approximate by design."""
    t = clean_date(text).lower()
    if t in ("today", "just now"):
        return 0
    if t == "yesterday":
        return 1
    m = _REL.match(t)
    if m:
        count = 1 if m.group(1) in ("a", "an") else int(m.group(1))
        return count * _UNIT_DAYS[m.group(2)]
    m = _ABS.match(t)
    if m:
        today = today or date.today()
        try:
            then = date(int(m.group(3)), _MONTHS.index(m.group(2)[:3]) + 1, int(m.group(1) or 15))
        except ValueError:
            return None
        return max(0, (today - then).days)
    return None


# ----------------------------------------------------------------------------- cards
@dataclass
class Card:
    rating: float | None
    title: str
    variant: str
    body: str
    truncated: bool
    name: str
    city: str
    verified: bool
    helpful: int
    second_count: int | None
    date_text: str
    age_days: int | None
    fp: str


_RATING = re.compile(r"^\d(\.\d)?$")
_HELPFUL = re.compile(r"^helpful(?:\s+for\s+([\d,]+))?$", re.I)
_TRUNC = re.compile(r"\s*(\.\.\.|\u2026)\s*more$", re.I)


def fingerprint(rating, title, variant, body, name, city) -> str:
    """Identity of a review WITHOUT its date and vote counts (both change over time)."""
    key = "|".join([str(rating), title, variant, _TRUNC.sub("", body), name, city]).lower()
    key = re.sub(r"\s+", " ", key).strip()
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def parse_card(text: str) -> Card | None:
    """Parse the visible text of one review card. Returns None if it does not look like a review."""
    #lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    # Flipkart's text is HTML-escaped, so unescape it first.
    lines = [html.unescape(ln).strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines or not _RATING.match(lines[0]):
        return None
    rating = float(lines[0])
    rest = [ln for ln in lines[1:] if ln not in ("\u2022", "\u00b7", "-")]

    date_text = ""
    for ln in reversed(rest):
        if is_date_line(ln):
            date_text = clean_date(ln)
            break

    stop = len(rest)                                    # the review part ends at Helpful / Verified / date
    for i, ln in enumerate(rest):
        if _HELPFUL.match(ln) or ln.lower() == "verified purchase" or is_date_line(ln):
            stop = i
            break
    main, tail = rest[:stop], rest[stop:]

    helpful, second = 0, None
    for i, ln in enumerate(tail):
        m = _HELPFUL.match(ln)
        if m:
            helpful = int(m.group(1).replace(",", "")) if m.group(1) else 0
            if i + 1 < len(tail) and re.fullmatch(r"[\d,]+", tail[i + 1]):
                second = int(tail[i + 1].replace(",", ""))
            break
    verified = any(ln.lower() == "verified purchase" for ln in tail)

    title = main[0] if main else ""
    start = 1
    variant = ""
    if len(main) > 1 and main[1].lower().startswith("review for:"):
        variant = main[1].split(":", 1)[1].strip()
        start = 2
    city_i = None
    for i in range(len(main) - 1, start - 1, -1):
        if main[i].startswith(","):
            city_i = i
            break
    if city_i is not None and city_i - 1 >= start:
        name, city, body_end = main[city_i - 1], main[city_i].lstrip(", ").strip(), city_i - 1
    elif len(main) > start:
        name, city, body_end = main[-1], "", len(main) - 1
    else:
        name, city, body_end = "", "", start
    body = "\n".join(main[start:body_end]).strip()
    truncated = bool(_TRUNC.search(body))
    if truncated:
        body = _TRUNC.sub("", body).rstrip() + " \u2026"

    return Card(rating, title, variant, body, truncated, name, city, verified, helpful, second,
                date_text, age_days(date_text), fingerprint(rating, title, variant, body, name, city))


def parse_counts(text: str) -> tuple[int | None, int | None]:
    m = re.search(r"([\d,]+)\s+ratings?\s+and\s+([\d,]+)\s+reviews?", text or "", re.I)
    if not m:
        return None, None
    return int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))


def product_name_from_title(title: str) -> str:
    return re.split(r"\s+Reviews?\s*:", title or "", maxsplit=1)[0].strip()


# Runs inside the page: find review cards by their date line, return each card's visible text.
JS_PAGE = r"""
() => {
  const own = e => [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').trim();
  const norm = s => s.replace(/^[^A-Za-z0-9]+/, '').trim();
  const MON = '(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*';
  const res = [
    /^(today|yesterday|just now)$/i,
    /^(\d+|a|an)\s+(second|minute|hour|day|week|month|year)s?\s+ago$/i,
    new RegExp('^' + MON + '[,\\s]+\\d{4}$', 'i'),
    new RegExp('^\\d{1,2}\\s+' + MON + '[,\\s]+\\d{4}$', 'i')
  ];
  const isDate = s => { const t = norm(s); return t.length > 0 && t.length < 40 && res.some(r => r.test(t)); };
  const all = [...document.querySelectorAll('body *')];
  const anchors = all.filter(e => isDate(own(e)));
  const holds = node => anchors.filter(a => node.contains(a)).length;
  const seen = new Set();
  const texts = [];
  anchors.forEach(a => {
    let c = a, steps = 0;
    while (c.parentElement && c.parentElement.tagName !== 'BODY' && steps < 14 && holds(c.parentElement) === 1) {
      c = c.parentElement; steps++;
    }
    if (!seen.has(c)) { seen.add(c); texts.push(c.innerText || ''); }
  });
  const body = document.body ? document.body.innerText : '';
  const m = body.match(/[\d,]+\s+ratings?\s+and\s+[\d,]+\s+reviews?/i);
  return {cards: texts, count_line: m ? m[0] : '', title: document.title || ''};
}
"""
