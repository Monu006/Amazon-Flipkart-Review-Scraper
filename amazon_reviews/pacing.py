"""Human-like pacing and hourly/daily page budgets."""
from __future__ import annotations

import logging
import random
import time

from .config import Config
from .storage import Storage

log = logging.getLogger(__name__)


class DailyLimitReached(Exception):
    pass


class Pacer:
    def __init__(self, cfg: Config, storage: Storage, sleep=time.sleep, rng=random, now=time.time):
        self.cfg, self.storage = cfg, storage
        self._sleep, self._rng, self._now = sleep, rng, now

    def sleep(self, seconds: float, why: str = "") -> None:
        if seconds <= 0:
            return
        if seconds >= 20:
            log.info("Pausing %.0fs %s", seconds, why)
        self._sleep(seconds)

    def wait_for_budget(self) -> None:
        """Call before every page request."""
        c, now = self.cfg, self._now()
        if c.max_pages_per_day and self.storage.pages_since(86400, now) >= c.max_pages_per_day:
            raise DailyLimitReached(
                f"Daily budget of {c.max_pages_per_day} pages reached. Run again later; progress is saved."
            )
        if c.max_pages_per_hour and self.storage.pages_since(3600, now) >= c.max_pages_per_hour:
            oldest = self.storage.oldest_page_since(3600, now) or now
            wait = max(1.0, oldest + 3600 - now + 1)
            log.info("Hourly budget of %d pages reached.", c.max_pages_per_hour)
            self.sleep(wait, "(waiting for the hourly budget to free up)")

    def page_pause(self, pages_done_in_product: int) -> None:
        c = self.cfg
        delay = self._rng.uniform(c.page_delay_min, c.page_delay_max)
        if c.long_break_every_pages and pages_done_in_product % c.long_break_every_pages == 0:
            delay += self._rng.uniform(c.long_break_min, c.long_break_max)
        self.sleep(delay, "(page pacing)")

    def product_pause(self) -> None:
        c = self.cfg
        self.sleep(self._rng.uniform(c.product_delay_min, c.product_delay_max), "(between products)")
