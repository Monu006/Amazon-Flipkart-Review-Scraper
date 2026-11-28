"""Walk every selected sort order of every product, page by page, and keep unique reviews."""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from pathlib import Path

from .core import SORTS, parse_card, parse_counts, parse_input, product_name_from_title, reviews_url
from .storage import Storage

log = logging.getLogger(__name__)


@dataclass
class Settings:
    cdp_url: str = "http://127.0.0.1:9222"
    signed_in: bool = False                 # False = fresh browser context with no Flipkart login
    sorts: list = field(default_factory=lambda: list(SORTS))
    max_pages_per_sort: int = 25
    stop_after_dry_pages: int = 3           # pages in a row with no review new to this sort
    page_delay_min: float = 4
    page_delay_max: float = 8
    sort_delay_min: float = 10
    sort_delay_max: float = 20
    product_delay_min: float = 20
    product_delay_max: float = 40
    max_pages_per_hour: int = 150
    months: int = 12                        # Excel filter: keep reviews from the last N months (0 = all)
    db_path: str = "output_flipkart/flipkart_reviews.db"
    output_dir: str = "output_flipkart"
    debug_dir: str = "debug_flipkart"


class StopRequested(Exception):
    pass


class PageProblem(Exception):
    """Page 1 of a product showed no reviews and no review count (blocked, changed, or wrong link)."""


@dataclass
class Summary:
    products_ok: int = 0
    products_failed: int = 0
    new_reviews: int = 0
    sightings: int = 0
    pages: int = 0
    stopped_early: str = ""
    details: list = field(default_factory=list)
    pids: list = field(default_factory=list)


class FlipkartScraper:
    def __init__(self, settings: Settings, storage: Storage, session, sleep=None, on_event=None, stop_event=None):
        self.s, self.st, self.session = settings, storage, session
        self._sleep = sleep or (lambda secs: None)
        self.on_event, self.stop_event = on_event, stop_event

    # ------------------------------------------------------------ helpers
    def _emit(self, kind, **data):
        if self.on_event:
            self.on_event(dict(data, kind=kind))

    def _check_stop(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise StopRequested("Stopped by user. Reviews collected so far are saved.")

    def _pause(self, lo, hi):
        secs = random.uniform(lo, max(lo, hi))
        if secs > 0:
            self._sleep(secs)
        self._check_stop()

    def _budget(self):
        cap = self.s.max_pages_per_hour
        if cap and self.st.pages_since(3600) >= cap:
            oldest = self.st.oldest_page_since(3600) or 0
            import time
            wait = max(5.0, oldest + 3600 - time.time() + 1)
            log.info("Hourly budget of %d pages reached; waiting %.0f s", cap, wait)
            self._sleep(wait)
        self._check_stop()

    # ------------------------------------------------------------ batch
    def run(self, raw_inputs: list) -> Summary:
        summary = Summary()
        refs, seen = [], set()
        for raw in raw_inputs:
            ref = parse_input(raw)
            if not ref.ok:
                summary.products_failed += 1
                summary.details.append(raw + ": " + ref.error)
                self.st.log_run(raw, "", "failed", 0, 0, 0, ref.error)
                continue
            if ref.pid not in seen:
                seen.add(ref.pid)
                refs.append(ref)
        summary.pids = [r.pid for r in refs]
        self._emit("batch_start", total=len(refs))
        problems_in_a_row = 0
        for i, ref in enumerate(refs):
            try:
                self._check_stop()
                if i:
                    self._pause(self.s.product_delay_min, self.s.product_delay_max)
                self._emit("product_start", pid=ref.pid, index=i + 1, total=len(refs))
                new, sightings, pages, msg = self._product(ref)
                summary.products_ok += 1
                summary.new_reviews += new
                summary.sightings += sightings
                summary.pages += pages
                problems_in_a_row = 0
                self.st.log_run(ref.raw, ref.pid, "ok", new, sightings, pages, msg)
                log.info("%s: +%d new unique, %d seen, %d pages. %s", ref.pid, new, sightings, pages, msg)
            except StopRequested as e:
                summary.stopped_early = str(e)
                self.st.log_run(ref.raw, ref.pid, "stopped", 0, 0, 0, str(e))
                break
            except PageProblem as e:
                summary.products_failed += 1
                summary.details.append(ref.pid + ": " + str(e))
                self.st.log_run(ref.raw, ref.pid, "failed", 0, 0, 0, str(e))
                log.warning("%s: %s", ref.pid, e)
                problems_in_a_row += 1
                if problems_in_a_row >= 2:
                    summary.stopped_early = ("Two products in a row showed no reviews. Flipkart may be blocking "
                                             "or the page changed. Stopping; check the saved page in debug_flipkart.")
                    break
            except Exception as e:                           # one bad product must not stop the batch
                log.exception("Unexpected error for %s", ref.pid)
                summary.products_failed += 1
                summary.details.append(ref.pid + ": unexpected error: " + str(e)[:200])
                self.st.log_run(ref.raw, ref.pid, "failed", 0, 0, 0, "Unexpected error: " + str(e)[:300])
        return summary

    # ------------------------------------------------------------ one product, all sorts
    def _product(self, ref):
        new_total = sight_total = pages_total = 0
        notes = []
        for si, code in enumerate(self.s.sorts):
            label = SORTS[code]
            if si:
                self._pause(self.s.sort_delay_min, self.s.sort_delay_max)
            new, sightings, pages, why = self._sort(ref, code, label, first_sort=(si == 0))
            new_total += new
            sight_total += sightings
            pages_total += pages
            notes.append(label + ": " + str(sightings) + " seen in " + str(pages) + " pages (" + why + ")")
        return new_total, sight_total, pages_total, "; ".join(notes)

    def _sort(self, ref, code, label, first_sort):
        seen_here = set()
        new_total = sightings = pages = dry = 0
        why = "page cap reached"
        for page in range(1, self.s.max_pages_per_sort + 1):
            self._budget()
            url = reviews_url(ref, code, page)
            data = self.session.read_page(url)
            self.st.record_page()
            pages += 1
            cards = [c for c in (parse_card(t) for t in data.get("cards", [])) if c is not None]
            if page == 1:
                ratings, reviews = parse_counts(data.get("count_line", ""))
                if first_sort and not cards and ratings is None:
                    path = self._dump(ref.pid, code)
                    raise PageProblem("no reviews and no rating count on page 1 (page saved to " + path + ")")
                self.st.upsert_product(ref.pid, ref.raw, product_name_from_title(data.get("title", "")),
                                       ratings, reviews)
            fresh = [c for c in cards if c.fp not in seen_here]
            seen_here.update(c.fp for c in cards)
            new = self.st.save_cards(ref.pid, cards, label, page) if cards else 0
            new_total += new
            sightings += len(cards)
            self._emit("page", pid=ref.pid, sort=label, page=page, cards=len(cards), new=new,
                       unique_total=self.st.count_unique(ref.pid))
            log.info("%s %s page %d: %d cards, %d new to this sort, %d new unique",
                     ref.pid, label, page, len(cards), len(fresh), new)
            dry = 0 if fresh else dry + 1
            if dry >= self.s.stop_after_dry_pages:
                why = "no new reviews for " + str(dry) + " pages in a row"
                break
            if page < self.s.max_pages_per_sort:
                self._pause(self.s.page_delay_min, self.s.page_delay_max)
        return new_total, sightings, pages, why

    def _dump(self, pid, code):
        out = Path(self.s.debug_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / (pid + "_" + code + "_page1.html")
        try:
            path.write_text(self.session.page_html() or "", encoding="utf-8")
        except Exception:
            pass
        return str(path)
