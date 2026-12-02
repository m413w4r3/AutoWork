# API d'enquête

L'API expose la boucle d'enquête B depuis une synthèse `VERIFIED` liée à un
`subject_id`, un `production_run_id` et un `synthesis_artifact_id` exacts. Le
SHA-256 reçu doit correspondre au contenu canonique relu depuis le stockage
d'artefacts. Si le transfert post-synthèse n'existe pas encore, cette route le
crée depuis l'instantané d'entrée canonique du run puis le persiste avant de
construire le contexte d'article.

## Routes

| Méthode et route | Contrat |
| --- | --- |
| `POST /api/subjects/{subject_id}/investigations` | Corps : `production_run_id`, `synthesis_artifact_id`, `synthesis_sha256`. Retourne l'enquête et le job de génération 1. Un nouvel appel pour la même synthèse vérifiée retourne l'enquête et le job existants. |
| `GET /api/subjects/{subject_id}/investigations` | Liste les enquêtes liées aux synthèses vérifiées du sujet. |
| `GET /api/investigations/{investigation_id}` | Vue de lecture bornée décrite ci-dessous. |
| `GET /api/investigations/{investigation_id}/observations/{observation_id}/excerpt` | Lit une plage bornée d'une observation canonique pour composer un bloc `canonical_code`. |
| `GET /api/investigations/{investigation_id}/consultations/{invocation_id}/response` | Lit en lecture seule la réponse Bridge persistée d'une consultation : texte normalisé borné à 64 Kio, résumé, sections d'avis et de critique, actions proposées, limites et contributions, avec le SHA-256 de la sortie et la date. Avis non probant, jamais une preuve. |
| `POST /api/investigations/{investigation_id}/resume` | Corps : `expected_version`; en-tête requis `Idempotency-Key`. Reprend l'état par CAS et soumet la génération suivante. |
| `POST /api/investigations/{investigation_id}/interrupt` | Corps : `expected_version`; en-tête requis `Idempotency-Key`. Conclut avec `user_interrupt` et demande l'annulation du job actif. |
| `GET /api/investigations/{investigation_id}/envelope` | Lit l'enveloppe G2 approuvée ou une proposition locale non persistée (`approved: false`, version `0`). |
| `POST /api/investigations/{investigation_id}/envelope/approve` | Approuve la première enveloppe G2. Corps : fournisseurs configurés, budgets, acquisition/volume, divulgation, raison et `correlation_id`; en-tête `Idempotency-Key`. |
| `POST /api/investigations/{investigation_id}/envelope/extend` | Étend par CAS l'enveloppe approuvée. Corps : `expected_version` et champs à étendre; raison et `correlation_id`; en-tête `Idempotency-Key`. |
| `POST /api/investigations/{investigation_id}/envelope/revoke` | Révoque les droits externes par une nouvelle version auditée, sans supprimer les droits locaux. Corps : `expected_version`, raison et `correlation_id`; en-tête `Idempotency-Key`. |
| `GET /api/investigations/{investigation_id}/samples` | Lit les associations et leur historique de qualification, sans retourner les octets en quarantaine. |
| `POST /api/investigations/{investigation_id}/samples/{association_id}/qualify` | Décision G3 par CAS : état cible, raison, preuves et `correlation_id`; en-tête `Idempotency-Key`. `confirmed` et `rejected` sont des actions humaines. |
| `POST /api/investigations/{investigation_id}/requests` | Ajoute une demande d'analyse bornée (`text` ≤ 2 000 caractères, cible optionnelle `hash`, `ioc` ou `claim_id`). En-tête `Idempotency-Key`; une enquête arrêtée est remise en file. |
| `POST /api/opinions/{opinion_id}/rebase-current-publication` | Corps : `expected_version`, `expected_sha256`. Épingle une nouvelle version brouillon sur la publication `VERIFIED` courante du même sujet/run. Les ancres conservées gardent leur note ; les ancres absentes ou dont le texte diffère sont signalées pour revue humaine. |

Les commandes `resume` et `interrupt` portent l'acteur provenant de l'`IdentityProvider`.
Une version qui ne correspond plus à `expected_version` retourne `409` avec un
code d'erreur stable. Les relectures d'une même clé d'idempotence renvoient la
commande déjà enregistrée.

La réponse de commande contient `investigation`, `job_id` et
`idempotent_replay`. La vue d'enquête expose l'état, le motif d'arrêt, l'agenda,
les hypothèses, les dernières versions des findings, les observations sans
blob, les associations d'échantillons, le brouillon d'avis courant, le budget
par dimension, les décisions bloquées, et les outils/capacités disponibles ou
désactivés. Elle ne renvoie aucun octet, secret, clé ou contenu brut de
fournisseur.

