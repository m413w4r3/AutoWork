# AutoWork — documentation authority index

Updated for coding agents, 2026-12-03. This index is **navigation and
precedence**, not an assertion that every historical statement or currently
deployed environment was revalidated. Review actual code, schemas, runtime
capabilities, migration state and tests before asserting operational behavior.

## Precedence and classification

An `AGENTS.md` is an instruction for scoped coding work, not a database schema,
G2 approval or CTI evidence. Enforced permissions and server-side guards
cannot be relaxed by any document. For architectural decisions, use accepted
ADRs and current versioned contracts/migrations, reconciled with current code
and tests. When these disagree, **stop and report the conflict**; do not
silently pick the most convenient text. Operator decisions and versioned
observations are canonical only in their authorized application stores.

- `ACTIVE_AUTHORITATIVE`: current scope-specific decision or agent instruction;
  still subject to actual tested implementation and security controls.
- `ACTIVE_REFERENCE`: useful current-oriented explanation/playbook; check
  endpoints, versions and live status against code before acting.
- `HISTORICAL`: dated run, proposal, deprecated workflow or prior configuration;
  never normative for current mutations.
- `OBSOLETE_CONFIRMED`: legacy instruction, duplicate, or superseded plan
  with no current runtime dependency found during a focused reference audit;
  removed only with a Git-history recovery pointer.
- `EXTERNAL_REFERENCE`: provider documentation external to this repository,
  version-specific and non-normative for AutoWork domain behavior.
- `UNREVIEWED`: other material not explicitly assessed here; **not** an
  authorization, normative contract or reason to bypass current code.

## Active authoritative decisions and instructions

| Scope | Document | Status |
|---|---|---|
| Repo-wide coding policy | [`../AGENTS.md`](../AGENTS.md) | ACTIVE_AUTHORITATIVE |
| Backend incl. schema policy | [`../backend/AGENTS.md`](../backend/AGENTS.md) | ACTIVE_AUTHORITATIVE |
| Frontend | [`../frontend/AGENTS.md`](../frontend/AGENTS.md) | ACTIVE_AUTHORITATIVE |
| Discovery code ownership | [`../backend/src/cti_app/application/discovery/AGENTS.md`](../backend/src/cti_app/application/discovery/AGENTS.md) | ACTIVE_AUTHORITATIVE (scoped) |
| ORM module ownership | [`../backend/src/cti_app/infrastructure/database/models/AGENTS.md`](../backend/src/cti_app/infrastructure/database/models/AGENTS.md) | ACTIVE_AUTHORITATIVE (scoped) |
| Repository module ownership | [`../backend/src/cti_app/infrastructure/database/repositories/AGENTS.md`](../backend/src/cti_app/infrastructure/database/repositories/AGENTS.md) | ACTIVE_AUTHORITATIVE (scoped) |
| Frozen baseline / additive C2 migration | [`adr/ADR-0007-frozen-baseline-and-c2-migration.md`](adr/ADR-0007-frozen-baseline-and-c2-migration.md) | ACTIVE_AUTHORITATIVE |
| Optional BRIEF Editorial Enrichment | [`adr/ADR-0009-brief-editorial-enrichment.md`](adr/ADR-0009-brief-editorial-enrichment.md) | ACTIVE_AUTHORITATIVE (amends ADR-0008 point 4) |
| Editorial workshop contracts | [`adr/ADR-0010-editorial-workshop-contracts.md`](adr/ADR-0010-editorial-workshop-contracts.md) | ACTIVE_AUTHORITATIVE (Accepted 2026-11-21; amended 2026-11-22) |
| G2 context budget | [`adr/ADR-0012-context-budget-no-longer-enforced.md`](adr/ADR-0012-context-budget-no-longer-enforced.md) | ACTIVE_AUTHORITATIVE (owner decision 2026-11-30) |
| Exact DB DDL | [`../backend/migrations/versions/0001_baseline.py`](../backend/migrations/versions/0001_baseline.py) and [`0002_c2_experiments.py`](../backend/migrations/versions/0002_c2_experiments.py) | VERSIONED_CODE; inspect before any change |

`0001_baseline` is frozen. `0002_c2_experiments` is additive and handles only
the explicitly validated pre-existing states described in ADR-0007. Never
assume all installations are empty; never run live migration/downgrade without
separate approval and state/backup preflight.

## Active references (read when the task requires them)

