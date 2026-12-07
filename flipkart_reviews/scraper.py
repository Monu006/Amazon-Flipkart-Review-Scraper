"""Walk every selected sort order of every product, page by page, and keep unique reviews.

Built for long lists (1,000+ products):

  Fewer pages
    * a sort stops as soon as it has read every review Flipkart says the product has;
    * an empty page ends a sort (after one re-read, in case the page was slow to draw);
    * a product with no written reviews costs ONE page: its other sorts are skipped;
    * "Most Recent" stops once a whole page is clearly older than the months limit;
    * optionally, once the first sort has read every review, the other sorts are skipped.
  Pauses that follow the work
    * the pause after a product grows with the pages it used (like the Amazon app);
    * the hold between batches shrinks when the batch used few pages.
  Safety
    * products are split into batches; after each batch an Excel backup is saved (on_batch_done);
    * a Stop, a block, or the daily budget ends the run but keeps everything, saves a partial
      backup, and lists the links still to do (summary.remaining / summary.failed_inputs);
    * "skip products finished in the last N hours" lets you re-paste the whole list after a crash
      and carry on where it stopped.
  Links without a full product address (…/p/p/p?pid=…, or …/product/p/itme?pid=…)
    * the app opens each one once, finds the real address the way you do by hand (address bar,
      canonical address, or the page's own "See all reviews" link), remembers it, and then scrapes
      as usual. That costs one extra page per product, once.
"""
from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path

from .core import SORTS, parse_card, parse_counts, product_name_from_title, reviews_url
from .links import needs_resolve, parse_link, ref_from_urls
from .storage import Storage

log = logging.getLogger(__name__)

AGE_STOP_MARGIN_DAYS = 31      # relative dates are coarse ("2 months ago"), so only stop when clearly older


@dataclass
class Settings:
    cdp_url: str = "http://127.0.0.1:9222"
    signed_in: bool = False                 # False = fresh browser context with no Flipkart login
    sorts: list = field(default_factory=lambda: list(SORTS))
    # ---- how deep to read
    max_pages_per_sort: int = 15
    stop_after_dry_pages: int = 3           # pages in a row that show nothing new to this sort
    skip_sorts_when_complete: bool = False  # True = once the first sort read every review, skip the other sorts
    stop_recent_by_age: bool = True         # Most Recent stops at reviews older than the months limit
    fast_page_read: bool = True             # read a page when its cards appear (False = always wait 4.5 s)
    # ---- pacing (seconds)
    page_delay_min: float = 4
    page_delay_max: float = 8
    sort_delay_min: float = 4
    sort_delay_max: float = 8
    product_delay_min: float = 6            # pause after a product that cost ONE page
    product_delay_max: float = 12
    product_delay_per_page: float = 2       # each extra page the product used adds this many seconds
    product_delay_cap: float = 45
    resolve_delay_min: float = 2            # short pause between opening a short link and its first reviews page
    resolve_delay_max: float = 4
    # ---- budgets (rolling windows)
    max_pages_per_hour: int = 300
    max_pages_per_day: int = 0              # 0 = no daily cap
    # ---- links without a full address
    resolve_streak_stop: int = 5            # stop the run after this many links in a row whose product page was not found
    # ---- batches and backups
    products_per_batch: int = 30            # 0 = everything in one batch
    batch_pause_minutes: int = 5            # the FULL hold between batches (0 = no hold)
    batch_pause_max_minutes: int = 0        # 0 = always exactly the line above; else a random hold in between
    batch_pause_full_pages: int = 300       # pages a batch must use to earn the full hold (0 = always full)
    skip_done_within_hours: int = 0         # 0 = off; N = skip products that finished OK in the last N hours
    # ---- output
    months: int = 12                        # Excel filter and Most Recent early stop (0 = all)
    db_path: str = "output_flipkart/flipkart_reviews.db"
    output_dir: str = "output_flipkart"
    debug_dir: str = "debug_flipkart"


class StopRequested(Exception):
    pass


class DailyLimitReached(Exception):
    pass


class TooManyProblems(Exception):
    pass


class PageProblem(Exception):
    """Page 1 of a product showed no reviews and no review count (blocked, changed, or wrong link)."""


class LinkProblem(Exception):
    """A short link did not lead to a product page, so its reviews address cannot be built."""


