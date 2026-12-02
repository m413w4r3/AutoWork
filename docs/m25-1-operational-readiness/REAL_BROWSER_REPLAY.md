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

## R3 — cause identifiée et correctif (2026-12-01/02, orchestrateur #2)
- Cause (mesurée par l'agent R3, cProfile sur l'enquête 356be3c1) : régression L0a (e22bdba4) — `_replace_sample_references` faisait un `re.sub` par alias et par champ (~1,10 M d'appels, >170-300 s). Ancien code 5744a06f : 9,15 s ; corrigé : ~13 s sous profil. NON mesuré hors profil par l'orchestrateur : `GET /operator/context` exige le scope OPERATOR_CLIENT (403 via le proxy UI), donc la preuve passe par le rejeu réel.
- Correctif commité 7906cdc6 (m25-1/integration), mergé dans main a4d7e98b (merge, pas ff : main avait un commit docs en plus). Revue Luna xhigh (1 tour, agent 0eb97c60) : 3 réserves traitées (alias tardifs : re-filtrage des findings avec l'ensemble final de références ; état frais avant le rejeu d'idempotence post-build ; échec de reprise du verrou operation-prefix = fail closed). Défaut propre trouvé par l'orchestrateur : le rédacteur était construit avant l'ajout des identifiants du prompt -> reconstruit après. Les tests ajoutés pour ces deux points ne discriminent PAS (ils passent aussi avec l'ancien ordre dans le scénario testé) : couverture de non-régression seulement.
- Tests rejoués par l'orchestrateur sur le code final : unitaire complet 9901 passed / 36 skipped / 1 failed (test_real_sidecar_ack_of_queued_instruction_is_refused, flaky de worktree ; 26 passed dans le checkout main) ; Postgres 205 passed (9 fichiers dont test_lease_revalidation_postgres).
- Redéploiement a4d7e98b : images pre-r3 taguées, build, host agent restart, `make up`; tous services healthy; alembic 0032; aucun travail actif avant l'arrêt.

## Replay R4 (deployed a4d7e98b)
- Tâche e9ab5a32 rétablie par l'UI (Reprendre -> Attribuer à Codex -> Ouvrir la session Codex CLI) via chrome-devtools (le profil Playwright est tenu par un Chrome orphelin de l'orchestrateur précédent, non tué).
- Session d170eed1 ouverte 23:46:43 local (21:46:43Z) ; lease_acquired + lease_renewed immédiat. Suite : voir ci-dessous.
RESULT R4: PASS pour la perte de bail (OP-lease). Session d170eed1 ouverte 23:46:43 (local), renouvellements de bail toutes les ~60 s sans interruption (aucun trou observé sur 33 min, soit ~2,3x le seuil des 14 min de R1/R2), ~73 appels d'outils persistés (contre 0 en R1/R2), result_submitted à 00:19:26 sans correction manuelle de fence/version, session fermée (submitted), tâche `awaiting_review` (UI : « En revue », « décision requise »). Le résultat est visible dans la carte (Résultats et preuves) : fichier results/relationship-reconstruction-2026-12-02.md, sha256 49347aceb784…c046df, révision rev-608598c6…, provenance produced_by_this_session, « Non probant avant vérification » / « En attente de revue ».
NON FAIT (volontairement) : ni « Accepter le résultat » ni « Demander des modifications » (décision du propriétaire ; le second tour « Demander une modification -> version 2 » reste donc à rejouer). Contenu du fichier non relu/évalué par l'orchestrateur : qualité du résultat NON évaluée. Latence du GET /operator/context non mesurée directement (scope OPERATOR_CLIENT) ; seule la preuve indirecte (appels d'outils persistés + baux renouvelés) est établie.
