"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # 12 slots, faster; used when main fails or its breaker is open
    "max_attempts": 3,               # per model: P(3 x 503 at 20%) = 0.8%, extra load ~1.24x
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 1000,            # gateway concurrency cap (C)
    "tenant_rate_per_s": 1000.0,     # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 1000,            # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}

# Backoff shape. Baseline TTFT p95 is ~170 ms against an 800 ms SLO, so two
# jittered retries must fit in roughly 600 ms: base 50 ms, cap 250 ms.
BACKOFF_BASE_S = 0.05
BACKOFF_CAP_S = 0.25


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. Exponential backoff with full jitter, capped at BACKOFF_CAP_S so
    retries alone never blow the TTFT SLO; retry-after is honoured as a floor.
    (429 is not retryable in is_retryable, so that branch only matters if the
    choice in REPORT B3 is reversed.)
    """
    if retry_after_s is not None:
        # The provider told us when capacity is back: never come earlier than
        # that (it would only burn another call), add a little jitter so all
        # throttled requests do not return in the same instant.
        return retry_after_s + rng.uniform(0.0, BACKOFF_BASE_S)
    # Full jitter (AWS): sleep = U(0, min(cap, base * 2^attempt)).
    return rng.uniform(0.0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** attempt)))


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying?

    Only transient server-side failures: 502 (broken stream), 503 (overloaded /
    down), 504 (timeout). Other 4xx are deterministic: the same request fails
    the same way. 429 is not retried here: retry-after is >= 1 s, which alone
    breaks the 800 ms TTFT SLO (see REPORT B3), so we fail fast instead.
    """
    return status in (502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (exactly one probe goes through) -> closed on success / open on failure.
    While open, allow() is False and the gateway goes straight to the fallback
    model instead of spending attempts on a model that is down."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0            # consecutive failures while closed
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.lock = threading.Lock()  # allow/record are called from many threads

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at < self.reset_s:
                    return False          # fail fast -> gateway goes to fallback
                self.state = "half_open"  # cool-down over: let exactly one probe through
                self.probe_in_flight = True
                return True
            # half_open: one probe is already testing the model, keep the rest away
            if not self.probe_in_flight:
                self.probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_in_flight = False
                return
            if self.state == "half_open":
                self._open()              # probe failed: back to open for another reset_s
                return
            if self.state == "closed":
                self.failures += 1
                if self.failures >= self.failure_threshold:
                    self._open()
            # already open: late failures from requests admitted earlier change nothing

    def _open(self) -> None:
        self.state = "open"
        self.opened_at = now()
        self.failures = 0
        self.probe_in_flight = False


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()

    def allow(self) -> bool:
        return True


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    TODO: shed on CONFIG["max_inflight"] and/or on latency."""
    return False


def now() -> float:
    return time.monotonic()
