"""Adaptive concurrency: find how many simultaneous connections the path can use.

A small hill-climber. It ramps connection count up while goodput keeps rising,
settles at the knee, then periodically probes slightly higher. Errors/timeouts
trigger a multiplicative back-off (like TCP's AIMD) so we never hammer a CDN
into throttling us.

Pure logic with an injectable clock so it can be unit-tested deterministically.
"""

from __future__ import annotations

import asyncio
from typing import Callable


class AdaptiveLimiter:
    RAMP, HOLD, PROBE = "ramp", "hold", "probe"

    def __init__(self, start: int = 8, minimum: int = 2, maximum: int = 256,
                 ramp_gain: float = 1.08, probe_gain: float = 1.04,
                 probe_every: int = 6, settle_ticks: int = 1, plateau_patience: int = 2):
        self.minimum, self.maximum = minimum, maximum
        self.plateau_patience, self._flat = plateau_patience, 0
        self.limit = float(max(minimum, min(start, maximum)))
        self.ramp_gain, self.probe_gain = ramp_gain, probe_gain
        self.probe_every, self.settle_ticks = probe_every, settle_ticks

        self.phase = self.RAMP
        self.best = 0.0              # best goodput seen at best_limit
        self.best_limit = self.limit
        self._settle = settle_ticks  # ticks to ignore after a change (ramp-up transient)
        self._hold_ticks = 0
        self._probe_from = self.limit

        self.inflight = 0
        self._cond: asyncio.Condition | None = None

    # ---- slot management (used by workers) --------------------------------
    def _c(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    @property
    def target(self) -> int:
        return max(self.minimum, int(self.limit))

    async def acquire(self) -> None:
        c = self._c()
        async with c:
            while self.inflight >= self.target:
                await c.wait()
            self.inflight += 1

    async def release(self) -> None:
        c = self._c()
        async with c:
            self.inflight -= 1
            c.notify_all()

    async def _wake(self) -> None:
        c = self._c()
        async with c:
            c.notify_all()

    # ---- control loop (pure) ---------------------------------------------
    def _set(self, value: float) -> None:
        self.limit = float(max(self.minimum, min(self.maximum, value)))
        self._settle = self.settle_ticks

    def on_tick(self, goodput: float, error_rate: float = 0.0) -> None:
        """Feed one measurement window. goodput in bytes/s, error_rate in [0,1]."""
        if error_rate > 0.10:                       # CDN is pushing back: back off hard
            self._set(self.limit * 0.7)
            self.phase, self.best, self.best_limit = self.HOLD, 0.0, self.limit
            self._hold_ticks = 0
            return

        if self._settle > 0:                        # let connections spin up before judging
            self._settle -= 1
            return

        if self.phase == self.RAMP:
            if goodput > self.best * self.ramp_gain:
                self.best, self.best_limit = goodput, self.limit
                self._flat = 0
                self._set(self.limit * 1.5 + 1)
                if self.limit >= self.maximum:
                    self.phase = self.HOLD
            else:
                self._flat += 1                     # one flat reading can be noise; need two
                if self._flat >= self.plateau_patience:
                    self._set(self.best_limit)      # plateau: fall back to the knee
                    self.phase, self._hold_ticks, self._flat = self.HOLD, 0, 0

        elif self.phase == self.HOLD:
            self.best = max(self.best * 0.9, goodput)   # let stale peaks decay
            self._hold_ticks += 1
            if self._hold_ticks >= self.probe_every and self.limit < self.maximum:
                self.phase = self.PROBE
                self._probe_from = self.limit
                self.best, self.best_limit = goodput, self.limit
                self._set(self.limit + max(2.0, self.limit * 0.15))

        else:  # PROBE
            if goodput > self.best * self.probe_gain:   # more connections still pay off
                self.best, self.best_limit = goodput, self.limit
                self._set(self.limit + max(2.0, self.limit * 0.15))
                if self.limit >= self.maximum:
                    self.phase, self._hold_ticks = self.HOLD, 0
            else:
                self._set(self._probe_from)             # no gain: undo the probe
                self.phase, self._hold_ticks = self.HOLD, 0

    async def run(self, sample: Callable[[], tuple], interval: float = 1.0) -> None:
        """sample() -> (bytes_total, ok_requests_total, failed_requests_total)."""
        last_b, last_ok, last_bad = sample()
        loop = asyncio.get_running_loop()
        last_t = loop.time()
        while True:
            await asyncio.sleep(interval)
            b, ok, bad = sample()
            now = loop.time()
            dt = max(now - last_t, 1e-6)
            done = (ok - last_ok) + (bad - last_bad)
            err = ((bad - last_bad) / done) if done else 0.0
            self.on_tick((b - last_b) / dt, err)
            last_b, last_ok, last_bad, last_t = b, ok, bad, now
            await self._wake()
