"""Multi-CDN source selection.

Every request reports how fast it actually completed. We keep an EWMA of
per-request throughput per CDN and pick sources with probability proportional to
rate^2. A CDN that is saturated or far away automatically gets fewer chunks; one
that is fast gets most of them; a dead one trips a circuit breaker and is
re-tried later. The system self-balances: loading a CDN lowers its observed
per-request rate, which shifts traffic to the others.
"""

from __future__ import annotations

import random
import time
from typing import Callable, Iterable, List, Optional
from urllib.parse import urlparse


class Source:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.name = urlparse(self.base).netloc or self.base
        self.inflight = 0
        self.rate: Optional[float] = None      # EWMA bytes/s per request
        self.bytes = 0
        self.ok = 0
        self.bad = 0
        self.consecutive_errors = 0
        self.cooldown_until = 0.0
        self.trips = 0

    def snapshot(self) -> dict:
        return {"name": self.name, "bytes": self.bytes, "rate": self.rate or 0.0,
                "inflight": self.inflight, "ok": self.ok, "bad": self.bad,
                "tripped": self.trips}


class SourcePool:
    def __init__(self, base_urls: Iterable[str], clock: Callable[[], float] = time.monotonic,
                 rng: Optional[random.Random] = None, alpha: float = 0.25,
                 breaker_threshold: int = 4, explore_floor: float = 0.05):
        seen, self.sources = set(), []
        for u in base_urls:
            u = u.rstrip("/")
            if u and u not in seen:
                seen.add(u)
                self.sources.append(Source(u))
        if not self.sources:
            raise ValueError("at least one CDN base url is required")
        self.clock, self.rng = clock, rng or random.Random()
        self.alpha, self.breaker_threshold, self.explore_floor = alpha, breaker_threshold, explore_floor

    # -- selection ---------------------------------------------------------
    def pick(self, exclude: Iterable[Source] = ()) -> Optional[Source]:
        excl = set(map(id, exclude))
        cands = [s for s in self.sources if id(s) not in excl]
        if not cands:
            return None
        now = self.clock()
        live = [s for s in cands if s.cooldown_until <= now]
        if not live:                      # everything cooling down: use the one that recovers first
            return min(cands, key=lambda s: s.cooldown_until)
        known = [s.rate for s in live if s.rate]
        optimistic = max(known) if known else 1.0   # unmeasured CDNs get a fair first try
        w = [(s.rate or optimistic) ** 2 for s in live]
        floor = max(w) * self.explore_floor
        w = [max(x, floor) for x in w]
        return self.rng.choices(live, weights=w, k=1)[0]

    # -- feedback ----------------------------------------------------------
    def start(self, s: Source) -> None:
        s.inflight += 1

    def cancel(self, s: Source) -> None:
        s.inflight = max(0, s.inflight - 1)

    def finish(self, s: Source, nbytes: int, seconds: float) -> None:
        s.inflight = max(0, s.inflight - 1)
        s.ok += 1
        s.bytes += nbytes
        s.consecutive_errors = 0
        sample = nbytes / max(seconds, 1e-3)
        s.rate = sample if s.rate is None else (1 - self.alpha) * s.rate + self.alpha * sample

    def fail(self, s: Source) -> None:
        s.inflight = max(0, s.inflight - 1)
        s.bad += 1
        s.consecutive_errors += 1
        if s.consecutive_errors >= self.breaker_threshold:
            s.trips += 1
            s.cooldown_until = self.clock() + min(60.0, 2.0 * (2 ** min(s.trips, 5)))
            s.consecutive_errors = 0

    def snapshot(self) -> List[dict]:
        return [s.snapshot() for s in self.sources]
