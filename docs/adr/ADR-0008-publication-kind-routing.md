# ADR-0008 — Routage ARTICLE/BRIEF par sujet et PublicationDocumentV7

Statut : accepté — 2026-11-05 (amende ADR-0006 sur les points ci-dessous)

La décision du point 4 sur le saut de `EDITORIAL_ENRICHMENT` pour BRIEF est
amendée par ADR-0009; consulter cette décision pour le pipeline courant.

### Amendement — dispositions humaines sur les sources — accepté, 2026-11-25

Une décision de routage reste déterministe à partir des artifacts canoniques
actuels et peut aussi prendre en compte une disposition humaine de source
uniquement lorsque cette disposition correspond à une issue Q1/Q2 courante et
exacte. `continue_without_source` exige une raison d'analyste et les mêmes
identités de run, génération, artifact observé, source, code d'échec et version
de la politique de criticité. Cette disposition ne modifie ni les artifacts ni
la criticité calculée; elle lève seulement le blocage de cette source dans le
routage. Aucune correspondance par URL d'affichage ni dérogation générale au
routage n'est permise.

Le diagnostic JSONB immuable conserve la clé de réparation, les fences de
l'observation et, quand la décision est consommée, l'identité de la décision,
l'acteur, la raison et `human_waiver_path=consumed_by_routing`. Ces champs font
partie des hashes de décision. La politique correspondante est
`subject-publication-routing-v6-source-disposition-v1`. Ils restent dans le
JSONB existant, sans migration.

La re-décision relit les artifacts et décisions effectifs actuels puis append
et adopte sous CAS sur l'identité/hash de la décision attendue, la génération
et la version du run. Une décision historique, y compris une décision v2
`critical_source_missing`, sert uniquement de fence de départ : son diagnostic
n'est pas réutilisé pour la nouvelle décision. Si le nouveau routage décide
ARTICLE ou BRIEF après un arrêt de revue dû au routage, le run reprend à
`RELEVANCE_PROJECTION` dans la même génération, après validation des fences de
batch, afin de conserver les fences des décisions humaines.

Le hash d'entrée canonique inclut le JSON complet des diagnostics résolus, dont `repair_key` et `waiver_unavailable_reason`, afin qu'un changement de liaison crée une nouvelle clé d'idempotence.

## Contexte

ADR-0006 fait de V4 le contrat unique, rejette un branchement « brève » et fige
un pipeline statique. La mission m15 exige un format explicite par sujet.

## Décision

1. `PublicationKind` (`domain/publication_kind.py`) : `article` | `brief`.
2. Après `RELEVANCE_PROJECTION`, une décision immuable
   `ProductionRoutingDecisionV1` (`domain/production_routing.py`, table
   `production_routing_decisions`, migration `0008`) est calculée de façon
   déterministe à partir des artifacts canoniques exacts (jamais par LLM).
   Champs : decision_id, production_run_id, pipeline_generation,
   extraction_artifact_id/hash, relevance_artifact_id/hash, input_hash,
   policy_version (`ROUTING_POLICY_VERSION`), status (`DECIDED`|`NEEDS_REVIEW`),
   publication_kind (None si NEEDS_REVIEW), reason_code, confirmed_ioc_count,
   contextual_ioc_count, ambiguous_ioc_count, critical_source_diagnostics,
   decided_at, decision_hash. Unicité `(production_run_id, pipeline_generation,
   input_hash)` = idempotence ; même clé + hash différent = conflit explicite.
   `ProductionRun.routing_decision_id` pointe vers la décision applicable ;
   mise à jour par CAS (version attendue + génération) ; refus d'une décision
   d'une génération antérieure.
3. Règle : ≥1 IOC `CONFIRMED_IOC` rattaché au sujet (DIRECT/CORROBORATION, règles
   de `publication_builder`, IOC originaux seuls exclus) → ARTICLE ; sinon si
   extraction ET projection complètes (SUCCEEDED/REUSED, artifacts valides) →
   BRIEF ; sinon NEEDS_REVIEW avec code explicite. Le helper d'éligibilité est
   extrait de `publication_builder` (pas de duplication).
4. Graphe : `next_stage(stage, *, publication_kind=None)` ; après SYNTHESIS,
   ARTICLE → EDITORIAL_ENRICHMENT → ASSEMBLY ; BRIEF → ASSEMBLY (aucun artifact
   d'enrichissement factice). Avant décision, SYNTHESIS exige une décision
   DECIDED. Assembly/QA exigent selon le format. Un changement de route
   invalide uniquement SYNTHESIS et ses descendants.
5. `PublicationDocumentV7` enveloppe V6 (réutilise ses modèles) + `publication_kind`,
   `routing_decision_hash`, `routing_policy_version`. V4–V6 restent lisibles ;
   l'ancienne heuristique de longueur (`BRIEF_MAX_WORDS`) ne subsiste que pour
   les documents V≤6 sans format explicite.
6. Édition : un seul `EditionComposition`/`EditionDocumentV2`/Typst ; la
   classification lit `publication_kind` ; numérotation continue articles puis
   brèves.
7. Prompt dédié `BRIEF_SYNTHESIS_PROMPT_VERSION` via `ModelGateway`, mêmes
   contraintes TLP/`external_llm_allowed`.

## Propriété des fichiers (workers)

B : `domain/production_routing.py`, repository/ORM/UOW, migration 0008, helper
d'éligibilité IOC. C : `production_pipeline.py`, `production.py`,
`production_workflow.py`, `production_jobs.py`, `subject_production.py`,
`production_synthesis.py`. D : `publication_*`, `typst_rendering.py` (V7).
E : `edition_*`, `chpTypst/RENDERER/`. F : API et frontend.