@dataclass
class Summary:
    products_ok: int = 0
    products_failed: int = 0
    products_skipped: int = 0
    new_reviews: int = 0
    sightings: int = 0
    pages: int = 0
    stopped_early: str = ""
    details: list = field(default_factory=list)
    pids: list = field(default_factory=list)
    remaining: list = field(default_factory=list)       # links not started / interrupted
    failed_inputs: list = field(default_factory=list)   # links that failed with an error (worth retrying)
    batches_total: int = 0
    batches_done: int = 0
    batch_files: list = field(default_factory=list)

    def retry_list(self) -> list:
        """Failed links first, then the ones never finished, without repeats."""
        seen, out = set(), []
        for raw in list(self.failed_inputs) + list(self.remaining):
            if raw not in seen:
                seen.add(raw)
                out.append(raw)
        return out


@dataclass
class SortResult:
    new: int = 0
    sightings: int = 0
    why: str = ""
    complete: bool = False        # the sort read every review Flipkart lists for the product
    no_reviews: bool = False      # the product has no written reviews


class FlipkartScraper:
    def __init__(self, settings: Settings, storage: Storage, session, sleep=None, on_event=None,
                 stop_event=None, on_batch_done=None, now=None, rng=None):
        self.s, self.st, self.session = settings, storage, session
        self._sleep = sleep or (lambda secs: None)
        self.on_event, self.stop_event = on_event, stop_event
        self.on_batch_done = on_batch_done        # (batch_no, batches, pids, partial) -> path
        self._clock = now or time.time
        self._rng = rng or random
        self._current = None                      # ProductRef being scraped
        self._claimed = None                      # reviews Flipkart lists for the current product
        self._product_pages = 0                   # pages the current product has used
        self._last_pages = 0                      # pages the previous product used (sets the pause after it)
        self._batch_pages = 0                     # pages the current batch has used (sets the hold after it)
        self._problems_in_a_row = 0
        self._resolve_streak = 0                  # short links in a row whose product page was not found

    # ------------------------------------------------------------ helpers
    def _emit(self, kind, **data):
        if self.on_event:
            self.on_event(dict(data, kind=kind))

    def _check_stop(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise StopRequested("Stopped by user. Reviews collected so far are saved.")

    def _pause(self, lo, hi):
        secs = self._rng.uniform(lo, max(lo, hi))
        if secs > 0:
            self._sleep(secs)
        self._check_stop()

    def _product_pause(self, pages_used):
        s = self.s
        secs = self._rng.uniform(s.product_delay_min, max(s.product_delay_min, s.product_delay_max))
        if s.product_delay_per_page > 0 and pages_used is not None:
            secs += s.product_delay_per_page * max(0, pages_used - 1)
            if s.product_delay_cap > 0:
                secs = min(secs, max(s.product_delay_cap, s.product_delay_max))
        if secs > 0:
            self._sleep(secs)
        self._check_stop()

    def _hold_seconds(self, pages_in_batch):
        s = self.s
        lo = max(0, int(s.batch_pause_minutes)) * 60
        hi = max(lo, int(s.batch_pause_max_minutes) * 60)
        seconds = self._rng.uniform(lo, hi) if hi > lo else float(lo)
        full = int(s.batch_pause_full_pages)
        if full > 0 and pages_in_batch is not None:
            seconds *= min(1.0, max(0, pages_in_batch) / full)
        return int(seconds)

    def _budget(self):
        s, now = self.s, self._clock()
        if s.max_pages_per_day and self.st.pages_since(86400, now) >= s.max_pages_per_day:
            raise DailyLimitReached("Daily budget of " + str(s.max_pages_per_day) +
                                    " pages reached. Run again later; collected reviews are saved.")
        if s.max_pages_per_hour and self.st.pages_since(3600, now) >= s.max_pages_per_hour:
            oldest = self.st.oldest_page_since(3600, now) or now
            wait = max(5.0, oldest + 3600 - now + 1)
            log.info("Hourly budget of %d pages reached; waiting %.0f s", s.max_pages_per_hour, wait)
            self._sleep(wait)
        self._check_stop()

    def _count_page(self):
        self.st.record_page(self._clock())
        self._product_pages += 1
        self._batch_pages += 1

    def _read(self, url):
        """One page load, counted against the budgets and the pause/hold sizing."""
        self._budget()
        data = self.session.read_page(url)
        self._count_page()
        return data

    @staticmethod
    def _cards(data):
        return [c for c in (parse_card(t) for t in data.get("cards", [])) if c is not None]

    def _age_cutoff_days(self, code):
        if code == "MOST_RECENT" and self.s.stop_recent_by_age and self.s.months:
            return round(self.s.months * 30.44)
        return None

    # ------------------------------------------------------------ inputs
    def _resolve(self, raw_inputs, summary):
        refs, seen = [], set()
        for raw in raw_inputs:
            ref = parse_link(raw)
            if not ref.ok:
                summary.products_failed += 1
                summary.details.append(raw + ": " + ref.error)
                self.st.log_run(raw, "", "failed", 0, 0, 0, ref.error)
                continue
            if ref.pid in seen:
                continue
            seen.add(ref.pid)
            if self.s.skip_done_within_hours and self.st.finished_recently(ref.pid, self.s.skip_done_within_hours):
                summary.products_skipped += 1
                continue
            refs.append(ref)
        if summary.products_skipped:
            log.info("Skipped %d product(s) that finished within the last %s hours.",
                     summary.products_skipped, self.s.skip_done_within_hours)
        return refs

    def _split(self, refs):
        if not refs:
            return []
        size = self.s.products_per_batch
        if not size or size <= 0 or size >= len(refs):
            return [refs]
        return [refs[i:i + size] for i in range(0, len(refs), size)]

    # ------------------------------------------------------------ run
    def run(self, raw_inputs: list) -> Summary:
        summary = Summary()
        refs = self._resolve(raw_inputs, summary)
        summary.pids = [r.pid for r in refs]
        batches = self._split(refs)
        n_batches = len(batches)
        summary.batches_total = n_batches
        self._emit("batch_start", total=len(refs), batches=n_batches, skipped=summary.products_skipped)

        finished = 0                       # products fully processed (ok or failed), across all batches
        attempted = []                     # PIDs touched in the batch that is running
        batch_no = 0
        try:
            for batch_no, batch in enumerate(batches, start=1):
                attempted = []
                self._batch_pages = 0
                self._emit("batch_begin", batch=batch_no, batches=n_batches, size=len(batch))
                if n_batches > 1:
                    log.info("Batch %d of %d: %d product(s)", batch_no, n_batches, len(batch))
                for j, ref in enumerate(batch):
                    self._check_stop()
                    if j:
                        self._product_pause(self._last_pages)
                    attempted.append(ref.pid)
                    self._current = ref
                    self._process(ref, finished + 1, len(refs), summary)
                    self._current = None
                    finished += 1
                self._backup(batch_no, n_batches, attempted, False, summary)
                summary.batches_done += 1
                attempted = []
                if batch_no < n_batches:
                    hold = self._hold_seconds(self._batch_pages)
                    log.info("Batch %d used %d page(s); hold set to %d s.", batch_no, self._batch_pages, hold)
                    self._hold(batch_no, n_batches, hold)
        except (StopRequested, DailyLimitReached, TooManyProblems) as e:
            ref = self._current
            summary.stopped_early = str(e)
            self.st.log_run(ref.raw if ref else "", ref.pid if ref else "", "stopped", 0, 0, 0, str(e))
            self._current = None
            if attempted:                                   # keep what the unfinished batch collected
                self._backup(batch_no, n_batches, attempted, True, summary)
            summary.remaining = [r.raw for r in refs[finished:]]
        return summary

    def _process(self, ref, index, total, summary):
        self._emit("product_start", pid=ref.pid, index=index, total=total)
        self._product_pages = 0
        self._claimed = None
        try:
            new, sightings, msg = self._product(ref)
        except (StopRequested, DailyLimitReached):
            raise
        except LinkProblem as e:
            self._fail(ref, summary, str(e))
            self._resolve_streak += 1
            self._last_pages = max(1, self._product_pages)
            summary.pages += self._product_pages
            if self._resolve_streak >= max(1, self.s.resolve_streak_stop):
                raise TooManyProblems(str(self._resolve_streak) + " links in a row could not be turned into a product page. "
                                      "Flipkart may be blocking, or these links are out of date. Stopping; check "
                                      "the saved pages in debug_flipkart and try check_links.py on a few of them.")
            return
        except PageProblem as e:
            self._fail(ref, summary, str(e))
            self._problems_in_a_row += 1
            if self._problems_in_a_row >= 2:
                raise TooManyProblems("Two products in a row showed no reviews. Flipkart may be blocking "
                                      "or the page changed. Stopping; check the saved page in debug_flipkart.")
            self._last_pages = max(1, self._product_pages)
            summary.pages += self._product_pages
            return
        except Exception as e:                               # one bad product must not stop the run
            log.exception("Unexpected error for %s", ref.pid)
            self._fail(ref, summary, "unexpected error: " + str(e)[:200])
            self._last_pages = max(1, self._product_pages)
            summary.pages += self._product_pages
            return
        self._problems_in_a_row = 0
        pages = self._product_pages
        self._last_pages = pages
        summary.products_ok += 1
        summary.new_reviews += new
        summary.sightings += sightings
        summary.pages += pages
        self.st.log_run(ref.raw, ref.pid, "ok", new, sightings, pages, msg)
        log.info("%s: +%d new unique, %d seen, %d pages. %s", ref.pid, new, sightings, pages, msg)

    def _fail(self, ref, summary, msg):
        summary.products_failed += 1
        summary.details.append(ref.pid + ": " + msg)
        summary.failed_inputs.append(ref.raw)
        self.st.log_run(ref.raw, ref.pid, "failed", 0, 0, self._product_pages, msg)
        log.warning("%s: %s", ref.pid, msg)

    # ------------------------------------------------------------ batch backup and hold
    def _backup(self, batch_no, n_batches, pids, partial, summary):
        """Save an Excel backup of this batch. A failed backup never stops the run (data is in SQLite)."""
        if not self.on_batch_done or not pids:
            return
        try:
            path = self.on_batch_done(batch_no, n_batches, list(pids), partial)
        except Exception as e:
            log.exception("Batch %d backup failed", batch_no)
            summary.details.append("Batch " + str(batch_no) + " Excel backup failed: " + str(e) +
                                   ". The reviews are safe in the database.")
            self._emit("batch_done", batch=batch_no, batches=n_batches, path="", partial=partial,
                       products=len(pids), error=str(e))
            return
        if path:
            summary.batch_files.append(str(path))
        log.info("Batch %d of %d backup saved%s: %s", batch_no, n_batches, " (partial)" if partial else "", path)
        self._emit("batch_done", batch=batch_no, batches=n_batches, path=str(path or ""),
                   partial=partial, products=len(pids))

    def _hold(self, batch_no, n_batches, seconds):
        """Wait between batches. Stop works at any moment (the sleep is interruptible)."""
        if seconds <= 0:
            return
        nxt = batch_no + 1
        mins, secs = divmod(int(seconds), 60)
        log.info("Batch %d of %d finished and backed up. Holding %d min %02d s before batch %d.",
                 batch_no, n_batches, mins, secs, nxt)
        remaining = int(seconds)
        while remaining > 0:
            self._emit("batch_hold", batch=batch_no, next_batch=nxt, batches=n_batches, remaining=remaining)
            self._sleep(1)
            self._check_stop()
            remaining -= 1

    # ------------------------------------------------------------ links without a full address
    def _resolve_ref(self, ref):
        """Find the /p/itm... address for a short link and fill it into `ref`."""
        cached = self.st.get_link(ref.pid)
        if cached:
            ref.slug, ref.item_id = cached
            self._resolve_streak = 0
            return
        self._budget()
        try:
            data = self.session.resolve_link(ref.raw) or {}
        finally:
            self._count_page()                               # the page was loaded, so it counts against the budget
        urls = ([data.get("final_url", "")] + list(data.get("canonical") or [])
                + list(data.get("review_links") or []))
        found = ref_from_urls(urls, pid=ref.pid)
        if not found:
            path = self._dump(ref.pid, "RESOLVE")
            ended = (data.get("final_url") or "no address")[:110]
            raise LinkProblem("could not find the product page for this link (it ended at " + ended +
                              "; page saved to " + path + ")")
        slug, item_id, found_pid = found
        if found_pid and found_pid != ref.pid:
            log.warning("%s: the link led to a page for pid %s; keeping the pid from your list.", ref.pid, found_pid)
        ref.slug, ref.item_id = slug, item_id
        self.st.save_link(ref.pid, slug, item_id)
        self._resolve_streak = 0
        self._pause(self.s.resolve_delay_min, self.s.resolve_delay_max)

    # ------------------------------------------------------------ one product, all sorts
    def _product(self, ref):
        if needs_resolve(ref):
            self._resolve_ref(ref)
        new_total = sight_total = 0
        notes = []
        sorts = list(self.s.sorts)
        for si, code in enumerate(sorts):
            label = SORTS[code]
            if si:
                self._pause(self.s.sort_delay_min, self.s.sort_delay_max)
            r = self._sort(ref, code, label, first_sort=(si == 0))
            new_total += r.new
            sight_total += r.sightings
            notes.append(label + ": " + str(r.sightings) + " seen (" + r.why + ")")
            if si < len(sorts) - 1:
                if r.no_reviews:
                    notes.append("other sorts skipped: the product has no written reviews")
                    break
                if r.complete and self.s.skip_sorts_when_complete:
                    notes.append("other sorts skipped: every review was already read")
                    break
        return new_total, sight_total, "; ".join(notes) + " [" + str(self._product_pages) + " pages]"

    def _sort(self, ref, code, label, first_sort):
        r = SortResult(why="page cap reached")
        seen_here = set()
        dry = 0
        cutoff = self._age_cutoff_days(code)
        for page in range(1, self.s.max_pages_per_sort + 1):
            url = reviews_url(ref, code, page)
            data = self._read(url)
            cards = self._cards(data)
            if page == 1:
                ratings, reviews = parse_counts(data.get("count_line", ""))
                if first_sort and not cards and ratings is None:
                    path = self._dump(ref.pid, code)
                    raise PageProblem("no reviews and no rating count on page 1 (page saved to " + path + ")")
                if ratings is not None:
                    self.st.upsert_product(ref.pid, ref.raw, product_name_from_title(data.get("title", "")),
                                           ratings, reviews)
                    if reviews is not None:
                        self._claimed = reviews
            claimed = self._claimed

            if not cards:
                if page == 1 and claimed == 0:
                    r.why, r.no_reviews = "no written reviews", True
                    break
                self._sleep(3)                               # the page may simply not have finished drawing
                self._check_stop()
                data = self._read(url)
                cards = self._cards(data)
                if not cards:
                    if page == 1:
                        r.why = "page 1 showed no reviews although Flipkart lists " + str(claimed)
                        if first_sort:
                            self._dump(ref.pid, code)
                    else:
                        r.why = "end of the list"
                    break

            fresh = [c for c in cards if c.fp not in seen_here]
            seen_here.update(c.fp for c in cards)
            new = self.st.save_cards(ref.pid, cards, label, page)
            r.new += new
            r.sightings += len(cards)
            self._emit("page", pid=ref.pid, sort=label, page=page, cards=len(cards), new=new,
                       unique_total=self.st.count_unique(ref.pid))
            log.info("%s %s page %d: %d cards, %d new to this sort, %d new unique",
                     ref.pid, label, page, len(cards), len(fresh), new)
            dry = 0 if fresh else dry + 1

            if claimed and len(seen_here) >= claimed:
                r.why, r.complete = "all " + str(claimed) + " reviews read", True
                break
            if cutoff is not None:
                ages = [c.age_days for c in cards if c.age_days is not None]
                if ages and len(ages) == len(cards) and min(ages) > cutoff + AGE_STOP_MARGIN_DAYS:
                    r.why = "reached reviews older than " + str(self.s.months) + " months"
                    break
            if dry >= self.s.stop_after_dry_pages:
                r.why = "no new reviews for " + str(dry) + " pages in a row"
                break
            if page < self.s.max_pages_per_sort:
                self._pause(self.s.page_delay_min, self.s.page_delay_max)
        return r

    def _dump(self, pid, code):
        out = Path(self.s.debug_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / (pid + "_" + code + "_page1.html")
        try:
            path.write_text(self.session.page_html() or "", encoding="utf-8")
        except Exception:
            pass
        return str(path)
