"""Host-side renewal of the backend task lease while a CLI run is alive (M25-F7a).

A long operator run may not call the ``task.heartbeat`` MCP tool itself, so the
backend's 180 s task lease expires under a working agent and the sweep blocks a
live task.  This module is the pure loop the host supervisor runs beside the
CLI: it renews the lease at a bounded interval through the same signed task
command the model would use, and stops as soon as the process ends, the
supervisor closes the session, or the backend refuses the renewal.

It owns no authority.  The supervisor signs the request with the session secret
it already holds and sends it through the existing broker relay, so the backend
applies exactly the same fence, lease and session checks as a model heartbeat.
Nothing here can change task status, write a result or extend a lease past the
configured TTL; a zero-row heartbeat is a typed refusal that ends the loop.

Normative source: ADR-0011 D3 (conditional heartbeat, 409 on expiry) and D7
(session signature).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

LOGGER = logging.getLogger("autowork.workspace_agent.sessions.lease")

# ``run_lease_keepalive`` returns one of these: a clean stop (process exit,
# close, interrupt, supervisor stop) or a refused renewal that must not be
# retried.
KEEPALIVE_STOPPED = "stopped"
KEEPALIVE_REFUSED = "refused"


def run_lease_keepalive(
    *,
    interval_seconds: float,
    heartbeat: Callable[[], bool],
    stop: threading.Event,
    wait: Callable[[float], bool] | None = None,
    log: logging.Logger | None = None,
) -> str:
    """Renew once immediately, then every ``interval_seconds`` until stopped.

    ``heartbeat`` returns ``True`` when the backend renewed the lease and
    ``False`` for every refusal or transport failure (the caller logs the typed
    reason).  A refusal ends the loop immediately: a late heartbeat can never
    resurrect an expired lease, so retrying would only busy-loop against a
    closed door.

    ``wait`` is injectable so tests can simulate the clock without sleeping;
    production uses ``stop.wait``, which lets a close or process exit wake the
    loop promptly.
    """
    if interval_seconds <= 0:
        raise ValueError("the lease keepalive interval must be positive")
    waiter = stop.wait if wait is None else wait
    active_log = LOGGER if log is None else log
    beats = 0
    while not stop.is_set():
        if not heartbeat():
            active_log.info("lease keepalive refused after %d renewed lease(s)", beats)
            return KEEPALIVE_REFUSED
        beats += 1
        if waiter(interval_seconds):
            break
    active_log.info("lease keepalive stopped after %d renewed lease(s)", beats)
    return KEEPALIVE_STOPPED


__all__ = [
    "KEEPALIVE_REFUSED",
    "KEEPALIVE_STOPPED",
    "run_lease_keepalive",
]
