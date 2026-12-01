# M25 — Matrice d'acceptation (état final 2026-11-30)

Sujet réel : Homeland Justice (89fba5eb) ; enquête 356be3c1. Substitution du sujet Shoostari documentée (BASELINE.md). Statuts : PASS_REAL = vu et exercé dans l'UI réelle ; PARTIAL = exercé avec réserve ; FAIL = bloqué ; NOT_TESTED / NOT_APPLICABLE.

| ID | Statut | Preuve / limite |
|---|---|---|
| A01 | PASS_REAL | Éditions → Iran → sujet ; Shoostari trouvé mais 0 IOC (substitution documentée). |
| A02 | PASS_REAL | Article v3 lisible (onglet Article et atelier éditorial) ; RÉFÉRENCES longues mais le corps est centré sujet. |
| A03 | PASS_REAL | Enquête 356be3c1 liée à la synthèse v1 SHA f305678b… ; cockpit 5 vues + Détections (F36). |
| A04 | PARTIAL | Inventaire 70/256 IOC ; hashes complets dans Échantillons et résultats ; valeurs encore masquées par endroits en Vue d'ensemble (UI-05/11). |
| A05 | PASS_REAL | G2 approuvée, lot VT réel ; 67/70 IOC lus, récapitulatif par statut après interruption (F23). |
| A06 | PARTIAL | 6 téléchargements OK, 2 échecs ; octets non exposés dans l'UI (quarantaine non visible), mais analysés par l'analysis-worker. |
| A07 | PARTIAL | Rapports VT lisibles comme observations avec libellés métier (F10) ; pas de synthèse détections/noms/dates par échantillon dans la fiche. |
| A08 | NOT_APPLICABLE | Aucune capture réseau/PCAP dans l'enquête ; l'API réseau n'expose pas de lecture de captures. |
| A09 | PASS_REAL | Plan Bridge v2 : 9 pistes réelles après F3/F4. |
| A10 | PASS_REAL | Acceptation → 9 tâches ; dépendances promues automatiquement (Normalisation → Classification → VBA/Caractérisation/Cartographie). |
| A11 | NOT_TESTED | Opérateur DeepSeek non exercé. |
| A12 | PASS_REAL | Sessions Codex CLI réelles (088f14eb, eabeac28) ouvertes depuis l'UI, bail renouvelé, sorties/journal disponibles. |
| A13 | PASS_REAL | Instructions en file persistante + note humaine liée livrée dans `context/` ; F7b vérifié (note trouvée dans INDEX.md et context/notes/). |
| A14 | PASS_REAL | Résultat opérateur exploitable : `results/final.md` rev-0c1b427f SHA e6c5b6a6… lu dans l'UI, accepté avec motif. |
| A15 | PASS_REAL | Note humaine créée dans l'UI, liée à la tâche, contexte livré à l'opérateur ; Bridge critique/interprétation lues. |
| A16 | PASS_REAL | Réponses Bridge lisibles dans le registre et la relecture de note. |
| A17 | PARTIAL | Affirmation VBA/ThisDocument NON corroborée par les octets : les 2 .doc échouent au parseur statique (outillage Office absent) ; résultat négatif borné, pas de réfutation. |
| A18 | NOT_TESTED | Aucun finding créé. |
| A19 | PASS_REAL | Contribution originale opérateur : classification A/B/C avec invariants statiques mesurés et observations canoniques. |
| A20 | PARTIAL | Règle YARA candidate : parcours opérateur/workbench exercé (voir DETECTION_VALIDATION.md) ; une règle compilée n'est pas une règle validée. |
| A21 | NOT_APPLICABLE | Suricata : aucune observation réseau/PCAP ; justifié. |
| A22 | PASS_REAL (après F36) | Revue humaine des règles exposée dans le cockpit, onglet « Détections » (F36 fusionné, tests rejoués). |
| A23 | PASS_REAL | Demande de Note depuis l'UI (ancre lisible, observations cochées, récap N sélectionnées, consigne Rédiger). |
| A24 | PASS_REAL | Corrections ciblées Bridge (#19, #22) : texte transmis, non-réécriture du reste, apport humain effectif. |
| A25 | PASS_REAL | Garde d'acceptation active (`citations_invalid` refusée) puis Note #2/#3 acceptées après correction. |
| A26 | PARTIAL | Atelier éditorial : édition manuelle testée (UI-57/58), message de publication obsolète (F31) ; **aucune notion de Note dans l'atelier** (UI-56 confirmé) ; pas de re-édition pendant la recette pour préserver la base de l'Avis v4. |
| A27 | PASS_REAL | Aperçu PDF Typst réel v4 : 19 p., 3 Notes, encadrés, citations [1]–[6], « Références de la Note » SHA-256 complets, flux de page F35. |
| A28 | PASS_REAL | Comparaison visuelle CN2609 pp. 21–27/41/45 et RU2609 18/83 (texte + images 60 dpi) ; QUALITY_COMPARISON 0–5 × 14. |
| A29 | PASS_REAL | Reprise après redémarrage (état conservé, agent hôte à restaurer) ; reprises de tâche via « Reprendre ». |
| A30 | PASS_REAL | Correctifs F1–F36 rejoués dans le navigateur/tests ; tests parent rejoués hors ligne. |
| A31 | PASS_REAL | OPERATOR_GUIDE réécrit avec les libellés réels et les limites constatées (G3, YARA, Notes, PDF, reprise). |

## Ajouts utilisateur
- **R1 — Rétro-conception avec mandat** : PASS_REAL avec réserves. Session Codex réelle sur les 6 échantillons, analyse statique confinée, **aucune exécution** ; groupe A/B/C, imphash/imports/sections, limites d'outillage, prochaine action. Résultat accepté par l'humain. Session `448ed200` (01/12) sur la Persistance : outils F39 réellement appelés (`sample.get_feature_pack`, `evidence.get` ×9, `article.get_claims`, `samples.compare`, `signatures.candidates`, `features.*`, `sample.analyze`) ; rapport final 9 022 o avec tableau A1–A3/B, **imports exacts** (CreateFileW, WriteFile, FindFirstFileExW, SHGetFolderPathW, GetProcAddress, LoadLibrary*, SetEnvironmentVariableW…), chaînes/offsets, OBSERVÉ/INFÉRÉ/NON RÉSOLU, prochaine action et références O1–O8/M1–M4/G1–G3 avec SHA-256 ; conclusion honnête (persistance et modifications système non démontrées). **Réserve** : les outils .NET (`references.imports`, `methods.list`, etc.) sont refusés sur PE natif, Ghidra indisponible, FLOSS en échec (UI-81/82) ; la profondeur d'octets reste limitée. Soumission : voir R8 (UI-83).
- **R2 — YARA** : PARTIAL / BLOCKED (provenance P09). Workbench activé, outils `rule.*` présents et **réellement appelés** (session VBA/YARA `7d6c7608`) : `signatures.candidates` ×6 → candidat `kernel32.dll!createthread` (support 3/3, goodware non mesuré) → `rule.propose_from_candidates` **refusé `p09_source_provenance_unresolvable`** (source_id `null` des feature packs) → aucune règle, `rule.test` non lancé, `detection_candidate_versions` = 0 (UI-85). Voir DETECTION_VALIDATION.md ; Suricata NOT_APPLICABLE sans PCAP.
- **R3 — Pivots** : PASS_REAL. Deux décisions G3 humaines motivées (`5ec5a2ad`, `76fa8dca`) → Incertain, versionnées.
- **R4 — Humain↔opérateur↔Bridge** : PASS_REAL. Note humaine liée → contexte opérateur → résultat → revue humaine ; Bridge critique/rédaction/correction lues.
- **R5 — Notes dans le rendu et l'édition** : PARTIAL. Ajout, correction, acceptation et rendu PDF validés ; **F40 apporte l'édition humaine hors Bridge dans la vue Note de l'analyste** (PASS_REAL) ; les Notes restent absentes de l'atelier éditorial (UI-56, ADR-0011 bridge_only).
- **R6 — Récupération d'une réponse Bridge visible (F38)** : PARTIAL / BLOCKED en réel. Route + bouton + provenance livrés ; le refus « Aucun ModelRun Bridge unique… » venait d'un défaut de famille de claim corrigé par F41 (fusionné, déployé, vérifié : `214c3289` éligible, `5f0b4abd` motif correct « pas ambiguë », récupération → 409 `bridge_run_unresolved`). Les 2 réponses visibles existantes ne sont pas dans le Bridge (`failed`, `preview_json` NULL) → non récupérables ; test positif = consultation fraîche capturée. Voir UI-78.
- **R7 — Édition humaine auditée d'une Note (F40)** : PASS_REAL. Avis v5 DRAFT, provenance `human_edit`, texte Bridge original conservé (SHA), ré-approbation exigée, PDF 19 p. ; approbation non cliquée (décision humaine).
- **R8 — Soumission du résultat opérateur** : PARTIAL. UI-80 (fence/version périmées dans le brief signé) contournée par instruction et réessai CAS ; UI-83 (révision de résultat périmée issue du handoff) → « Demander des modifications », sync workspace, session fraîche de resoumission ; UI-84 (ref `revision_id` non projeté par l'UI, contenu lu dans le workspace). Le flux fonctionne mais exige des interventions humaines non prévues par l'UI. Les deux résultats (Persistance, VBA) ont finalement été acceptés.
