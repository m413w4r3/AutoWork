# M25.1 — Matrice d’acceptation

Date de rédaction : 2026-12-02  
SHA de base de ce worktree : `703ef333d57342ea4d4c24463c977206f4070579`  
État de référence du code déployé dans les documents : `a187eb3b`.

## Légende

- `PASS_REAL` : le journal `REAL_BROWSER_REPLAY.md` atteste explicitement le parcours dans le navigateur réel.
- `PASS_OFFLINE` : preuve rapportée par des tests unitaires et/ou PostgreSQL, sans rejeu réel attesté.
- `PARTIAL` : une partie du critère est prouvée, des limites explicites restent ouvertes.
- `FAIL` : un rejeu ou une vérification a échoué.
- `NOT_TESTED` : les documents ne fournissent pas de preuve suffisante.
- `NOT_APPLICABLE` : le critère ne s’applique pas au cas documenté.
- `BLOCKED` : une dépendance empêche l’exercice du critère.

Les identifiants ci-dessous reprennent les formes présentes dans les documents M25.1. Les SHA sont ceux explicitement associés au code ou au déploiement dans ces documents ; `—` signifie qu’aucun SHA de code précis n’y est attribué au critère. Dans la colonne mode, `—` signifie qu’aucune exécution n’est attestée.

## Critères

