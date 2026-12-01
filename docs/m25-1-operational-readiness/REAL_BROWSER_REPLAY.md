# M25.1 — Real browser replay journal

## Deployment (2026-12-01, authorised by the owner for replays)
- Pre-state: main 5744a06f, stack up 17-42 h; alembic 0032; agent_sessions 15 (7 closed/7 lost/1 failed, none active), investigation_tasks 13, jobs 150 (148 succeeded/2 failed); no running job.
- Rollback images tagged `cti-bulletin-{backend,worker,job-recovery,frontend,analysis-worker}:pre-m25-1`.
- Local fast-forward merge main <- m25-1/integration (6aae9a5c). NOT pushed.
- Orphaned idle pytest processes from finished agent sandboxes (PIDs 2562708 2567994 2627955 2650960, worktree l1b) stopped; unrelated to the user's processes.
- Built backend/worker/job-recovery/frontend (analysis-worker image untouched: no change to its Dockerfile), `scripts/host-agent.sh stop` (no active session) then `make up` (host-agent start + compose up --build --wait, compose.models.yaml override auto-detected: backend still on metaharness-models).
- Post-state: all cti-bulletin services healthy; alembic 0032 (no migration); same data counts; host agent running; `task.get` present in the deployed broker.

## Replay R1 — real Codex session from the UI (2026-12-01, deployed 6aae9a5c)
Browser steps (no SQL/API): open subject Homeland Justice -> open the running investigation 356be3c1 -> Plan et tâches -> select task "Cartographie et chronologie de l'infrastructure" (ready) -> "Attribuer à Codex" (handoff v1) -> tab "Agent et messages" -> "Ouvrir la session Codex CLI" (capability probe attested confinement). Session b6b2874b started, task running v4 fence 1. Screenshots m251-replay-0{1..5}-*.png (repo root, untracked).
Read-only check on a historical completed task: result ref {kind:file, revision_id} now renders full content + sha256 + "Non probant avant vérification" (UI-84 PASS_REAL for reading).
RESULT: FAIL. After ~14 min the session went `lost` (close_reason lease_expired) and the task `blocked` (v5, fence 2). Facts:
- task events: assigned 16:53:29, lease_acquired 16:53:48, lease_renewed 16:53:50 (only ONE renewal), lease_expired 17:08:16 (UTC).
- host agent journal (local time): from 17:55:05 every 20 s "session lease keepalive transport failed ... error=RelayOutcomeUnknown" (retry every 5 s after a 15 s timeout) until the lease was presumed expired.
- backend: only two completed POST tool-calls (200) at 16:54:10; nothing completed again until 17:08:09 (409 x3 after expiry); at 17:08:15 an ASGI exception VersionConflictError "Tool invocation version changed" for an `evidence.get` invocation that the L2b cascade had just moved to needs_review.
- 7 earlier sessions in this DB are also `lost` with lease_expired (2026-11-27..30): the starvation of the keepalive heartbeat is very probably PRE-EXISTING (relay serialises POSTs; a long tool call blocks the heartbeat) but it has not been proven that no M25.1 change worsens it.
Side effect on the owner's data: task "Cartographie et chronologie de l'infrastructure" is now `blocked` (v5); to be unblocked by the owner or via the UI. No result was produced or submitted.

## Replay R2 — after the R1 lock-order fix (deployed 616aecc0, 2026-12-01 ~22:12 local)
Task restored through the UI ("Reprendre"), re-assigned to Codex, session 6442c063 opened.
RESULT: FAIL again (same signature). One renewal (21:14:09 UTC), then lease_expired at 21:28:30 (~14 min), session lost, task blocked v9. Evidence:
- pg_locks sampled every 10 s: `lockwaits=0` over 58 samples => NOT a PostgreSQL lock wait. The R1 lock-order/FK work did not touch the real cause (it fixed real self-wait cycles found by tests, but is not the incident cause).
- No tool_invocations row created at all during the window (calls never reached persistence).
- Backend log: between 21:14:10 and 21:28:28 only UI GETs (37) were completed and NO httpx call to the host agent was logged; at 21:28:29-30 everything completes at once (6x400 heartbeats, 3x409 tool-calls, UI GETs, workspace-agent calls). Host journal: after the 21:14:09 heartbeat the relay logs no `relay_request` (neither the keepalive's 22:15:09 heartbeat nor the model's autowork_vt_relationships call); keepalive: RelayOutcomeUnknown every 20 s.
- Model's last output: `autowork_vt_relationships` (domain bootcamptg.org, communicating_files) in_progress. Run 1: evidence.get and task.get timed out at 300 s.
=> Working hypothesis: the HOST AGENT process (relay + HTTP server share one process, 2 threads) is blocked for the whole window and unblocks when the CLI session is killed at lease expiry. Live sampling of the host agent threads/syscalls during a third run is in /tmp/m251_sample.txt (see below).
