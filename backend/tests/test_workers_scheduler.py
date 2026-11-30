"""Worker scheduler wiring for passive periodic jobs.

The investigation lease and host-session sweep runs in the backend process,
which has the host socket mount. The worker continues to enqueue unrelated
periodic jobs.
"""

from __future__ import annotations

import pytest

from cti_app.workers import scheduler


class _Sender:
    def __init__(self) -> None:
        self.sent = 0

    def send(self) -> None:
        self.sent += 1


def _install_senders(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Sender]:
    senders = {
        name: _Sender()
        for name in (
            "recover_abandoned_jobs",
            "dispatch_editorial_proposal_impacts",
            "sweep_expired_editorial_drafts",
        )
    }
    for name, sender in senders.items():
        monkeypatch.setattr(scheduler, name, sender)
    return senders


def test_run_once_enqueues_worker_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    senders = _install_senders(monkeypatch)

    scheduler.run_once()

    assert all(sender.sent == 1 for sender in senders.values())


def test_worker_scheduler_has_no_host_session_sweep_sender() -> None:
    assert not hasattr(scheduler, "sweep_expired_investigation_leases")