| Famille | Identifiant | Critère d’acceptation | Statut | Oracle / preuve documentée | SHA du code concerné | Mode |
|---|---|---|---|---|---|---|
| OP | OP01 | Attribuer une tâche et ouvrir une session Codex depuis l’interface. | PASS_REAL | `REAL_BROWSER_REPLAY.md`, R4 : restauration, attribution, ouverture de session d170eed1. | `a4d7e98b` | réel navigateur |
| OP | OP02 | Renouveler le bail pendant une session longue sans perte observée. | PASS_REAL | `REAL_BROWSER_REPLAY.md`, R4 : renouvellements ~60 s sur 33 min ; R4b : ~60 s sur 19 min. | `7906cdc6` (fix R3), déployé `a4d7e98b` | réel navigateur |
| OP | OP03 | Persister les appels d’outils pendant la session. | PASS_REAL | `REAL_BROWSER_REPLAY.md`, R4 : environ 73 appels persistés ; R1/R2 en avaient 0 durant le blocage. | `a4d7e98b` | réel navigateur |
| OP | OP04 | Soumettre un premier résultat sans correction manuelle de fence/version. | PASS_REAL | `REAL_BROWSER_REPLAY.md`, R4 : `result_submitted` sans correction manuelle. | `a4d7e98b` | réel navigateur |
| OP | OP05 / UI-84 | Lire le résultat soumis dans la carte de tâche avec révision, SHA et provenance affichés. | PASS_REAL | `REAL_BROWSER_REPLAY.md`, R1 historique : UI-84 PASS_REAL pour lecture d’un résultat ; R4 : résultat visible sous « Résultats et preuves », avec SHA, révision, provenance et statut de revue. | `e1ee922b`, intégré au déploiement `6aae9a5c` | réel navigateur |
| OP | OP06 | Demander une modification avec un motif saisi, puis soumettre une seconde version. | PASS_REAL | `REAL_BROWSER_REPLAY.md`, R4b : le bouton « Confirmer » s’active après une frappe réelle ; v2 soumise. | `a4d7e98b` | réel navigateur |
| OP | OP07 | Lire la seconde version après soumission. | PASS_REAL | `REAL_BROWSER_REPLAY.md`, R4b : v2 lue dans « Résultats et preuves » ; acceptation finale laissée au propriétaire. | `a4d7e98b` | réel navigateur |
| OP | L7 | Exercer les tâches courtes, les findings et le profil opérateur DeepSeek. | NOT_TESTED | `HANDOFF.md` § 66/92 : L7 restant ; A18 explicitement `NOT_TESTED`, DeepSeek opérateur non fait. | — | — |
| BR | L2c-1 | Décider explicitement qu’une réponse Bridge visible est irrécupérable lorsque la récupération ne peut pas être effectuée. | NOT_TESTED | Handoff : lot indiqué comme intégré ; aucun parcours de récupération Bridge en navigateur n’est rapporté. | `6aae9a5c` | — |
| BR | L2c-3 | Adopter la réponse récupérée et résoudre dans la même transaction la claim `NEEDS_REVIEW`. | PASS_OFFLINE | `REAL_BROWSER_REPLAY.md`, déploiement L2c-3 : tests unitaires et PostgreSQL rejoués ; 206 tests PostgreSQL réussis. Le journal précise que la récupération visible n’a pas été rejouée en réel. | `ffb14161` | unitaire / PG |
| BR | L2.4 / UI-50 | Montrer avant envoi le dossier Bridge final : références VT/observations, omissions (G2/TLP, plafond, non vérifié) et hash lié à l'envoi. | PASS_OFFLINE | main b2fd3399 (déployé 2026-12-02) : aperçu `preview_dossier` + `expected_dossier_sha256` (refus `preview_stale` avant transport) ; revue Luna xhigh 1 tour : MAJEUR (fuite UUID/SHA de réfs restreintes) corrigé c3de8865, tâche terminale -> `blocked` ; tests parent : backend 9926, PG 207, vitest 1299, tsc. Non rejoué en navigateur réel. | — | — |
| BR | L2.5 | Conversation Bridge contextualisée à la tâche (historique + question de suivi). | PASS_OFFLINE | main 6178b123 / déployé b2fd3399 : `previous_consultation_id`, réponse précédente relue du stockage canonique (≤64 Kio, non probante, `is_evidence=false`), via la route existante (G2/CAS/idempotence) ; tests parent : backend 9928, PG 207, vitest 1300. Aucun appel Bridge réel ; pas de revue Luna dédiée. | — | — |
| CT | L0a / L0.3 | Filtrer le contexte Bridge selon les restrictions d’échantillons et le plafond TLP, avec remédiation des alias. | PARTIAL | `TEST_LEDGER.md` : 1 185 tests unitaires et 163 tests PostgreSQL du lot L0a. `ARCHITECTURE_DECISIONS.md` AD-2/AD-3 documente des limites résiduelles ; le temps du GET contexte n’a pas été mesuré directement. | `e22bdba4`; correctif de performance `7906cdc6` | unitaire / PG |
| CT | L1a / UI-80 | Fournir `task.get` pour relire l’état de la tâche avec son bail/fence. | NOT_TESTED | `REAL_BROWSER_REPLAY.md` : `task.get` présent dans le broker déployé, mais il a expiré dans R1 ; R4 ne rapporte pas explicitement son appel réussi. | `628c7672`, intégré au déploiement `6aae9a5c` | réel navigateur |
| CT | L1b / UI-83 | Valider les références de résultats typées et reconnaître une révision d’une autre session comme adoptée. | PASS_OFFLINE | `TEST_LEDGER.md` : 155 tests tâches/broker/sessions et 11 tests PostgreSQL pour L1b. Le journal ne détaille pas un parcours navigateur de l’adoption. | `e2d5df58` | unitaire / PG |
| RE | UI-77 / L2b | Interrompre les nouveaux effets externes et faire passer les invocations d’une session morte en revue. | PASS_OFFLINE | `TEST_LEDGER.md` : 807 tests unitaires et 138 PostgreSQL sur sessions/broker/interruption/effets. Aucun rejeu navigateur dédié n’est rapporté. | `51f55fb7` | unitaire / PG |
| RE | L2c-1 / L2c-3 | Récupérer dans l’interface une réponse Bridge visible puis en adopter le contenu. | NOT_TESTED | `REAL_BROWSER_REPLAY.md` § L2c-3 : aucun rejeu navigateur ; aucune consultation Bridge ambiguë disponible et Bridge live non sollicité. | `ffb14161` | — |
| DT | UI-82 | Masquer `native.inspect` des recommandations lorsque la capacité est indisponible. | PASS_OFFLINE | `REAL_BROWSER_REPLAY.md` : capacité native désactivée sur l’instance ; filtrage implémenté et 287 tests ciblés rejoués. | `a187eb3b` | unitaire |
| DT | L4 | Compléter l’analyse statique native, FLOSS/CAPA/SMDA, Ghidra et Office. | PARTIAL | `REAL_BROWSER_REPLAY.md` : UI-82 couvert par 287 tests ciblés ; le dernier handoff liste la reproduction FLOSS/CAPA/SMDA, le profil Ghidra et le parseur Office comme restant. | `a187eb3b` | unitaire |
| DT | UI-85 / L5a | Préserver l’identifiant de la ligne feature dans le résultat P09. | NOT_TESTED | `HANDOFF.md` indique L5a intégré ; `CAPABILITY_MATRIX.md` indique que la proposition YARA a été refusée et `rule.test` non exécuté. Aucun oracle positif précis n’est rapporté. | `6aae9a5c` | — |
| DT | L5 | Exécuter la boucle YARA réelle (mesure, proposition, compilation, essai et revue). | BLOCKED | Lecture seule PG 2026-12-02 (356be3c1) : 8 associations d'échantillons (origin vt_pivot), dont 6 avec ligne `samples`+blob (état `review_candidate`, TLP CLEAR, external_llm_allowed=true) et 2 sans échantillon acquis ; les « 25 » du handoff = samples avec blob toutes enquêtes confondues, pas l'enquête. Une seule invocation `rule.propose_from_candidates` (statut empty). Prérequis manquant : qualification humaine des associations (review_candidate) et constitution du corpus ; non improvisé. | — | Action permise : un opérateur qualifie les 6 candidats puis lance `rule.test` via UI/outils AutoWork. |
| DT | L6 | Tester la détection réseau Suricata sur un PCAP disponible. | NOT_APPLICABLE | Lecture seule PG 2026-12-02 (356be3c1, main@10d860f4) : 0 observation de type PCAP (kinds : other 637, vt_relationship 346, vt_file_report 112, negative_result 79, binary_analysis 16, vt_behaviour 12, binary_string 9) ; aucune invocation tool pcap/network/suricata. Aucune capture hashée associée -> outils Suricata non appelables ; aucun rejeu fabriqué. | — | Reconsidérer si `vt.behaviour_pcap` acquiert une capture réelle (VT via AutoWork, G2). |
| CL | L3a | Exécuter une phase PCAP dépendante des observations de comportement et des capacités/budgets disponibles. | PARTIAL | `HANDOFF.md` : L3a est intégré comme phase PCAP dépendante ; `has_pcap` ne signifie pas que le PCAP a été acquis. La fiche par échantillon et les compteurs d’éligibles/traités restent à faire (L3.5). Aucun rejeu navigateur ou résultat de test ciblé n’est cité. | `6aae9a5c` | — |
| CL | L3.5 | Présenter une fiche par échantillon et les compteurs PCAP. | PARTIAL | `REAL_BROWSER_REPLAY.md` § L3.5 : fiche vue dans le navigateur réel (identité, archivage, vérification G3, analyses statiques, VT, état PCAP) ; nom/alias non exposés tant que l'échantillon est candidat G3 ; PCAP : « aucune phase déclarée, aucun résultat déduit » ; les échantillons de l'inventaire bootstrap sans association canonique n'ont pas encore de fiche. | `35c51d76` | réel navigateur + unitaire + PG |
<!-- L3.5 suite (échantillons bootstrap non associés) : main 9d8000e3, déployé b2fd3399 ; PASS_OFFLINE (backend 9932, vitest 1301, PG 207) ; latence GET /investigations/{id} = 3,9-4,5 s pour 656 Ko, baseline d'avant UNKNOWN. -->
| ED | L0b | Compiler/rendre avec le binaire Typst épinglé et vérifier le rendu réel. | PASS_OFFLINE | `TEST_LEDGER.md` : 94 tests et un rendu réel réussis pour le lot L0b. Aucun contrôle PDF de navigateur n’est rapporté. | `a5813847` | unitaire / hors ligne |
| ED | L8 | Terminer le parcours éditorial M25.1, incluant pagination, blocs riches et contrôle PDF. | NOT_TESTED | `HANDOFF.md` § 92 : L8 éditorial restant ; aucun verdict GO qualité éditoriale acquis. | — | — |