La projection `sample_sheet` regroupe par SHA-256 les statuts d'association,
d'archivage/acquisition, les références d'observations (analyse statique,
YARA, VT, PCAP) et les findings courants. Elle ne copie pas les contenus des
observations ni des findings. Le nom, l'extension et les alias MD5/SHA-1 ne sont
fournis qu'avec une association G3 confirmée, un sample validé, un TLP différent
de RED et une enveloppe G2 actuellement autorisée. Les compteurs PCAP restent
ceux du snapshot bootstrap; `no_capture` est présenté comme « non applicable /
aucun PCAP annoncé », distinct d'un échec de lecture.

## Limites d'approbation

La création ne fabrique pas de décision d'approbation. Sans enveloppe persistée,
la proposition par défaut autorise la lecture de l'article et les outils locaux
sur les échantillons déjà en quarantaine. Les fournisseurs externes et
l'acquisition sont refusés au point de dispatch. Le refus est renvoyé comme
`policy_denied`/`needs_review`, avec les alternatives locales et
`request_permission: true`; la boucle peut poursuivre les autres outils.

G2 est une décision humaine durable et auditée. L'approbation accepte les clés
de fournisseurs réellement disponibles (`vt`, `shodan`), un budget par
dimension (`bridge_turns`, `vt_units`, `shodan_credits`, `downloads`, etc.) et
des bornes de divulgation qui ne peuvent pas assouplir la politique de la
synthèse source. L'extension exige la version courante. La révocation ajoute une
version sans fournisseurs externes, sans acquisition et sans envoi externe au
modèle. Les trois commandes prennent l'acteur du fournisseur d'identité, une
raison, un `correlation_id` et `Idempotency-Key`.

G3 conserve l'échantillon à l'état `candidate` après téléchargement ou analyse.
Seul l'analyste peut confirmer ou rejeter l'appartenance; la décision est
append-only et cite les preuves fournies. Une qualification rejouée pour le
même état retourne l'association sans ajouter une seconde décision.

Les demandes d'analyse sont sauvegardées dans l'état de travail, ajoutées au
delta de contexte rétrocompatible `user_requests` et consommées par le prochain
tour Bridge. Une reprise après pause crée un nouveau job; une clé répétée ne
crée ni seconde demande ni second job.

## Actualiser l’Avis sur la publication courante

`POST /api/opinions/{opinion_id}/rebase-current-publication` prend le SHA-256 et
la version attendus de l’Avis. Le serveur résout la publication courante
`VERIFIED` du même sujet et du même run, relit les deux publications canoniques
et compare le texte exact à chaque ancre de Note. Une ancre présente avec le
même texte conserve sa Note. Une ancre absente de la nouvelle publication ou
dont le texte a changé conserve son identité et sa position, mais sa Note est
marquée `anchor_review_required`; elle apparaît dans
`analyst_observation_ids_requiring_review` et `human_review_required` vaut
`true`.

La commande ajoute par CAS la version `expected_version + 1` à l’historique,
avec le statut `draft`, et revalide les citations et la provenance Bridge. Une
relecture du même CAS retourne le brouillon déjà ajouté. Aucun avis n’est
approuvé ni publié par cette commande. Elle renvoie `409` avec un code stable
`opinion_rebase_current_base_invalid` si aucune publication courante vérifiée
compatible n’existe, `opinion_rebase_source_base_invalid` si la base épinglée
par l’Avis ne peut pas être validée, `stale_version` si la version ne correspond
plus et `version_hash_mismatch` si son empreinte ne correspond plus. Le
`POST /api/opinions/{opinion_id}/rebase` existant reste réservé à une chaîne de
corrections textuelles ciblées validées. La garde `stale_base` de l’aperçu PDF
reste appliquée.

## Lire une réponse Bridge

`GET /api/investigations/{investigation_id}/consultations/{invocation_id}/response`
projette en lecture seule la réponse stockée d'une consultation `advisor.consult`
persistée. La route relit l'observation `advisor_call` par le magasin
d'artefacts existant, retire le préfixe de transport `[UNTRUSTED ADVISORY]` et
renvoie le texte normalisé (jamais du HTML), tronqué à 64 Kio ; les drapeaux
`text_truncated` et `elements_truncated` rendent toute omission observable et
le SHA-256 référence la réponse complète. Le contenu reste un avis consultatif
(`advisory_only`, `is_evidence: false`) : il n'est ni une observation, ni une
preuve, et la route n'écrit rien.

