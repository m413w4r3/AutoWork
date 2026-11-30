# Contrats de l’agent d’investigation

Ces contrats forment le socle partagé par la boucle Bridge, les outils et la
persistance. Le domaine reste pur : aucun appel réseau, accès base ou modèle
SQLAlchemy. Le lot A2 branche les Protocols de
`application/investigation_persistence.py` sur le Unit of Work et ajoute leurs
membres à `application/persistence.py`. Le lot A2b branche également le dépôt
d’état de boucle défini par le lot B.

## Domaine

`domain/investigation.py` expose les états typés `ToolInvocationStatus`,
`EvidenceKind`, `FindingKind`, `FindingAssessment`, `NoveltyClass`,
`SampleOrigin`, `SampleQualification`, `DetectionCandidateStatus`,
`BudgetDimension` et `AgentNextAction`. Les cinq décisions Bridge sont
`continue`, `switch_hypothesis`, `draft_opinion`, `finish` et
`request_permission`.

- Une invocation porte une identité d’opération déterministe (`tool_operation_key`),
  des paramètres JSON normalisés sans secrets, les coûts réservés/consommés,
  son état et les références de réponse. Les transitions sont versionnées.
- Une observation référence un blob et son SHA-256, une source/version, une date,
  l’objet exact et les limites. Elle est immuable.
- Un finding est versionné et append-only (`supersedes`). Un finding `supported`
  doit citer au moins une observation. La nouveauté est relative au snapshot de
  l’article (`NoveltyClass`), jamais une affirmation d’unicité mondiale.
- Une association de sample conserve l’origine et l’historique append-only des
  changements de qualification. Passer à `confirmed` exige l’identité d’un acteur
  humain ; un résultat Bridge ou une acquisition ne vaut pas validation G3.
- Une version YARA vérifie le SHA-256 de sa source et référence ses motifs et tests.
  Aucune règle universelle de nombre minimal de samples n’est imposée.
- `InvestigationBudget` réserve, engage et libère les dimensions plafonnées de
  façon idempotente. `context_bytes` et `context_tokens` restent dans le contrat
  pour compatibilité, mais sont non bornés : les propositions récentes utilisent
  `(1 << 53) - 1`, les anciennes limites finies sont ignorées et leur consommation
  éventuelle reste informative. `BudgetExceeded.dimension` nomme un plafond
  effectivement appliqué.
  `investigation_budget_from_loop_budget` projette seulement `max_cycles` vers les
  tours Bridge ; `LoopBudget` reste intact.

## Avis et citations

`AnalystOpinionV1` pointe vers les identités exactes de la synthèse et de la
publication de base. Ses sept types de blocs suivent le §1.1. Les blocs vides ne
sont pas rendus ; un seul bloc renseigné suffit. `content_sha256` couvre une
projection JSON canonique triée et stable.

`verify_opinion_citations` signale toute référence absente. Un bloc qualifié de
fait doit citer un finding `supported` dont toutes les observations existent.
Les inférences et hypothèses restent explicitement qualifiées et peuvent porter
leurs réserves sans être promues au rang de fait.

Une Note peut porter `anchor_review_required` dans la projection
`analyst-observations.v4`. Le rebase vers la publication `VERIFIED` courante
conserve les Notes si la même ancre contient le même texte; si l’ancre manque ou
si son texte diffère, il conserve l’ancre sans la déplacer et marque la Note
pour revue humaine. Ce marqueur est persisté dans la nouvelle version brouillon
et ne vaut ni approbation ni publication.

### Révision d’une proposition de note Bridge

Une demande de correction identifie la proposition source par son UUID. Le
serveur relit son texte Bridge matérialisé, vérifie son SHA-256 et sa provenance
persistée, puis refuse une source de plus de 20 000 caractères. Le texte est
transmis comme cible séparée de la consigne de l’analyste et balisée comme
matériel non fiable ; il reste une sortie Bridge, jamais une preuve.

Les alias `[E…]` dépendent de chaque dossier. La révision relit le manifeste
persisté du dossier source et résout chaque alias cité vers son identité
canonique (kind, ID et SHA-256). Ces références sont sélectionnées explicitement
dans le nouveau dossier après la porte de divulgation existante. Bridge reçoit
la correspondance entre l’ancien alias — par exemple `[E715]` — et l’alias du
dossier courant. Un alias que le manifeste source ne résout pas est admis et
marqué explicitement « non vérifiable — à retirer ou à remplacer par une
référence vérifiée; ne pas la réutiliser » : il n’est jamais promu en preuve et
aucune observation n’est inventée pour lui. Le dossier d’invite rappelle que
ces références ne doivent pas rester dans le texte corrigé. Une référence
canonique résolue mais absente du nouveau dossier continue de faire échouer la
demande avant transport. Le texte source ne participe pas au classement de
pertinence du dossier.