| Topic | Entry points | Status |
|---|---|---|
| Production and publication | [`workflow.md`](workflow.md), [`production.md`](production.md), [`model_conversations.md`](model_conversations.md) | ACTIVE_REFERENCE |
| CTI contracts, governance and API | [`investigation_contracts.md`](investigation_contracts.md), [`investigation_governance.md`](investigation_governance.md), [`investigation_api.md`](investigation_api.md) | ACTIVE_REFERENCE |
| Bridge advisor consultation preflight | [`advisor_preflight_catalog.md`](advisor_preflight_catalog.md) | ACTIVE_REFERENCE; reconcile with advisor code and G2/TLP guards |
| CTI tools and loop | [`investigation_agent_loop.md`](investigation_agent_loop.md), [`investigation_operations.md`](investigation_operations.md), [`investigation_local_tools.md`](investigation_local_tools.md), [`investigation_rule_tools.md`](investigation_rule_tools.md), [`investigation_vt_tools.md`](investigation_vt_tools.md) | ACTIVE_REFERENCE; verify versions |
| Operator-led workflows | [`operations/operator-playbook-medium.md`](operations/operator-playbook-medium.md) | ACTIVE_REFERENCE; verify deployment |
| Disk capacity and safe Docker cleanup | [`operations/disk-capacity.md`](operations/disk-capacity.md) | ACTIVE_REFERENCE; capacity probe availability depends on host/MinIO access |
| M24 November fresh start and guarded local reset | [`operations/november-fresh-start.md`](operations/november-fresh-start.md) | ACTIVE_REFERENCE; reset requires separate authorization and disposable data |
| Operator CTI skill bundle | [`operations/operator-skills.md`](operations/operator-skills.md) | ACTIVE_REFERENCE; describes eleven guides and staging/validation scripts; runtime discovery and behavioral validation still require runtime verification |
| Coding orchestration | [`operations/paseo-agent-orchestration.md`](operations/paseo-agent-orchestration.md) | ACTIVE_REFERENCE (recommended setup, not verified host config) |
| Host CLI spike (Codex/Claude operators) | [`operations/host-cli-spike-2026-11.md`](operations/host-cli-spike-2026-11.md) | ATTESTED host facts (2026-11-23); resume/live-instruction and production close-cleanup remain UNPROVEN |
| Source collection | [`source_collection_and_evidence.md`](source_collection_and_evidence.md) | ACTIVE_REFERENCE; older workflow statements may be historical |
| M16 acquisition engine | [`m16/ACQUISITION_ENGINE.md`](m16/ACQUISITION_ENGINE.md) | ACTIVE_REFERENCE; verify configuration and deployment capabilities against code |
| Editorial workshop design and acceptance | [`design/atelier-editorial/ARCHITECTURE.md`](design/atelier-editorial/ARCHITECTURE.md), [`TICKETS.md`](design/atelier-editorial/TICKETS.md), [`UX-SPEC.md`](design/atelier-editorial/UX-SPEC.md), [`GLOSSARY.md`](design/atelier-editorial/GLOSSARY.md), [`ACCEPTANCE.md`](design/atelier-editorial/ACCEPTANCE.md) | ACTIVE_REFERENCE; `ACCEPTANCE.md` is the M23 traceability target checked by `backend/tests/test_editorial_acceptance_traceability.py` |
| Investigation workshop design and host runner (M24/M24.1) | [`design/investigation-workshop/SESSION-RUNNER.md`](design/investigation-workshop/SESSION-RUNNER.md), [`WORKSPACE-AGENT.md`](design/investigation-workshop/WORKSPACE-AGENT.md), [`BROKER-RELAY-EGRESS.md`](design/investigation-workshop/BROKER-RELAY-EGRESS.md), [`INSTRUCTION-DELIVERY.md`](design/investigation-workshop/INSTRUCTION-DELIVERY.md), [`COCKPIT-F4.md`](design/investigation-workshop/COCKPIT-F4.md), [`GLOSSARY.md`](design/investigation-workshop/GLOSSARY.md) | ACTIVE_REFERENCE for implementers; `BROKER-RELAY-EGRESS.md` is normative for the delivered network model (netns without route, entrypoint forwarder, broker UDS relay, CONNECT egress); `INSTRUCTION-DELIVERY.md` supersedes the former SESSION-RUNNER instruction-queue "Known gap"; `COCKPIT-F4.md` records delivered lots and the F7a/F7b split; see "Superseded passages" below |
| VT fake-provider capability report | [`operations/m24-1-vt-fake-capabilities.md`](operations/m24-1-vt-fake-capabilities.md) | ACTIVE_REFERENCE; fake-provider evidence only, no live VT call, credential or quota claim |
| Other accepted ADRs | [`adr/`](adr/) | ACTIVE_REFERENCE unless expressly superseded; dated decisions must be interpreted in sequence |

## Current deployment snapshot

