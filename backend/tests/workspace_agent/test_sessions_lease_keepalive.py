"""M25-F7a oracles: the host supervisor renews the task lease while the CLI lives.

The keepalive reuses the model's ``task.heartbeat`` path: the supervisor signs
the same task command with the session secret and sends it through the existing
broker relay. These oracles drive the loop with a simulated clock so no test
sleeps for a real lease interval.

Normative source: ADR-0011 D3 (conditional heartbeat, 409 on expiry) and D7
(session signature). Every test is offline and rootless.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

import pytest
from sidecars.workspace_agent.sessions import catalog, shim
from sidecars.workspace_agent.sessions.keepalive import run_lease_keepalive

from tests.workspace_agent.sessions_support import (
    INVESTIGATION_ID,
    PREPARE_KEY,
    SECRET,
    SESSION_ID,
    START_KEY,
    TASK_ID,
    fake_script,
    get_session,
    hang_script,
    post_session,
    prepare_payload,
    running_session_agent,
    wait_for_state,
    wait_until,
    write_fake_script,
)

BIND_KEY = "m25-f7a-bind-0001"
LEASE_SECONDS = 3
LEASE_FENCE = 8
TASK_STATUS_VERSION = 4
TASK_PATH = f"/api/investigations/{INVESTIGATION_ID}/tasks/{TASK_ID}/commands"


def test_keepalive_renews_n_times_on_a_simulated_clock() -> None:
    stop = threading.Event()
    beats: list[int] = []

    def heartbeat() -> bool:
        beats.append(len(beats) + 1)
        if len(beats) == 3:
            stop.set()
        return True

    reason = run_lease_keepalive(
        interval_seconds=60.0,
        heartbeat=heartbeat,
        stop=stop,
        wait=lambda _seconds: False,
    )

    assert reason == "stopped"
    assert beats == [1, 2, 3]


def test_keepalive_does_not_send_when_the_renewal_is_refused() -> None:
    stop = threading.Event()
    beats: list[int] = []

    def heartbeat() -> bool:
        beats.append(len(beats) + 1)
        return False

    reason = run_lease_keepalive(
        interval_seconds=60.0,
        heartbeat=heartbeat,
        stop=stop,
        wait=lambda _seconds: False,
    )

    assert reason == "refused"
    assert beats == [1], "a refused renewal must never loop or force a retry"


def _record_beat(beats: list[int]) -> bool:
    beats.append(len(beats) + 1)
    return True


def test_keepalive_never_beats_when_it_starts_stopped() -> None:
    stop = threading.Event()
    stop.set()
    beats: list[int] = []

    reason = run_lease_keepalive(
        interval_seconds=60.0,
        heartbeat=lambda: _record_beat(beats),
        stop=stop,
        wait=lambda _seconds: False,
    )

    assert reason == "stopped"
    assert beats == []


def test_keepalive_wait_controls_the_stop_point() -> None:
    stop = threading.Event()
    beats: list[int] = []

    def wait(_seconds: float) -> bool:
        return True

    reason = run_lease_keepalive(
        interval_seconds=1.0,
        heartbeat=lambda: _record_beat(beats),
        stop=stop,
        wait=wait,
    )

    assert reason == "stopped"
    assert beats == [1]


@pytest.mark.parametrize("interval", [0.0, -1.0])
def test_keepalive_refuses_a_non_positive_interval(interval: float) -> None:
    with pytest.raises(ValueError):
        run_lease_keepalive(
            interval_seconds=interval,
            heartbeat=lambda: True,
            stop=threading.Event(),
        )


# ---------------------------------------------------------------------------
# Integration: a real agent, the real broker relay, a fake loopback backend
# ---------------------------------------------------------------------------


class _LeaseBackendHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        backend = cast(_LeaseBackend, self.server)
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length)
        with backend.lock:
            backend.requests.append(
                {
                    "path": self.path,
                    "headers": {name.lower(): value for name, value in self.headers.items()},
                    "body": body,
                }
            )
        with backend.lock:
            status = backend.status
            response = backend.body
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class _LeaseBackend(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _LeaseBackendHandler)
        self.requests: list[dict[str, object]] = []
        self.status = 200
        self.body = json.dumps(
            {
                "task": {
                    "status": "running",
                    "status_version": TASK_STATUS_VERSION,
                    "lease_fence": LEASE_FENCE,
                },
                "event": None,
                "replayed": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        self.lock = threading.Lock()

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host!s}:{int(port)}"

    def count(self) -> int:
        with self.lock:
            return len(self.requests)

    def bodies(self) -> list[dict[str, object]]:
        with self.lock:
            requests = list(self.requests)
        return [json.loads(cast(bytes, entry["body"])) for entry in requests]


@pytest.fixture
def lease_backend(monkeypatch: pytest.MonkeyPatch):
    backend = _LeaseBackend()
    thread = threading.Thread(target=backend.serve_forever, name="lease-fake-backend", daemon=True)
    thread.start()
    monkeypatch.setenv("AGENT_SESSIONS_BROKER_BACKEND_URL", backend.url)
    monkeypatch.delenv("AUTOWORK_SESSIONS_LEASE_KEEPALIVE_SECONDS", raising=False)
    try:
        yield backend
    finally:
        backend.shutdown()
        backend.server_close()
        thread.join(5)


def _prepare(client, running, workspace_id: str):
    return post_session(client, running, "/v1/sessions", prepare_payload(workspace_id), PREPARE_KEY)


def _start(client, running):
    return post_session(client, running, f"/v1/sessions/{SESSION_ID}/start", {}, START_KEY)


def _bind(
    client,
    running,
    *,
    fence: int = LEASE_FENCE,
    status_version: int = TASK_STATUS_VERSION,
    lease_seconds: int = LEASE_SECONDS,
    key: str = BIND_KEY,
):
    return post_session(
        client,
        running,
        f"/v1/sessions/{SESSION_ID}/lease",
        {
            "lease_fence": fence,
            "task_status_version": status_version,
            "lease_seconds": lease_seconds,
        },
        key,
    )


def test_bind_lease_renews_through_the_signed_relay_until_the_process_exits(
    session_base: Path, lease_backend: _LeaseBackend
) -> None:
    with running_session_agent(session_base) as running, running.client() as client:
        workspace_id = running.ensure_workspace(client)
        assert _prepare(client, running, workspace_id).status_code == 200
        write_fake_script(
            running,
            fake_script(
                [
                    {"op": "emit", "event": {"type": "started"}},
                    {"op": "sleep", "seconds": 3.0},
                    {"op": "exit", "code": 0},
                ]
            ),
        )
        assert _start(client, running).status_code == 200

        bound = _bind(client, running)
        assert bound.status_code == 200, bound.text
        assert bound.json() == {
            "accepted": True,
            "lease_fence": LEASE_FENCE,
            "task_status_version": TASK_STATUS_VERSION,
        }

        wait_until(lambda: lease_backend.count() >= 2, timeout=10.0)
        for entry in lease_backend.requests:
            assert entry["path"] == TASK_PATH
            body = cast(bytes, entry["body"])
            document = json.loads(body)
            assert document == {
                "command": "heartbeat",
                "expected_status_version": TASK_STATUS_VERSION,
                "lease_fence": LEASE_FENCE,
            }
            headers = cast(dict[str, str], entry["headers"])
            assert headers["x-autowork-agent-session"] == SESSION_ID
            assert headers["idempotency-key"].startswith("m25h-")
            # The supervisor signs exactly the shim's D7 message with the
            # same session secret; the relay forwarded it unchanged.
            expected = shim.sign_request(
                SECRET,
                method="POST",
                path=entry["path"],
                session_id=SESSION_ID,
                body=body,
                idempotency_key=headers["idempotency-key"],
                timestamp=int(headers["x-autowork-agent-timestamp"]),
            )
            assert headers["x-autowork-agent-signature"] == expected

        wait_for_state(client, running, "awaiting_instruction", timeout=15.0)
        settled = lease_backend.count()
        time.sleep(1.5)
        assert lease_backend.count() == settled, "no renewal may outlive the CLI process"


def test_keepalive_stops_after_the_backend_refuses_the_renewal(
    session_base: Path, lease_backend: _LeaseBackend
) -> None:
    lease_backend.status = 409
    lease_backend.body = json.dumps(
        {"detail": {"code": "lease_expired"}}, separators=(",", ":")
    ).encode("utf-8")
    with running_session_agent(session_base) as running, running.client() as client:
        workspace_id = running.ensure_workspace(client)
        assert _prepare(client, running, workspace_id).status_code == 200
        write_fake_script(running, hang_script())
        assert _start(client, running).status_code == 200

        assert _bind(client, running).status_code == 200
        wait_until(lambda: lease_backend.count() >= 1, timeout=10.0)
        time.sleep(1.5)
        assert lease_backend.count() == 1, "a refused renewal must never loop or force a retry"

        stopped = post_session(
            client,
            running,
            f"/v1/sessions/{SESSION_ID}/interrupt",
            {"reason": "test cleanup"},
            "m25-f7a-interrupt-0001",
        )
        assert stopped.status_code == 200, stopped.text
        wait_for_state(client, running, "stopped", "lost", "failed")


def test_no_renewal_is_sent_before_the_session_is_running(
    session_base: Path, lease_backend: _LeaseBackend
) -> None:
    with running_session_agent(session_base) as running, running.client() as client:
        workspace_id = running.ensure_workspace(client)
        assert _prepare(client, running, workspace_id).status_code == 200
        assert get_session(client, running, f"/v1/sessions/{SESSION_ID}").json()["state"] == (
            "ready"
        )

        assert _bind(client, running).status_code == 200
        time.sleep(1.5)
        assert lease_backend.count() == 0, "a non-running session never renews a lease"

        closed = post_session(
            client,
            running,
            f"/v1/sessions/{SESSION_ID}/close",
            {"reason": "test cleanup"},
            "m25-f7a-close-0001",
        )
        assert closed.status_code == 200, closed.text


def test_bind_lease_is_idempotent_and_refuses_a_terminal_session(
    session_base: Path, lease_backend: _LeaseBackend
) -> None:
    with running_session_agent(session_base) as running, running.client() as client:
        workspace_id = running.ensure_workspace(client)
        assert _prepare(client, running, workspace_id).status_code == 200

        first = _bind(client, running)
        assert first.status_code == 200, first.text
        replay = _bind(client, running)
        assert replay.status_code == 200, replay.text
        assert replay.json() == first.json()

        conflict = _bind(client, running, fence=LEASE_FENCE + 1)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"] == "idempotency_conflict"

        closed = post_session(
            client,
            running,
            f"/v1/sessions/{SESSION_ID}/close",
            {"reason": "test cleanup"},
            "m25-f7a-close-0002",
        )
        assert closed.status_code == 200, closed.text
        refused = _bind(client, running, key="m25-f7a-bind-terminal")
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"] == "session_state_conflict"
        assert lease_backend.count() == 0


def test_a_model_heartbeat_between_keepalive_beats_is_a_separate_renewal(
    session_base: Path, lease_backend: _LeaseBackend
) -> None:
    with running_session_agent(session_base) as running, running.client() as client:
        workspace_id = running.ensure_workspace(client)
        assert _prepare(client, running, workspace_id).status_code == 200
        write_fake_script(running, hang_script())
        assert _start(client, running).status_code == 200
        assert _bind(client, running).status_code == 200
        wait_until(lambda: lease_backend.count() >= 1, timeout=10.0)

        # The model's tool call uses its own ``mcp.v1`` key and the same body
        # shape. The supervisor must not deduplicate or suppress it.
        model_key = shim.client_key(
            SESSION_ID,
            "task.heartbeat",
            {
                "investigation_id": INVESTIGATION_ID,
                "task_id": TASK_ID,
                "expected_status_version": TASK_STATUS_VERSION,
                "lease_fence": LEASE_FENCE,
                "nonce": "model-heartbeat-1",
            },
        )
        model_body = catalog.canonical_json_bytes(
            {
                "command": "heartbeat",
                "expected_status_version": TASK_STATUS_VERSION,
                "lease_fence": LEASE_FENCE,
            }
        )
        timestamp = int(time.time())
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "autowork-session-shim/1",
            "Idempotency-Key": model_key,
            "X-AutoWork-Agent-Session": SESSION_ID,
            "X-AutoWork-Agent-Timestamp": str(timestamp),
            "X-AutoWork-Agent-Signature": shim.sign_request(
                SECRET,
                method="POST",
                path=TASK_PATH,
                session_id=SESSION_ID,
                body=model_body,
                idempotency_key=model_key,
                timestamp=timestamp,
            ),
        }
        response = shim.UnixHttpTransport(str(running.session_dir() / "ipc" / "broker.sock")).send(
            method="POST",
            path=TASK_PATH,
            headers=headers,
            body=model_body,
            timeout=10.0,
        )
        assert response.status == 200, response.body

        keys = {
            cast(dict[str, str], entry["headers"])["idempotency-key"]
            for entry in lease_backend.requests
        }
        assert model_key in keys
        assert len(keys) >= 2, "the model heartbeat and the keepalive are distinct requests"
        # The keepalive continues after the model's own renewal.
        before = lease_backend.count()
        wait_until(lambda: lease_backend.count() > before, timeout=10.0)

        stopped = post_session(
            client,
            running,
            f"/v1/sessions/{SESSION_ID}/interrupt",
            {"reason": "test cleanup"},
            "m25-f7a-interrupt-0002",
        )
        assert stopped.status_code == 200, stopped.text
        wait_for_state(client, running, "stopped", "lost", "failed")