Une réponse sans bloc `analyst_note` ancré exploitable, ou dont le texte contient
un marqueur déterministe de demande d’information/refus (« merci de fournir »,
« veuillez préciser », « pourriez-vous », « je ne peux pas répondre sans »,
entre autres variantes codées), est refusée avec `bridge_response_unusable`.
Son texte est affiché comme avis lisible et ne remplit jamais `proposed_text`.
Le CHECK du statut SQL reste fermé : l’API dérive `bridge_reply_status` à partir
des observations de réponse et d’invocation, avec `no_note_text` pour cet avis,
`pending` pour une réponse absente, et des états d’échec distincts. Une
proposition non exploitable ne peut pas être acceptée, y compris si elle a été
matérialisée par une ancienne version du code.

Avant acceptation, l’examen affiche chaque alias `[E…]` du texte et sa résolution
depuis le manifeste persisté de l’appel Bridge : identité courte, type, objet et
date pour une observation. Une absence, ambiguïté, identité étrangère, empreinte
différente ou observation consultative est affichée comme non vérifiable et
bloque l’acceptation. L’acceptation serveur applique la même résolution et
refuse avec `citations_invalid` un texte de brouillon qui réintroduit un alias
non résolu, même lorsqu’un appel API contourne l’interface. Une référence du
manifeste doit aussi faire partie des références canoniques sélectionnées pour
la proposition. Cette résolution réutilise la vérification canonique des
références de `verify_opinion_citations`; elle n’assouplit pas la garde
complète de l’avis.
Un refus `citations_invalid` renvoie les alias associés aux violations
canoniques ou non résolues dans `details.failed_citations` et son message
français, sans code technique dans le texte présenté à l’opérateur.

#### Décision du 2026-11-30 — Notes d’observation sans finding

Une Note Bridge acceptée reste une `AnalystObservationV1` dans la projection
`analyst_observations` ; son emplacement éditorial (`bridge_block_type`) ne la
transforme pas en finding ni en fait établi. Une note à l’état `observed` peut
s’appuyer soit sur au moins une observation canonique non consultative citée
directement, soit sur un finding `supported` dont toutes les observations
canoniques existent. Les références restent limitées à la même enquête et toute
observation `advisor.*` ou `advisor_*` est refusée comme preuve. Le texte Bridge
conserve sa provenance de brouillon et n’est jamais converti en observation
canonique.

Cette règle ne modifie pas la qualification des blocs de l’avis : un bloc de
type `fact` exige toujours un finding `supported` appuyé par des observations
existantes. L’examen de proposition expose les violations canoniques dans ses
blocages d’acceptation avant l’écriture ; l’API d’acceptation réapplique la
même validation.

## Bridge et outils

`InvestigationContextV1` sépare les vues `full` et `delta`. Le delta ne contient
pas le texte de l’article ; tailles, listes et chaînes sont bornées. Les payloads
refusent octets, champs de secrets et URLs signées. `AgentTurnDecisionV1` garde
les arguments de tool libres : seul le schéma JSON réellement enregistré les
valide dans `RegistryToolDispatcher`. `InvestigationContextV1`
(`investigation-context.v1`) limite `advisor_guidance.reminder` à 120
caractères; `/operator-status` utilise le même DTO.

Les lignes `sample_deltas` du contexte v1 sont des objets permissifs
(`dict[str, Any]` côté backend) : le contrat accepte donc des clés de ligne
additives et aucun type dédié côté frontend ne filtre leurs champs. Leur champ
`analysis_status` conserve une sémantique étroite : `analyzed` signifie qu’une
observation canonique a été reliée à une invocation `ghidra.*` ou
`sample.analyze`; il ne résume pas toutes les observations statiques locales.
`local_activity` expose séparément les invocations terminées `local.*` et les
outils statiques .NET connus quand leurs paramètres normalisés portent le SHA
du sample associé et qu’elles référencent au moins une observation de la même
enquête. Le champ ne contient que des comptes par nom d’outil, des IDs
d’observation bornés à huit et des compteurs de troncature ; il ne copie ni
texte d’outil ni contenu d’observation. Les noms d’outil sont limités à 128
caractères et à seize entrées.

`InMemoryToolRegistry` rend visibles les outils dont l’adaptateur et la capacité
sont présents. Ajouter ou retirer un tool ne change pas le dispatcher. Une
capacité absente ou un tool inconnu rend `unavailable` localement ; permissions,
effets et budgets refusent uniquement l’opération concernée et proposent les
alternatives disponibles. Le validateur convertit le sous-ensemble utilisé des
JSON Schema Draft 2020-12 en validateurs Pydantic stricts (types, propriétés,
tableaux, contraintes et combinateurs). Il refuse à l’enregistrement les mots-clés
qu’il ne valide pas, comme `$ref` et `patternProperties`, au lieu de les ignorer.

