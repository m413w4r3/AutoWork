# M25.1 — Task registry

Base SHA: 5744a06ffa0f8b6008a1f8d771ef41e5fea3dce8 (main, clean at start). main untouched; all work on local branches m25-1/*, nothing pushed/merged.
Orchestrator: Claude Sonnet 5.5. Children: codex/gpt-6-luna via Paseo. DeepSeek profile exists, unused.
Env note: children repeatedly reported the test env as unusable; `UV_CACHE_DIR=/tmp/autowork-uv-cache uv run --python 3.12 pytest` works and must be given in every prompt. Frontend worktrees need node_modules symlinked to the main checkout (vitest `--configLoader runner`).

| ID | Lot | Task | Branch | Status |
|----|-----|------|--------|--------|
| S-L0a/b/c, S-L1a/b, S-L2a | scouts | read-only traces | – | DONE (see ROOT_CAUSES) |
| L0a | L0.3 P0 | Bridge context restricted-sample guard + envelope-TLP ceiling in consume | m25-1/l0a-bridge-sample-guard | impl + parent re-run 794 green + PG 157 (agent); Luna xhigh review R-L0a running; UNCOMMITTED |
| L0b | L0.2 | Typst: pinned binary in make test-backend, tmp-dir preflight in check-typst.sh, binary path+sha logged once | m25-1/l0b-typst-determinism | parent re-run 94 green + real render green; lineage change REJECTED & reverted (process-local dict); UNCOMMITTED |
| L1a | L1.2 UI-80 | task.get + lease_fence in heartbeat/submit; interrupt gate; manifest idem key by digest | m25-1/l1a-task-get | COMMITTED 628c7672; parent re-run 991 green; PG broker 3 (agent); Luna review found 2 blockers, fixed |
| L1c | L1.4 UI-84 | DeclaredResultContent revision_id + sha mismatch + explicit states | m25-1/l1c-result-render | parent re-run 124 vitest + tsc green; first pass rejected (replaced messages), fixed; UNCOMMITTED |
| L1b | L1.3 UI-83 | typed/validated file result refs at submit | m25-1/l1b-typed-result-ref | running (Luna xhigh) |
| L2b | L2.2 UI-77 | interrupt cascade: refuse new advisor when interrupt requested; RUNNING invocations of dead sessions -> needs_review; claim on recovery | m25-1/l2b-interrupt-cascade | running (Luna xhigh) |
| Queue | L2.3-2.5 Bridge recovery/context visibility, L3 collecte, L4 REV, L5 YARA P09, L6 réseau, L7, L8 | | | not started |

Known pre-existing defects (not from M25.1): `make lint-backend` 11 findings, `make typecheck-backend` 6 errors in unrelated files; leftover container yara_signator_postgres_testing (not ours).


## Update 2026-12-01 (late)
Integration m25-1/integration @314b793d contains L0a, L0b, L1a, L1b, L1c, L2b + 2 integration fix commits (see HANDOFF.md). Scouts done: S-L2c, S-L5a, S-L3a. In flight: L5a (m25-1/l5a-p09-feature-id). Queue: L2c-1 (explicit irrecoverable decision + label coherence), L2c-2 (pre-send context visibility UI-50), L3 PCAP phase, L3 sample sheet (re-scout), L4, L6, L7, L8.

## Update 2026-12-02 (orchestrateur #2)
| R3 | perf contexte opérateur + ordre transaction/verrou | m25-1/integration 7906cdc6 -> main a4d7e98b (merge), déployé | DONE : tests rejoués (unit 9901 pass + 1 flaky connu ; PG 205 pass), revue Luna xhigh 1 tour (3 réserves traitées), rejeu réel R4 PASS (35 renouvellements, 74 appels, soumission sans correction) |
Reste (priorité) : second tour « Demander une modification » (décision propriétaire), L2c-3, L2.4 UI-50, L2.5, L3.5, L4, L5, L6, L7, L8, docs ACCEPTANCE_MATRIX / QUALITY_COMPARISON / FINAL_REPORT / OPERATOR_GUIDE. Aucun verdict GO acquis.
Scratch : Chrome Playwright orphelin (PID 586126, profil mcp-chrome-3e318b4) bloque l'outil playwright ; utiliser chrome-devtools. main a 5bd661b1/0e94e462 (docs) au-dessus de a4d7e98b. Non poussé.

## Update 2026-12-02 (orchestrateur #4)
| DEP-3 | Déploiement groupé L8 (UI-31) + L4 Office (backend) + L4.1 (échecs typés) | main@84fffe2e ; images de retour `:pre-l8-l4` ; build backend/worker/job-recovery/frontend, `up -d --no-build --wait` | DONE : 4 services healthy, alembic 0033 inchangé (aucune migration), symboles présents (route evidence-observations, office.inspect dans confined_analysis.py, analysis_subprocess dans worker). analysis-worker NON reconstruit -> office.inspect / L4.1 non disponibles en runtime. |
| PERF-1 | latence GET /api/investigations/356be3c1 | mesure navigateur (onglet Paseo) | 4,22 / 4,00 / 4,34 s pour 655 888 o (3 mesures) : inchangé vs 3,9-4,5 s relevées avant déploiement. Profilage Luna lancé (602f61aa), lecture seule. |
| A11-S | scout L7 DeepSeek | agent 1b2913f8 | DONE : aucun profil opérateur DeepSeek dans AutoWork (adapters codex_cli/claude_code seuls ; alias --model transmis sans preuve de provider) ; finding.propose/revise absents du manifeste host (host_operator.py:182). A11 = NOT_IMPLEMENTED/NOT_TESTED, hors périmètre de cette clôture. |
| PERF-1b | profil Luna 602f61aa (lecture seule, 84fffe2e) | | DONE : chemin lent (conditionnel, échantillons omis) 4,3 s/4,9 s dans current_restricted_sample_state (research_context_builder.py:3769) : 256 résumés, 510 SQL, 259 lectures MinIO, 620 505 collect_aliases ; chemin court 0,3-0,6 s. Régression L3.5 NON établie (baseline inconnue). Correctif : lot PERF agent 17b74cf3, branche m25-1/perf-restricted-sample-state (revue xhigh obligatoire). |
| L7-T1 | tâche humaine courte `ready_for_human` (backend) | m25-1/l7-t1-human-task 38947d78 | agent 49abcee6 ; parent : 55 tests ciblés + PG engine 9 verts ; suite complète en cours (/tmp/t1-full.log) ; non mergé |
| L7-T2 | UI tâche humaine | m25-1/l7-t2-human-task-ui (base T1) | agent e6d34ed1 en cours |
| L7-T1/T2 merge | | main@18564bd4 | MERGÉ localement. Tests parent : T1 backend 10008 passed + 2 flaky connus (passent isolés), PG engine 9 ; T2 vitest 1307, tsc OK. NON déployé. Risque noté : « Je prends » direct utilise created_by.actor_id (pas d'ID demandeur dans l'API identité). Statut ACCEPTANCE : PASS_OFFLINE seulement. |
| L7-F1 | écriture finding par analyste humain (backend) | m25-1/l7-f1-analyst-findings, agent b0d46528 | en cours ; revue Luna xhigh 1 tour obligatoire |
| PERF-2 | optimisation current_restricted_sample_state | m25-1/perf-restricted-sample-state 676244cf -> main | MERGÉ. Revue xhigh 915febca : OK avec réserve mineure (couverture >256 lignes/collision de hash). Parent : régression trouvée par la suite complète (2 tests test_investigation_service ; cause racine uow.blobs consulté sans blob à lire, corrigée 676244cf par agent 503f4017) ; rejeu : suite 10013 passed + 1 flaky connu, PG 136, ciblés 396+. NON déployé ; latence réelle NON re-mesurée (à faire après déploiement). |
| L5/L6-state | inventaire lecture seule 356be3c1 (status `running`) | PG, comptages uniquement | L6 NOT_APPLICABLE (0 PCAP) ; L5 BLOCKED (6 échantillons acquis `review_candidate`, qualification humaine requise ; 2 associations sans échantillon). Voir ACCEPTANCE_MATRIX. Aucune donnée réelle modifiée. |
| L7-F1 | écriture finding par analyste humain + migration 0034 | m25-1/l7-f1-analyst-findings (0e5465b5, +0a22daf9/67636408 têtes de migration en tests, +1646c1f2 LOCK TABLE au downgrade) | Parent : suite complète 10011 passed + 2 flaky connus ; PG 189 + migrations 181. Revue Luna xhigh b0219409 : NON -> 1 MAJEUR (course downgrade 0034, corrigé 1646c1f2) + MINEUR tests (agent 192e2fdb en cours). Non mergé ; migration 0034 non appliquée en réel (sauvegarde + build migrate à prévoir). |
| L7-F2 | formulaire UI findings | m25-1/l7-f2-findings-ui (base F1), agent d63dfa5a | en cours |
| L7-F1 merge | | main (voir git rev-parse) c0ec907d mergé | MERGÉ. Rejeu parent final : suite 10014 passed + 1 flaky connu ; PG 184 (human findings + migrations). Revue xhigh b0219409 : 1 MAJEUR (course downgrade) corrigé 1646c1f2 ; MINEUR tests couverts par c0ec907d. Pas de seconde revue du correctif (changement d'une ligne LOCK TABLE, testé). NON déployé : migration 0034 à appliquer (sauvegarde + build migrate). |
| L7-F2 merge | formulaire findings UI | m25-1/l7-f2-findings-ui (5cd6176b + b53420d1 fix collision libellé) -> main@78948909 | MERGÉ. Régression F2 trouvée par parent (InvestigationTab.test : libellé dupliqué) corrigée dans le code, assertion intacte. Parent : vitest 1312 (--maxWorkers=4 ; sans limite le test 1001 observations dépasse 5 s sous charge) + tsc OK. Limite : l'API de lecture n'expose pas l'auteur des findings historiques. |
| DEP-4 | déploiement PERF + L7 T1/T2/F1/F2 + migration 0034 | sauvegarde ~/autowork-backups/pre-0034-20261202-2043.sql.gz ; images :pre-l7-perf | build en cours |
| MIG-0034-REH | répétition non destructive 0034 | Postgres éphémère (supprimé) + image migrate@78948909 | DONE : voir REAL_BROWSER_REPLAY ; production toujours 0033 ; en attente de décision propriétaire |
| REV-LOCK | seconde revue xhigh du verrou downgrade | agent c9ae4982 | OK avec réserves MINEUR (pas de test de concurrence) |
| DEP-4 | déploiement migration 0034 + PERF + L7 | BLOQUÉ : refus du classificateur d'actions + décision propriétaire ; images construites, sauvegarde prête | EN ATTENTE |
