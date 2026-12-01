# M25.1 — Test ledger (parent re-runs; child reports are not trusted until re-run)

| Scope | Command (UV_CACHE_DIR=/tmp/autowork-uv-cache) | Result | Who |
|---|---|---|---|
| L1a | pytest broker + workspace_agent + agent_sessions + host_sessions | 991 passed | parent |
| L1a PG | broker postgres | 3 passed | child |
| L1b | tasks/broker/sessions | 155 passed; PG tasks engine+broker 11 passed | parent |
| L1c | vitest tasks/ + tsc | 124 passed; tsc clean | parent |
| L0b | typst compiler/publication/edition render | 94 passed; real render 1 passed | parent |
| L0a | research ctx/external effects/bridge/advisor/editorial/gateway | 1185 passed, 1 skipped; PG external effects + VT + editorial gate 163 passed | parent |
| L2b | sessions/broker/interrupt/recovery/effects | 807 passed; PG sessions + effects 138 passed | parent |
| Integration (314b793d) | full backend unit (excl. tests/integration) | 9878 passed, 36 skipped, 2 env-flaky failed | parent |
| Integration PG | effects, tasks engine, broker, sessions, VT, editorial gate | 192 passed | parent |
| Integration frontend | vitest full + tsc | 1291/1292 first run (1 flaky under load), clean re-run; tsc clean | parent |
Not run: live providers, browser journeys, real CLI sessions, deploy.