## Non vérifié / hors périmètre

- Aucun verdict GO n’est acquis (opérateur, analyse technique ou qualité éditoriale).
- La récupération Bridge visible n’a pas été rejouée en navigateur réel ; L2c-3 repose ici sur des tests unitaires et PostgreSQL.
- L2.4 / UI-50 est partiel : l’aperçu de `task_context` a été vu, mais les omissions VT/observations du dossier final et la liaison du hash à l’envoi restent ouvertes.
- L3.5 est livré en partie (voir ligne dédiée) ; L4 reste partiel (reproduction FLOSS/CAPA/SMDA sur fixtures, profil Ghidra et parseur Office statique).
- L5, L6, L7 et L8 ne sont pas faits selon le dernier handoff. Aucun essai Suricata sur PCAP réel n’est attesté.
- La qualité du contenu des résultats opérateur n’a pas été évaluée par l’orchestrateur et l’acceptation finale des résultats reste une décision du propriétaire.
- Les tests listés sont ceux rapportés dans les documents sources ; aucun test n’a été exécuté pour cette mise à jour documentaire.


| ED | Captures opérateur | Dépôt humain de captures (`images/`), non probantes, insérables en figure de l'Avis + rendu Typst. | PASS_OFFLINE | main b2fd3399, migration 0033 appliquée le 2026-12-02 (sauvegarde ~/autowork-backups/pre-0033-20261202-1646.sql.gz) ; revue Luna xhigh : 2 MAJEUR (grants `images/` aux sessions agent ; validation image faible/EXIF) corrigés 041d3f52 + d56f0099 ; tests parent : backend 9951, PG migrations 181 + 207, vitest 1300. NON rejoué en navigateur réel (nécessite une enquête de test : ne pas toucher l'Avis v5). | — | — |
| DT | L4-Ghidra | Activer l'analyse native via Ghidra. | PASS_SYNTHETIC_E2E | 2026-12-02 : script scripts/ghidra_synthetic_e2e.py (sha256 a8688d2a…) exécuté via `docker exec` dans cti-bulletin-backend-1 contre le service vivant : probe OK, list_functions -> `entry` @0x400078, decompile -> `return 0x2a;`, Ghidra 12.1.4, contrat ghidra-readonly.v1, verdict PASS sur ELF64 synthétique. Activation runtime : GHIDRA_ENABLED=true NATIVE_ANALYSIS_ENABLED=true NATIVE_ANALYSIS_PROVIDER=ghidra_mcp sur backend/worker/job-recovery (variables passées au `up`, NON persistées dans .env). Pas d'appel `native.inspect` réel via l'UI/opérateur ; aucun échantillon réel. | — | — |