## G2 / G3 et périmètre

- **G2** : `InvestigationEnvelope` enregistre fournisseurs autorisés, budget,
  droit d’acquérir des hits, bornes TLP/divulgation et identité de la décision et
  de son acteur. Les pivots passifs compris dans cette enveloppe n’exigent pas un
  clic par hypothèse.
- **G3** : la qualification d’un hit comme membre confirmé reste une décision
  humaine identifiée, inscrite dans `QualificationChange`.

Le lot B a livré les types, ports, fakes en mémoire et tests purs, sans modèle
SQLAlchemy pour l’état de boucle. Il ne livre pas les outils VT, Shodan ou YARA,
ni API, UI ou publication V6.

## Persistance

Le lot A2 branche les Protocols sur PostgreSQL dans les tables
`tool_invocations`, `evidence_observations`, `investigation_finding_versions`,
`investigation_finding_observations`, `investigation_finding_claims`,
`sample_associations`, `sample_association_versions`,
`sample_association_qualification_changes`, `detection_candidate_versions`,
`detection_candidate_motifs`, `detection_candidate_motif_observations`,
`detection_candidate_test_refs`, `analyst_opinion_versions`,
`investigation_envelopes`, `investigation_budget_records`,
`investigation_budget_limits`, `investigation_budget_reservations` et
`investigation_budget_reservation_amounts`. Les tables d'enquête référencent
`analyst_investigations`; les observations référencent `blobs`, et une
association de sample lie `samples` quand le SHA identifie un sample sans
ambiguïté.

Le lot A2b ajoute `investigation_working_states`, une ligne par enquête. La
colonne JSONB `state` contient le document canonique compact
`investigation-state.v1`; `investigation_id`, `version`, `turn_index` et
`stop_reason` sont aussi exposés en colonnes, avec `updated_at` pour le suivi.
Des contraintes vérifient le schéma, la cohérence des colonnes recopiées et les
valeurs des enums d’arrêt et de statut d’hypothèse. `save_if_version` conserve
la sémantique du dépôt mémoire : une sauvegarde identique est idempotente, la
première version est v1 et une mise à jour exige la version attendue puis avance
d’exactement un cran. La lecture reconstruit l’état typé et rejette un JSON qui
diverge de ses colonnes indexées.

Les contextes Bridge en attente ne reçoivent pas de table SQL supplémentaire.
`ProductionArtifactContextSnapshotRepository` stocke déjà leur JSON canonique
dans le stockage immuable de blobs sous une identité de contenu; l’état garde le
pointeur et le SHA-256 pour permettre la reprise après relecture.

Les clés d'idempotence et les versions sont portées par la base :

- `ToolInvocation.operation_key` est unique ; les transitions comparent la
  version attendue.
- Une observation est unique par enquête, SHA-256, type et objet. Ses liens de
  blob et d'invocation sont des clés étrangères. Une réutilisation d'identifiant
  avec un contenu différent est refusée.
- Chaque finding est une version identifiée, reliée à son prédécesseur par
  `supersedes_id`. Les observations sont en table de liaison ordonnée et les
  références de claims sont conservées séparément.
- L'identité d'association sample est séparée de ses versions et des changements
  de qualification append-only. La base refuse une qualification confirmée sans
  acteur humain identifié ; le domaine valide aussi l'historique au chargement.
- Les versions de détection sont uniques par `(candidate_id, version)` et
  référencent leur parent. Les versions d'avis sont uniques par
  `(opinion_id, version)` et enregistrent le statut et `content_sha256`.
- `InvestigationEnvelope` et `InvestigationBudgetRecord` comparent leur version
  avec un CAS. Les limites, réservations et engagements budgétaires sont
  reconstruits en `InvestigationBudget` depuis des lignes typées.

Les rapports bruts et sorties d'analyse volumineuses restent dans MinIO ;
`EvidenceObservation` ne garde que `blob_id`, SHA-256, provenance, objet et
limites. Les paramètres d'outil et les blocs d'avis sont des métadonnées JSONB.
Le contrat A1 ne fournit pas de référence MinIO pour le texte source YARA ni de
limites de taille pour ce texte, les paramètres et les blocs d'avis. La version
candidate conserve donc la source YARA avec son SHA-256 dans
`detection_candidate_versions.source` ; ces champs restent un écart à traiter
si leur taille devient importante.