Une invocation absente, étrangère à l'enquête ou non-advisor renvoie `404`
`consultation_not_found` (le registre ne révèle pas les autres invocations). Une
invocation sans texte stocké renvoie `409` `consultation_response_unavailable` ;
un texte stocké mais non lisible renvoie `409` `consultation_response_unreadable`.
L'accès suit les routes de lecture de l'atelier : un humain vérifié (ou le
client opérateur lorsque le middleware l'autorise) ; aucun secret n'est relu ni
créé.

## Réconcilier une invocation ambiguë

`POST /api/investigations/{investigation_id}/invocations/{invocation_id}/reconcile`
termine une invocation `needs_review` après vérification humaine. Cette route
reste la voie de réconciliation pour tous les outils. La requête
contient `expected_version`, `outcome` (`executed_with_result`, `not_executed`
ou `abandon`), `reason` et éventuellement `response_refs` pour
`executed_with_result`. L’acteur vient du fournisseur d’identité et
`Idempotency-Key` protège les reprises. Le CAS, la réservation de budget et la
décision d’audit sont commités ensemble. Une enquête ne peut reprendre qu’après
la réconciliation de ses invocations ambiguës.

Le client opérateur peut aussi réconcilier, sur la route déjà autorisée par le
relais, `POST /api/investigations/{investigation_id}/operator/invocations/{invocation_id}/reconcile`.
Outre le flux existant `advisor.consult`, cette route accepte uniquement les
lectures passives VT dont la définition et la version enregistrées ont l’effet
`EXTERNAL_READ`. Pour VT, la requête exige les mêmes champs, une raison non
vide et `Idempotency-Key`. `executed_with_result` exige une ou plusieurs
observations déjà persistées sur cette invocation; `not_executed` est permis
uniquement sans réponse persistée. `abandon` reste permis dans les deux cas.
Les références doivent appartenir à l’enquête et à cette invocation. Les autres
outils exigent la route humaine vérifiée (422); `PENDING` et `RUNNING` restent
non réconciliables (409). Cette décision ne relance pas VirusTotal et ne
déclenche aucun fournisseur.

## Extrait d'une observation canonique

`GET /api/investigations/{investigation_id}/observations/{observation_id}/excerpt`
est réservé à un opérateur humain vérifié et réutilise la résolution des blocs
`canonical_code`: l'observation doit appartenir à l'enquête, ne pas être un
élément consultatif, et son blob doit correspondre au SHA-256 enregistré. Les
blobs source ne sont pas plafonnés (comme pour la vérification des blocs
`canonical_code`, dont la sémantique reste inchangée) ; seule la fenêtre servie
par requête est bornée à 4 096 octets. Les
paramètres requis sont `offset` (octet, à partir de zéro) et `length`; `view`
vaut `text` (défaut) ou `hex`. Une plage hors limites retourne 422, une
observation absente ou hors enquête retourne 404, et une référence canonique
illisible ou périmée retourne un refus typé sans contenu.

La réponse inclut `offset`, `length` réellement servie, `total_size`,
`blob_sha256`, `excerpt_sha256` (calculé sur les octets canoniques exacts) et
`untrusted_data: true`. La vue `text` n'accepte que l'ASCII imprimable, les
tabulations et les retours à la ligne; tout autre octet retourne 422 afin de
garder l'alignement entre octets et caractères. La vue `hex` rend les octets
par lignes de 16 avec l'offset absolu de chaque ligne. Les clés de stockage ne
sont jamais retournées. Le contenu est une donnée CTI non fiable et n'est
jamais exécuté ou interprété.

## Job durable

Le type `investigation_run` utilise l'agrégat `investigation`, les paramètres
`investigation_id`, `run_generation` et `request_key_sha256`, et une clé
d'idempotence métier `investigation:{id}:run:{generation}`. L'exécuteur conserve
le heartbeat et les retries du système de jobs. Le type reprend le même
attempt après perte du worker : la boucle recharge son état, et les clés
déterministes Bridge et outils rejouent les résultats persistés ou passent une
soumission ambiguë en revue sans renvoyer le tour. Une enquête qui attend une
permission ou une revue termine son job normalement avec son état durable.

## Extension des outils

`build_investigation_composition(...)` crée le registre mémoire et la fabrique
expose `ToolRegistrar = Callable[[ToolRegistry,
InvestigationToolDependencies], None]`. Le registrar reçoit les repositories
et ports pour une enquête. La composition enregistre les outils locaux de B :
`evidence.get`, `article.get_claims`, `sample.get_feature_pack` et
`graph.neighbors`, ainsi que les outils d'analyse/qualification locale des
associations disponibles.

`InvestigationToolDependencies` fournit les ports optionnels `virustotal`,
`shodan`, `rule_workbench`, `local_commands`, `ghidra` et `acquisition`, plus
leurs archives et lecteurs de preuves. Les ports désactivés ou absents
n'annoncent aucun outil. Les capacités Bridge sont la réunion des capacités
par outil des registrars et des capacités locales B, filtrées par les outils
effectivement enregistrés. Voir [investigation_operations.md](investigation_operations.md)
pour les réglages et le runbook.
