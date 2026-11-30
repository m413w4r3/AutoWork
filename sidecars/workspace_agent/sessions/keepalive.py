"""Host-side renewal of the backend task lease while a CLI run is alive (M25-F7a).

A long operator run may not call the ``task.heartbeat`` MCP tool itself, so the
backend's 180 s task lease expires under a working agent and the sweep blocks a
live task.  This module is the pure loop the host supervisor runs beside the
CLI: it renews the lease at a bounded interval through the same signed task
command the model would use, and stops as soon as the process ends, the
supervisor closes the session, or the backend refuses the renewal.

A *typed refusal* (the backend's conditional heartbeat matched no row: expired
lease, stale fence or status version, closed session) is final and ends the
loop.  A *transport failure* (relay timeout, connection loss, unreadable or
otherwise unknown outcome) proves nothing about the lease, so it is retried at
a short bounded interval.  The retries stop once the lease is presumed
expired -- ``lease_seconds`` after the last provable renewal -- and are safe in
between: every attempt is a fresh conditional heartbeat executed against the
database clock (ADR-0011 D3), so a request whose outcome was unknown can never
resurrect a lease PostgreSQL already considers expired; it is refused instead.

It owns no authority.  The supervisor signs the request with the session secret
it already holds and sends it through the existing broker relay, so the backend
applies exactly the same fence, lease and session checks as a model heartbeat.
Nothing here can change task status, write a result or extend a lease past the
configured TTL.

Normative source: ADR-0011 D3 (conditional heartbeat, 409 on expiry) and D7
(session signature).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from enum import StrEnum

LOGGER = logging.getLogger("autowork.workspace_agent.sessions.lease")

# ``run_lease_keepalive`` returns one of these: a clean stop (process exit,
# close, interrupt, supervisor stop) or a refused renewal that must not be
# retried.
KEEPALIVE_STOPPED = "stopped"
KEEPALIVE_REFUSED = "refused"

# A failed attempt (a heartbeat call that timed out at 15 s, for example) is
# followed by this short pause before the next one.  It is a plain bounded
# interval, not an ever-growing backoff: a lower bound also caps how long a
# short relay stall can hide a renewal.
KEEPALIVE_RETRY_SECONDS = 5.0


class HeartbeatOutcome(StrEnum):
    """What one heartbeat attempt proved about the lease.

    ``RENEWED`` is a provable 2xx renewal.  ``REFUSED`` is the backend's typed
    refusal (or a local fact making a renewal impossible): the loop ends.
    ``TRANSIENT`` is a transport failure or an unknown outcome: nothing is
    proven, so the loop retries while the lease is presumed alive.
    """

    RENEWED = "renewed"
    REFUSED = "refused"
    TRANSIENT = "transient"


def run_lease_keepalive(
    *,
    interval_seconds: float,
    lease_seconds: float,
    heartbeat: Callable[[], HeartbeatOutcome],
    stop: threading.Event,
    retry_seconds: float | None = None,
    wait: Callable[[float], bool] | None = None,
    clock: Callable[[], float] | None = None,
    log: logging.Logger | None = None,
) -> str:
    """Renew once immediately, then every ``interval_seconds`` until stopped.

    ``heartbeat`` classifies one attempt; the caller logs the typed reason.  A
    ``REFUSED`` outcome ends the loop immediately: a late heartbeat can never
    resurrect an expired lease, so retrying would only busy-loop against a
    closed door.  A ``TRANSIENT`` outcome is retried after ``retry_seconds``,
    but never once ``lease_seconds`` have elapsed since the last proven
    renewal: at that point the lease must be presumed expired and the loop
    reports ``KEEPALIVE_REFUSED``.

    ``wait`` is injectable so tests can simulate the clock without sleeping;
    production uses ``stop.wait``, which lets a close or process exit wake the
    loop promptly -- including during a retry pause.  ``clock`` defaults to
    ``time.monotonic`` and is injectable for the same reason.
    """
    if interval_seconds <= 0:
        raise ValueError("the lease keepalive interval must be positive")
    if lease_seconds <= 0:
        raise ValueError("the lease keepalive lease duration must be positive")
    retry = KEEPALIVE_RETRY_SECONDS if retry_seconds is None else retry_seconds
    if retry <= 0:
        raise ValueError("the lease keepalive retry interval must be positive")
    waiter = stop.wait if wait is None else wait
    now = time.monotonic if clock is None else clock
    active_log = LOGGER if log is None else log
    beats = 0
    failures = 0
    # The backend bound this lease just before it posted the binding; starting
    # the expiry window here is therefore a lower bound of the true expiry.
    last_renewed_at = now()
    while not stop.is_set():
        if now() - last_renewed_at >= lease_seconds:
            active_log.info(
                "lease keepalive refused after %d renewed lease(s): the lease is presumed "
                "expired after %d consecutive transport failure(s)",
                beats,
                failures,
            )
            return KEEPALIVE_REFUSED
        attempted_at = now()
        outcome = heartbeat()
        if outcome is HeartbeatOutcome.RENEWED:
            beats += 1
            failures = 0
            # The renewal happened during the call: the attempt start is a
            # conservative (never later than the true renewal) window origin.
            last_renewed_at = attempted_at
            if waiter(interval_seconds):
                break
        elif outcome is HeartbeatOutcome.REFUSED:
            active_log.info("lease keepalive refused after %d renewed lease(s)", beats)
            return KEEPALIVE_REFUSED
        else:
            # Transient by contract: a transport failure or an unknown outcome
            # proves nothing.  The retry is safe because the next attempt is a
            # fresh conditional heartbeat that the backend refuses once the
            # database clock says the lease expired.
            failures += 1
            active_log.info(
                "lease keepalive transport failure %d; retrying in %.1fs",
                failures,
                retry,
            )
            if waiter(retry):
                break
    active_log.info("lease keepalive stopped after %d renewed lease(s)", beats)
    return KEEPALIVE_STOPPED


__all__ = [
    "KEEPALIVE_REFUSED",
    "KEEPALIVE_RETRY_SECONDS",
    "KEEPALIVE_STOPPED",
    "HeartbeatOutcome",
    "run_lease_keepalive",
]
