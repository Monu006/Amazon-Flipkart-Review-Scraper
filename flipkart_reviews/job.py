"""Background job for the Streamlit app. The browser lives entirely inside the job's thread."""
from __future__ import annotations

import logging
import threading
from collections import deque

from .exporter import export_excel
from .scraper import FlipkartScraper, Settings
from .storage import Storage

log = logging.getLogger(__name__)


class _ListHandler(logging.Handler):
    def __init__(self, sink):
        super().__init__(logging.INFO)
        self.sink = sink
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.sink.append(self.format(record))


def _default_session(settings):
    from .browser import FlipkartSession
    return FlipkartSession(settings)


class FlipkartJob:
    def __init__(self, settings: Settings, inputs, session_factory=None):
        self.s, self.inputs = settings, list(inputs)
        self.session_factory = session_factory or _default_session
        self.status = "starting"
        self.product_index = self.product_total = 0
        self.current_pid = self.current_sort = ""
        self.page = self.pages_fetched = self.new_reviews = self.sightings = self.unique_total = 0
        self.log = deque(maxlen=300)
        self.summary = None
        self.error = ""
        self.excel_path = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="flipkart-job")

    def start(self):
        self.thread.start()
        return self

    def is_active(self):
        return self.thread.is_alive()

    def stop(self):
        self.stop_event.set()

    def _on_event(self, ev):
        k = ev["kind"]
        if k == "batch_start":
            self.product_total = ev["total"]
        elif k == "product_start":
            self.current_pid, self.product_index = ev["pid"], ev["index"]
        elif k == "page":
            self.current_sort, self.page = ev["sort"], ev["page"]
            self.pages_fetched += 1
            self.sightings += ev["cards"]
            self.new_reviews += ev["new"]
            self.unique_total = ev["unique_total"]

    def _run(self):
        logger = logging.getLogger("flipkart_reviews")
        handler = _ListHandler(self.log)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            storage = Storage(self.s.db_path)
            try:
                with self.session_factory(self.s) as session:
                    self.status = "running"
                    self.summary = FlipkartScraper(self.s, storage, session, sleep=lambda t: self.stop_event.wait(t),
                                                   on_event=self._on_event, stop_event=self.stop_event).run(self.inputs)
            finally:
                storage.close()
            if self.summary and self.summary.pids:
                self.excel_path = export_excel(self.s.db_path, self.s.output_dir, self.summary.pids, self.s.months)
            self.status = "finished"
        except Exception as e:
            log.exception("Job failed")
            self.error = type(e).__name__ + ": " + str(e)
            self.status = "error"
        finally:
            logger.removeHandler(handler)