The dated observations in [the 2026-12-03 handover](m25-1-operational-readiness/HANDOVER_2026-12-03.md) report Alembic head `0034_investigation_finding_author` and active Ghidra flags (`GHIDRA_ENABLED=true`, `NATIVE_ANALYSIS_ENABLED=true`, `NATIVE_ANALYSIS_PROVIDER=ghidra_mcp`). Its initial deployment row records images built from `main@0404acca`; a later addendum reports redeployment from `d0f69d99`. It does **not** establish `main@62295449` as the deployed SHA; that SHA is the base of this documentation update. Compose and Settings retain disabled defaults: `compose.yaml` uses false/false/none ([lines 288–297](../compose.yaml)), and `config.py` defaults to false/false/none ([lines 600–613](../backend/src/cti_app/config.py)). Treat these as dated observations, not a live runtime check.

## Dated workshop and readiness snapshots

| Scope | Documents | Status |
|---|---|---|
| M24 reports and captures | [`m24/FINAL-REPORT.md`](m24/FINAL-REPORT.md), [`m24/M24-1-FINAL-REPORT.md`](m24/M24-1-FINAL-REPORT.md), [`m24/M24-2-FINAL-REPORT.md`](m24/M24-2-FINAL-REPORT.md), [`m24/M24-3-CONSOLIDATION-REPORT.md`](m24/M24-3-CONSOLIDATION-REPORT.md), [`m24/M24-2-CAPTURES.md`](m24/M24-2-CAPTURES.md) | HISTORICAL |
| M25 operational workshop | [`m25-operational-workshop/OPERATOR_GUIDE.md`](m25-operational-workshop/OPERATOR_GUIDE.md), [`m25-operational-workshop/FINAL_REPORT.md`](m25-operational-workshop/FINAL_REPORT.md), [`m25-operational-workshop/ACCEPTANCE_MATRIX.md`](m25-operational-workshop/ACCEPTANCE_MATRIX.md) | HISTORICAL (M25) |
| M25.1 daily use and handover | [`m25-1-operational-readiness/DAILY_USE.md`](m25-1-operational-readiness/DAILY_USE.md), [`m25-1-operational-readiness/HANDOVER_2026-12-03.md`](m25-1-operational-readiness/HANDOVER_2026-12-03.md) | ACTIVE_REFERENCE; recorded SHAs are dated observations |
| M25.1 readiness snapshots | [`m25-1-operational-readiness/CAPABILITY_MATRIX.md`](m25-1-operational-readiness/CAPABILITY_MATRIX.md), [`m25-1-operational-readiness/ACCEPTANCE_MATRIX.md`](m25-1-operational-readiness/ACCEPTANCE_MATRIX.md), [`m25-1-operational-readiness/REAL_BROWSER_REPLAY.md`](m25-1-operational-readiness/REAL_BROWSER_REPLAY.md) | HISTORICAL snapshots |

## Superseded passages (M24.1 documentation alignment, 2026-11-23)

These statements remain as dated design context where they are useful, but they are **not**
current contracts; the delivered model, code and tests take precedence:

- `design/investigation-workshop/SESSION-RUNNER.md`: every slirp4netns /
  `--disable-host-loopback` / `host_network_unsafe` / `AUTOWORK_BACKEND_URL` statement is
  superseded by `design/investigation-workshop/BROKER-RELAY-EGRESS.md` and the M24.1
  implementation (netns with only `lo` and no route, trusted entrypoint forwarder to the host
  CONNECT proxy, shim over the per-session broker UDS relay). The instruction-queue
  "Known gap" is superseded by `design/investigation-workshop/INSTRUCTION-DELIVERY.md`.
- `design/investigation-workshop/WORKSPACE-AGENT.md`: invariant 1 is amended by the M24.1
  session exception (the supervisor opens the loopback relay/proxy connections; the sandboxed
  CLI has no direct outbound path and no backend URL).
- `adr/ADR-0011-investigation-workshop-coordination.md` D7: the 2026-11-23 addendum records the
  broker socket, the per-run secret re-arm, and the accepted/bounded residue that the
  sandboxed CLI can read the D7 secret.
- `design/investigation-workshop/COCKPIT-F4.md`: `0030_note_content_blocks` does not exist;
  `0029_note_anchor_identity` carries both the anchor identity and `content_blocks`. The
  2026-11-23 snapshot recorded F7a steps 1–11 delivered and F7b steps 12–24 open. **Status update (2026-12-03): F7b is closed**, based on the 1–24 run in `m24/M24-1-FINAL-REPORT.md` and the 32-step runs reported by M24-2/M24-3; the Make target `test-investigation-browser` remains present. These reports document synthetic providers/adapters, not live provider calls.

## Historical documents and intentional deletions

