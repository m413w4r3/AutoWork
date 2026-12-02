# M25.1 — Comparaison de qualité

Date : 2026-12-02 (orchestrateur #4). Code : main@78948909 (local, non poussé) ; déployé : 84fffe2e.
Règle : chaque ligne renvoie à une preuve du journal (`REAL_BROWSER_REPLAY.md`, `TEST_LEDGER.md`, `TASK_REGISTRY.md`, `ACCEPTANCE_MATRIX.md`). Aucune qualité éditoriale du contenu n'a été évaluée par l'orchestrateur.

## Ce qui a changé pour l'opérateur (avant -> après), avec niveau de preuve

| Sujet | Avant M25.1 | Après | Preuve | Niveau |
|---|---|---|---|---|
| Soumission d'un résultat de tâche | corrections manuelles de fence/version, baux perdus | renouvellements ~60 s, 74 appels persistés, soumission sans correction, second tour OK | REAL_BROWSER_REPLAY R4/R4b | RÉEL |
| Lecture du résultat | messages remplacés / état ambigu | révision + SHA + provenance affichés | REAL_BROWSER_REPLAY R1/R4b ; ACCEPTANCE OP05 | RÉEL |
| Latence contexte opérateur (régression R3) | régression perf | corrigée | TASK_REGISTRY R3 | RÉEL (rejeu) |
| Latence GET enquête 356be3c1 | 3,9-4,5 s (baseline antérieure inconnue) | 4,0-4,3 s mesurés après déploiement 84fffe2e ; correctif PERF mergé NON déployé, non re-mesuré | TASK_REGISTRY PERF-1/1b/2 | MESURE AVANT SEULEMENT |
| Aperçu dossier Bridge, suivi Bridge, fiche échantillon | absent | PASS_OFFLINE | ACCEPTANCE L2.4/L2.5/L3.5 | OFFLINE |
| Tâche humaine courte, findings humains | impossible depuis l'UI | PASS_OFFLINE, non déployé | ACCEPTANCE L7 | OFFLINE |
| Captures opérateur illustrant l'Avis | absent | PASS_OFFLINE | ACCEPTANCE « Captures opérateur » | OFFLINE |
| Pagination sélecteur de preuves (UI-31) | limite | déployé, PASS_OFFLINE | ACCEPTANCE L8 | OFFLINE |

## Analyse technique (échantillons, YARA, réseau)
- Statique : FLOSS 3.1.1, CAPA 9.4.0 (via paquet, signatures synthétiques), SMDA 4.5.0 reproduits sur fixtures hors production ; échecs typés (L4.1). L'image analysis-worker n'a pas été reconstruite : rien de tout cela n'est attesté en runtime. Preuve : HANDOFF « MAJ finale #3 », ACCEPTANCE L4.
- YARA réel (L5) : BLOCKED. Sur 356be3c1 : 8 associations d'échantillons, 6 acquis en `review_candidate`, 2 sans échantillon acquis ; qualification humaine requise. Aucune règle scannée. Preuve : ACCEPTANCE L5, TASK_REGISTRY L5/L6-state.
- Réseau/Suricata (L6) : NOT_APPLICABLE, 0 observation PCAP pour 356be3c1. Aucun rejeu fabriqué.

## Qualité éditoriale
Non évaluée. Aucun Avis ni Note existants n'ont été touchés. Les parités Typst, blocs riches et contrôle PDF de L8 n'ont pas été vérifiés dans cette clôture (ACCEPTANCE L8 PARTIAL).

## Limites de cette comparaison
Baseline de latence inconnue ; pas de comparaison A/B sur contenu analyste ; tests offline = preuve de code, pas de comportement réel ; flaky connus : `test_real_sidecar_ack_of_queued_instruction_is_refused`, `test_subprocess_caps_each_stream_while_producing_many_megabytes`.
