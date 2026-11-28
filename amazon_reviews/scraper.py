"""Orchestration: inputs -> ASINs -> paginated review collection with checkpoints."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .config import Config
from .pacing import DailyLimitReached, Pacer
from .parser import ParsedPage, detect_state, parse_review_page
from .storage import Storage
from .urls import parse_input, review_page_url

log = logging.getLogger(__name__)


class BlockedError(Exception):
    """Amazon is blocking us; stop the batch rather than keep hammering."""


class ProductNotFound(Exception):
    pass


class StopRequested(Exception):
    """The user pressed Stop (UI) - finish cleanly, progress is saved."""


@dataclass
class RunSummary:
    products_ok: int = 0
    products_failed: int = 0
    reviews_added: int = 0
    pages: int = 0
    stopped_early: str = ""
    details: list[str] = field(default_factory=list)
    asins: list[str] = field(default_factory=list)


class Scraper:
    def __init__(self, cfg: Config, storage: Storage, session, pacer: Pacer,
                 on_event=None, stop_event=None):
        self.cfg, self.storage, self.session, self.pacer = cfg, storage, session, pacer
        self.on_event, self.stop_event = on_event, stop_event
        self._consecutive_blocks = 0
        self._date_from = date.fromisoformat(cfg.date_from) if cfg.date_from else None
        self._date_to = date.fromisoformat(cfg.date_to) if cfg.date_to else None
        if self._date_from and self._date_to and self._date_from > self._date_to:
            raise ValueError(f"date_from ({cfg.date_from}) is after date_to ({cfg.date_to})")
        if (self._date_from or self._date_to) and cfg.sort_by != "recent":
            log.warning("A date range needs newest-first order; switching sort_by to 'recent'.")
            cfg.sort_by = "recent"

    def _emit(self, kind: str, **data) -> None:
        if self.on_event:
            self.on_event({"kind": kind, **data})

    def _check_stop(self) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            raise StopRequested("Stopped by user. Progress is saved; run again to resume.")

    # ------------------------------------------------------------ batch
    def run(self, raw_inputs: list[str]) -> RunSummary:
        summary = RunSummary()
        targets: list[tuple[str, str]] = []          # (asin, original input)
        seen: set[str] = set()

        for raw in raw_inputs:
            parsed = parse_input(raw)
            if parsed.kind == "error":
                self._fail(summary, raw, "", f"Invalid input: {parsed.error}")
                continue
            asin = parsed.asin
            if parsed.kind == "short":
                asin = self.session.resolve_short(parsed.raw if "://" in parsed.raw else "https://" + parsed.raw)
                if not asin:
                    self._fail(summary, raw, "", "Short link did not resolve to a product")
                    continue
            if asin in seen:
                continue
            seen.add(asin)
            targets.append((asin, raw.strip()))

        limit = self.cfg.max_products_per_session
        if limit and len(targets) > limit:
            summary.details.append(
                f"{len(targets) - limit} product(s) deferred (max_products_per_session = {limit}); run again to continue."
            )
            targets = targets[:limit]

        summary.asins = [a for a, _ in targets]
        self._emit("batch_start", total=len(targets), skipped_invalid=summary.products_failed)

        for i, (asin, raw) in enumerate(targets):
            try:
                self._check_stop()
                if i:
                    self.pacer.product_pause()
                    self._check_stop()
                self._emit("product_start", asin=asin, index=i + 1, total=len(targets))
                added, pages, status, msg = self._scrape_product(asin, raw)
                summary.reviews_added += added
                summary.pages += pages
                summary.products_ok += 1
                self.storage.log_run(raw, asin, status, added, pages, msg)
                log.info("%s: %s (+%d reviews, %d pages) %s", asin, status, added, pages, msg)
                self._emit("product_done", asin=asin, added=added, pages=pages, status=status, message=msg)
            except StopRequested as e:
                summary.stopped_early = str(e)
                self.storage.log_run(raw, asin, "stopped", 0, 0, str(e))
                break
            except DailyLimitReached as e:
                summary.stopped_early = str(e)
                self.storage.log_run(raw, asin, "stopped", 0, 0, str(e))
                break
            except BlockedError as e:
                summary.stopped_early = str(e)
                self.storage.log_run(raw, asin, "blocked", 0, 0, str(e))
                break
            except ProductNotFound as e:
                self._fail(summary, raw, asin, str(e))
            except Exception as e:                    # one bad product must not stop the batch
                log.exception("Unexpected error for %s", asin)
                self._fail(summary, raw, asin, f"Unexpected error: {e}")
        return summary

    def _fail(self, summary: RunSummary, raw: str, asin: str, msg: str) -> None:
        summary.products_failed += 1
        summary.details.append(f"{raw}: {msg}")
        self.storage.log_run(raw, asin, "failed", 0, 0, msg)
        log.warning("%s -> %s", raw, msg)

    # ---------------------------------------------------------- one product
    def _in_range(self, d: date | None) -> bool:
        if d is None:                                  # unreadable date: keep rather than lose it
            return True
        if self._date_from and d < self._date_from:
            return False
        if self._date_to and d > self._date_to:
            return False
        return True

    # def _scrape_product(self, asin: str, raw: str) -> tuple[int, int, str, str]:
        cfg, st = self.cfg, self.storage
        ranged = bool(self._date_from or self._date_to)
        # A date-range run always starts at page 1 and never touches the resume checkpoint,
        # otherwise a partial range run could be mistaken for a partial full-history run.
        prog = None if ranged else st.get_progress(asin)
        resumed = bool(prog and not prog.complete)
        # "Caught up" shortcut is only safe if an earlier run already completed the full history;
        # otherwise the stored reviews may be just a chunk (e.g. from a date-range run).
        can_stop_when_known = bool(prog and prog.complete)
        page_no = prog.last_page + 1 if resumed else 1
        if resumed:
            log.info("%s: resuming from page %d", asin, page_no)

        def mark(last_page: int, complete: bool) -> None:
            if not ranged:
                st.set_progress(asin, last_page, complete)

        added_total = pages_done = 0
        status, msg = "ok", ""

        while True:
            self._check_stop()
            self.pacer.wait_for_budget()
            self._check_stop()
            parsed = self._get_page(asin, page_no)
            st.record_page()
            pages_done += 1
            st.upsert_product(asin, raw, parsed.product)

            if not parsed.reviews:
                if page_no == 1:
                    path = self._dump_debug(asin, page_no)
                    status = "no_reviews"
                    msg = f"No reviews found on page 1 (HTML saved to {path})"
                    mark(0, True)
                else:
                    mark(page_no - 1, True)
                break

            reviews = parsed.reviews
            # Reviews are newest-first, so one review older than date_from means we have passed the range.
            stop_for_date = bool(self._date_from) and any(
                r.review_date and r.review_date < self._date_from for r in reviews)
            if ranged:
                on_page = len(reviews)
                reviews = [r for r in reviews if self._in_range(r.review_date)]
                if not reviews and not stop_for_date:
                    log.info("%s page %d: all %d reviews are newer than date_to, paging on",
                             asin, page_no, on_page)

            added, known = st.insert_reviews(asin, reviews)
            added_total += added
            self._consecutive_blocks = 0
            log.info("%s page %d: %d new, %d already stored", asin, page_no, added, known)
            self._emit("page", asin=asin, page=page_no, added=added, known=known,
                       total_for_asin=st.count_reviews(asin),
                       total_ratings=parsed.product.total_ratings,
                       total_reviews=parsed.product.total_reviews)

            if stop_for_date:
                mark(page_no, True)
                msg = f"Reached date_from {self._date_from}"
                break
            if cfg.stop_when_known and can_stop_when_known and not resumed and reviews and known == len(reviews):
                mark(page_no, True)
                msg = "Caught up with previously stored reviews"
                break
            if not parsed.has_next:
                mark(page_no, True)
                if ranged:
                    msg = "Reached the last page of reviews"
                break
            mark(page_no, False)
            if cfg.max_reviews_per_product and st.count_reviews(asin) >= cfg.max_reviews_per_product:
                msg = f"Stopped at max_reviews_per_product = {cfg.max_reviews_per_product}"
                break
            if cfg.max_pages_per_product and pages_done >= cfg.max_pages_per_product:
                msg = f"Stopped at max_pages_per_product = {cfg.max_pages_per_product}"
                break
            page_no += 1
            self.pacer.page_pause(pages_done)

        return added_total, pages_done, status, msg


#new version of the _scrape_product method
    def _scrape_product(self, asin: str, raw: str) -> tuple[int, int, str, str]:
        cfg, st, sess = self.cfg, self.storage, self.session
        ranged = bool(self._date_from or self._date_to)
        prog = None if ranged else st.get_progress(asin)
        # "Caught up" shortcut is only safe after an earlier FULL-history run finished.
        can_stop_when_known = bool(prog and prog.complete)

        self._check_stop()
        self.pacer.wait_for_budget()
        parsed = self._get_page(asin, 1)            # opens the reviews page (CAPTCHA/sign-in waits handled)
        st.record_page()
        pages_done = 1                              # 1 load + 1 per "Show more" click
        st.upsert_product(asin, raw, parsed.product)

        def mark(done: bool) -> None:
            if not ranged:
                st.set_progress(asin, pages_done, done)

        taken, seen_ids = 0, set()
        added_total, status, msg = 0, "ok", ""

        while True:
            blocks = sess.reviews_html_from(taken)  # only blocks added since the last look
            taken += len(blocks)
            batch = parse_review_page("<ul>" + "".join(blocks) + "</ul>", cfg.marketplace_domain).reviews
            reviews = [r for r in batch if r.review_id not in seen_ids]
            seen_ids.update(r.review_id for r in reviews)

            if pages_done == 1 and not reviews:
                path = self._dump_debug(asin, 1)
                return added_total, pages_done, "no_reviews", f"No reviews found on the first load (HTML saved to {path})"

            # Newest-first: if the LAST dated review in this batch is older than date_from, the range has ended.
            dated = [r.review_date for r in reviews if r.review_date]
            stop_for_date = bool(self._date_from) and bool(dated) and dated[-1] < self._date_from
            if ranged:
                reviews = [r for r in reviews if self._in_range(r.review_date)]

            added, known = st.insert_reviews(asin, reviews)
            added_total += added
            self._consecutive_blocks = 0
            log.info("%s load %d: %d on page, %d new, %d already stored", asin, pages_done, len(batch), added, known)
            self._emit("page", asin=asin, page=pages_done, added=added, known=known,
                       total_for_asin=st.count_reviews(asin),
                       total_ratings=parsed.product.total_ratings,
                       total_reviews=parsed.product.total_reviews)
            mark(False)                             # stays "incomplete" until the end is reached

            if stop_for_date:
                msg = f"Reached date_from {self._date_from}"
                break
            if cfg.stop_when_known and can_stop_when_known and reviews and known == len(reviews):
                mark(True)
                msg = "Caught up with previously stored reviews"
                break
            if cfg.max_reviews_per_product and st.count_reviews(asin) >= cfg.max_reviews_per_product:
                msg = f"Stopped at max_reviews_per_product = {cfg.max_reviews_per_product}"
                break
            if cfg.max_pages_per_product and pages_done >= cfg.max_pages_per_product:
                msg = f"Stopped at max_pages_per_product = {cfg.max_pages_per_product}"
                break

            self.pacer.page_pause(pages_done)
            self._check_stop()
            self.pacer.wait_for_budget()
            loaded, note = self._load_more()
            if not loaded:
                msg = note
                if note.startswith("Reached the end"):
                    mark(True)
                break
            st.record_page()
            pages_done += 1

        return added_total, pages_done, status, msg

    def _load_more(self) -> tuple[bool, str]:
        """Click 'Show N more reviews'. Returns (loaded, note)."""
        for _ in range(3):
            outcome = self.session.show_more()      # 'clicked' | 'no_button' | 'no_growth'
            if outcome == "clicked":
                return True, ""
            html, url = self.session.snapshot()
            state = detect_state(html, url)
            if state != "ok":
                raise BlockedError(f"Amazon showed a '{state}' page while loading more reviews. "
                                   "Stopping; stored reviews are kept. Re-run later to continue.")
            if outcome == "no_button":
                return False, "Reached the end of the reviews"
            self.pacer.sleep(3, "(waiting for more reviews to load)")
        return False, "More reviews did not load after 3 tries (Amazon may limit how deep reviews go)"

    # ------------------------------------------------------------ one page
    def _get_page(self, asin: str, page_no: int) -> ParsedPage:
        url = review_page_url(self.cfg, asin, page_no)
        interventions = 0
        while True:
            html, final_url = self.session.fetch(url)
            state = detect_state(html, final_url)
            if state == "ok":
                return parse_review_page(html, self.cfg.marketplace_domain)
            if state == "not_found":
                raise ProductNotFound(f"Amazon.in has no product/review page for {asin}")

            self._consecutive_blocks += 1
            if state == "blocked":
                raise BlockedError("Amazon reported automated access. Stopping the batch; wait a while before retrying.")
            if self._consecutive_blocks > self.cfg.max_consecutive_blocks or interventions >= 2:
                raise BlockedError(f"Repeated '{state}' pages. Stopping the batch; progress is saved.")
            interventions += 1
            if not self.session.wait_for_human(state):
                raise BlockedError(f"'{state}' page was not resolved in time. Stopping; progress is saved.")
            self.pacer.sleep(5, "(settling after verification)")

    def _dump_debug(self, asin: str, page_no: int) -> str:
        """Save the last fetched HTML so selectors can be inspected / sent for fixing."""
        out = Path(self.cfg.debug_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{asin}_page{page_no}.html"
        html = getattr(self.session, "last_html", None)
        if html is None:
            try:
                html = self.session.page.content()
            except Exception:
                html = ""
        path.write_text(html or "", encoding="utf-8")
        return str(path)