The 2026-10-23 coding-agent cleanup deleted these non-authoritative files
(after checking known link consumers) so agents cannot apply their obsolete
instructions. They remain recoverable from Git history at
[the pre-cleanup commit](https://github.com/m413w4r3/AutoWork/tree/1e825f84f08e806df495fc17c937ab19ba696b4c):

- `docs/agent/CONTRACT.md`: obsolete M2/M3 migration directions.
- `docs/operations/operator-sessions-config.md`: Nimbalyst-specific launcher.
- `docs/operations/investigation-supervised-first-run.md`: obsolete initial reset.
- `docs/operations/operator-led-investigation-design.md`: early design snapshot.
- `docs/brief_workflow.md`: superseded AW-008 workflow.
- `.agents/skills/caveman/` and `skills-lock.json`: obsolete style skill.

**Retained historical evidence**: `operations/run12-editorial-closure-2026-10-22.md`
and dated run journals/incidents/ADRs. They document earlier states, not
instructions for current mutations. Do not delete CTI evidence/incident
records solely because they are historical. Dated design documents are
historical by default unless superseded or explicitly accepted.

## Pre-Mission-00 removal sweep (2026-10-23)

**Scope:** 98 tracked `docs/` files on
[`2b3df6d286cc364a17e1d5072f3b1248bd836394`](https://github.com/m413w4r3/AutoWork/tree/2b3df6d286cc364a17e1d5072f3b1248bd836394).
Ten files were deleted after checking known in-repo text references.
Any previously cited paths in retained journals were replaced with
immutable Git-history links or active source/ADR pointers. This is **not**
proof that no external/private consumer exists.

| Removed path (relative to `docs/`) | Why removed |
|---|---|
| `Architecture.txt` | Obsolete technology outline duplicating root README/accepted ADRs |
| `retex_01.md` | Orphaned Pandoc version output, not a retrospective |
| `design/09-invariant-thresholds.example.md` | Unused `CHOOSE_ME` example superseded by the frozen thresholds decision |
| `design/2026-10-05-plan-corrections-rendu-cti.md` | Stale executable work plan superseded by later run records and current code |
| `design/2026-10-12-baseline-collapse-live-db-note.md` | Legacy mutable-baseline/restamp playbook superseded by ADR-0007 |
| `design/2026-10-12-multibatch-composition-deployment-note.md` | Legacy migration/deployment instructions superseded by ADR-0007 |
| `design/2026-10-12-dead-code-audit.md` | Completed one-off code-removal candidate list (Git history remains) |
| `design/2026-10-12-dead-code-removals.md` | Completed removal log/candidate rationale (Git history remains) |
| `design/2026-10-12-deliverable-inspection-audit.md` | Exploratory feasibility plan replaced by `design/2026-10-12-pdf-inspection-api.md` and code |
| `design/extraction-wire-format-recovery.md` | Superseded actionable recovery plan; current parser code + retained dated audit remain |

See [the design index](design/README.md) for retained contracts vs historical
audit evidence. **Do not delete** run journals, SHA-bearing observations,
ADR decisions or migration files merely for age. Obsolete instructions in
retained dated journals are still historical **data**, not steps to execute.

Other docs may remain `UNREVIEWED`: this pass checked the candidate
documents and known in-repo text references, not every file's runtime
consumer or every private archive. A focused review after Mission 00 may
identify further safe deletions, but must preserve the evidence needed to
understand Run12.

## Agent skills

Six narrowly triggered, on-demand workflows live in `.agents/skills/`:
`autowork-context-handoff`, `autowork-ralph-gate`,
`autowork-run-audit`, `autowork-bridge-dossier-review`,
`autowork-cti-evidence-gate`, `autowork-typst-parity`.
Claude Code discovers symlinks to these same skills from `.claude/skills/`
when supported by its installed version; no duplicated skill bodies.
Follow the [Paseo coding orchestration guide](operations/paseo-agent-orchestration.md)
for profiles, Luna high/xhigh delegation and fresh context.

## Curated engineering skills

Seven pinned, adapted Matt Pocock skills are listed in
[the local skills index](../.agents/skills/README.md): `code-review`,
`diagnosing-bugs`, `to-tickets`, `implement-spec`, `retro`,
`domain-modeling` and `writing-for-agents`. They supplement, not
supersede, AutoWork's CTI governance and accepted ADRs. They only become
available in an agent session that loads the corresponding project files.

## External references

- [Codex custom subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents) — EXTERNAL_REFERENCE.
- [Claude Code memory and AGENTS.md](https://code.claude.com/docs/en/memory) — EXTERNAL_REFERENCE.
- [Claude Code subagents](https://code.claude.com/docs/en/sub-agents) — EXTERNAL_REFERENCE.
- [Paseo orchestration](https://paseo.sh/docs/orchestration) — EXTERNAL_REFERENCE.

## Safety note for future missions

The local Mission 00 audit (`RUN12_LIVE_AUDIT.md`,
`BRIDGE_INPUT_COMPLETENESS.csv`, `LIMITS_REGISTER.csv`, etc.) is **not**
present in the reviewed `main` tree at the stated base SHA. It may exist in
private archives or worktrees. Treat its status as UNKNOWN, not PASS. Do not
launch mutating phases B/L/A/T as a consequence of this docs cleanup.
