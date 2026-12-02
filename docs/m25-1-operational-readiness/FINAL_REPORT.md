# M25.1 — Rapport final (orchestrateur #4, 2026-12-02)

Code : main@78948909 (local, RIEN n'est poussé) ; déployé : 84fffe2e ; alembic réel : 0033.

> Addendum 2026-12-03 : état à jour (0034 appliquée, images redéployées, Ghidra persistant, analysis-worker reconstruit) dans `HANDOVER_2026-12-03.md`. Le texte ci-dessous est l'état du 2026-12-02.

## Trois verdicts séparés (aucun n'est acquis)

### GO OPÉRATEUR — NON ACQUIS (PARTIEL, preuve réelle sur le cœur)
- Preuve réelle (navigateur/instance réelle) : OP01-OP07 PASS_REAL (REAL_BROWSER_REPLAY R4/R4b ; ACCEPTANCE).
- Seulement offline : L2.4, L2.5, L3.5, L7 (T1/T2/F1/F2), captures opérateur, L8 UI-31 ; récupération Bridge (L2c) jamais rejouée en réel. Aucun de ces lots n'a de rejeu navigateur réel.
- Bloquants : migration 0034 non appliquée (décision propriétaire) -> F1/F2 et PERF non déployés ; latence GET enquête 356be3c1 ≈ 4 s non corrigée en production ; A11 (opérateur DeepSeek) non implémenté ; tâche e9ab5a32 `awaiting_review` laissée au propriétaire.

### GO ANALYSE TECHNIQUE — NON ACQUIS
- L4 PARTIAL : Office et L4.1 mergés/déployés côté backend, mais image analysis-worker non reconstruite -> non disponibles en runtime ; Ghidra non activé (GHIDRA_ENABLED=false).
- L5 BLOCKED (qualification humaine des 6 candidats `review_candidate` requise ; aucune règle scannée). L6 NOT_APPLICABLE (0 PCAP). Voir ACCEPTANCE.

### GO QUALITÉ ÉDITORIALE — NON ACQUIS
- Qualité du contenu non évaluée ; L8 PARTIAL (pagination déployée ; blocs riches, parité Typst, contrôle PDF non vérifiés). Avis v5 et Notes existantes non touchés.

## Livré dans cette session (preuves : TASK_REGISTRY, TEST_LEDGER)
- DEP-3 déploiement groupé L8 + Office + L4.1 : 4 services healthy, alembic 0033 inchangé.
- PERF : profil Luna (4,3 s/4,9 s dans `current_restricted_sample_state`, conditionnel) ; correctif mergé (revue xhigh OK avec réserve mineure ; régression découverte par la suite complète, corrigée) ; suite 10013 + 1 flaky, PG 136.
- T1/T2 (tâche humaine courte) et F1/F2 (findings humains + migration 0034) mergés : suite 10014 + 1 flaky, PG 189 + 184, vitest 1312, tsc.
- Répétition non destructive de la 0034 sur copie de la sauvegarde (REAL_BROWSER_REPLAY) : upgrade ~2 s, downgrade protégé, tables réelles vides, verrou ACCESS EXCLUSIVE bref.

## Défauts trouvés par le parent (et pas par les enfants)
Régression PERF (`uow.blobs` sans blob), régression F2 (libellé dupliqué), têtes de migration codées en dur dans 2 tests, tests PG non lancés par les enfants (DNS). Les enfants sur- ou sous-déclarent : toujours rejouer.

## Décisions en attente du propriétaire
1. Appliquer la 0034 sur la base réelle (sauvegarde pre-0034-20261202-2043 prête, images construites) puis redéployer ; 2. rebuild de l'image analysis-worker (Office/L4.1) ; 3. GHIDRA_ENABLED dans .env ; 4. enquête de TEST pour rejeu navigateur réel de L2.4/L2.5/L7/L8/captures ; 5. migration 0033 (drop/recreate de 2 CHECK) déjà appliquée ; 6. e9ab5a32 ; 7. qualification humaine des échantillons pour L5.

## Non vérifié
Tout rejeu navigateur des lots offline ; latence après PERF ; test de concurrence du verrou 0034 (seconde revue Luna xhigh c9ae4982 : OK avec réserves MINEUR, course fermée par la sémantique PostgreSQL, non testée en concurrence) ; tests contre fournisseurs réels (aucun appel live dans cette session).
