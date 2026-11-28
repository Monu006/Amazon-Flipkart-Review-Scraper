"""Background job runner used by the Streamlit UI.

Playwright's sync API must live in ONE thread, so the whole browser session is
created and used inside the job thread. The UI only reads the job's state.
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from pathlib import Path

from .config import Config
from .exporter import export_excel
from .pacing import Pacer
from .scraper import RunSummary, Scraper
from .storage import Storage

log = logging.getLogger(__name__)


class _ListHandler(logging.Handler):
    def __init__(self, sink: deque):
        super().__init__(logging.INFO)
        self.sink = sink
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.sink.append(self.format(record))


def _default_session_factory(cfg: Config):
    from .browser import AmazonSession      # lazy: Playwright is only needed for real runs

    return AmazonSession(cfg)


class Job:
    """One scrape (mode='scrape') or one manual login (mode='login')."""

    def __init__(self, cfg: Config, inputs: list[str], mode: str = "scrape", session_factory=None):
        self.cfg, self.inputs, self.mode = cfg, list(inputs), mode
        self.session_factory = session_factory or _default_session_factory
        self.status = "starting"        # starting | running | waiting_human | login_wait | finished | error
        self.waiting_reason = ""
        self.current_asin = ""
        self.product_index = 0
        self.product_total = 0
        self.page = 0
        self.pages_fetched = 0
        self.reviews_added = 0
        self.current_asin_total = 0
        self.total_ratings: int | None = None
        self.log: deque[str] = deque(maxlen=300)
        self.summary: RunSummary | None = None
        self.error = ""
        self.greeting = ""
        self.excel_path: Path | None = None
        self.stop_event = threading.Event()
        self.login_done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"job-{mode}")

    def start(self) -> "Job":
        self.thread.start()
        return self

    def is_active(self) -> bool:
        return self.thread.is_alive()

    def stop(self) -> None:
        self.stop_event.set()
        self.login_done.set()

    def confirm_login(self) -> None:
        self.login_done.set()

    def _on_event(self, ev: dict) -> None:
        kind = ev["kind"]
        if kind == "batch_start":
            self.product_total = ev["total"]
        elif kind == "product_start":
            self.current_asin, self.product_index = ev["asin"], ev["index"]
            self.page, self.current_asin_total, self.total_ratings = 0, 0, None
        elif kind == "page":
            self.page = ev["page"]
            self.pages_fetched += 1
            self.reviews_added += ev["added"]
            self.current_asin_total = ev["total_for_asin"]
            self.total_ratings = ev.get("total_ratings") or self.total_ratings

    def _run(self) -> None:
        pkg_logger = logging.getLogger("amazon_reviews")
        handler = _ListHandler(self.log)
        old_level = pkg_logger.level
        pkg_logger.setLevel(logging.INFO)
        pkg_logger.addHandler(handler)
        try:
            if self.mode == "login":
                self._run_login()
            else:
                self._run_scrape()
        except Exception as e:                       # surface to the UI, never crash silently
            log.exception("Job failed")
            self.error = f"{type(e).__name__}: {e}"
            self.status = "error"
        finally:
            pkg_logger.removeHandler(handler)
            pkg_logger.setLevel(old_level)

    def _run_login(self) -> None:
        with self.session_factory(self.cfg) as session:
            session.open_home()
            self.status = "login_wait"
            while not self.login_done.is_set():
                self.login_done.wait(1)
            if not self.stop_event.is_set():
                self.greeting = session.read_greeting()
        self.status = "finished"

    def _run_scrape(self) -> None:
        cfg = self.cfg
        storage = Storage(cfg.db_path)
        try:
            with self.session_factory(cfg) as session:
                session.stop_event = self.stop_event
                original_wait = session.wait_for_human

                def wait_for_human(reason: str) -> bool:
                    self.status, self.waiting_reason = "waiting_human", reason
                    try:
                        return original_wait(reason)
                    finally:
                        self.status, self.waiting_reason = "running", ""

                session.wait_for_human = wait_for_human
                pacer = Pacer(cfg, storage, sleep=lambda s: self.stop_event.wait(s))
                self.status = "running"
                self.summary = Scraper(
                    cfg, storage, session, pacer,
                    on_event=self._on_event, stop_event=self.stop_event,
                ).run(self.inputs)
        finally:
            storage.close()
        if self.summary and self.summary.asins:
            self.excel_path = export_excel(cfg, self.summary.asins)
        self.status = "finished"
