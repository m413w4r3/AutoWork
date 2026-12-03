# Collecte HTTP des sources

> Mise à jour M16 : 2026-11-06 — le repli est une commande opérateur séparée, avec
> provenance typée et navigateur isolé derrière un proxy egress.

## Frontière avec l'analyse

La collecte directe démarre à la demande de l'analyste avec
`POST /api/subjects/{subject_id}/collection`. Cette action crée le job canonique
`source.collect`; Dramatiq ne transporte que son identifiant. Un échec de cette collecte ne
lance pas le moteur de repli en arrière-plan. Pour un état admissible, l'opérateur demande le
repli séparément avec
`POST /api/subjects/{subject_id}/sources/{collection_id}/fallback-acquire` ; voir le
[contrat M16](m16/ACQUISITION_ENGINE.md) pour l'ordre, les états et les limites.

La collecte directe utilise le transport HTTP épinglé et n'appelle aucun modèle. Le repli explicite
exécute le registre M16 borné : profils HTTP et représentations, flux/API/structured data,
navigateur Chromium si la navigation sûre est activée, archives publiques, redécouverte éditeur,
PDF/OCR, puis providers autorisés. Bridge discovery et transcription ferment le registre ; toute
divulgation reste soumise au TLP effectif et à `external_llm_allowed`. Le texte Bridge est
contextuel, jamais une preuve primaire. La collecte ne fait toujours ni extraction d'IOC/TTP, ni
création de claim ou d'artefact dérivé.

Le workflow métier préparé est : Sources → Analyse → Rédaction → Validation. Pour un article
principal, il deviendra Sources → Analyse → Synthèse → Pivots → Validation. Le pipeline de
production livré comprend Sources → Références → Extraction → Projection de pertinence →
Synthèse → Enrichissement éditorial → Assemblage.

## Sécurité HTTP et états

Le collecteur accepte uniquement HTTP(S), interdit les credentials, localhost, les endpoints de
métadonnées et les adresses non globales. Il vérifie deux résolutions DNS, épingle l'adresse
approuvée, revalide chaque redirection et borne durée, taille encodée, taille décodée et ratio de
décompression. Le MIME est détecté depuis les octets pour HTML, PDF, texte et JSON. Un contenu non
pris en charge est un échec terminal ; aucun contenu actif n'est exécuté.

Les états de collecte sont :

- `pending` : connue et non traitée (`queued` reste lisible pour les données historiques) ;
- `fetching` : téléchargement sous bail ;
- `archived` : raw et decoded archivés, succès de collecte ;
- `unavailable` : réponse distante non disponible ;
- `blocked` : politique SSRF/domaine ;
- `failed_retryable` : timeout ou erreur réseau temporaire ;
- `failed_terminal` : taille, encodage ou type définitivement refusé.

`extracted` et `completed` sont des états historiques réservés à l'analyse. Le job de collecte ne
les produit plus, mais les reconnaît comme déjà archivés. Une source `archived`, `extracted` ou
`completed` n'est jamais retéléchargée.

Chaque source est persistée puis comptée dans la progression, quel que soit son résultat. Une
indisponibilité, un blocage ou un timeout ne coupe pas la boucle. Une panne de PostgreSQL, du blob
store ou un invariant canonique corrompu remonte en revanche comme panne systémique.

Le job réussit lorsque toute la boucle a été exécutée et qu'au moins une archive nouvelle ou
antérieure existe. Les autres résultats deviennent des avertissements visibles par source. Si
aucune archive n'existe, l'erreur contrôlée est `source_collection_no_success`. Le résumé structuré
est conservé dans un événement de provenance référencé par `output_reference`.

Les retries sont ciblés avec
`POST /api/subjects/{subject_id}/sources/{source_collection_id}/retry`. Une source bloquée ne peut
pas contourner la politique. Une nouvelle collecte globale ne retente pas silencieusement les
échecs antérieurs.

## Chaîne d'acquisition de repli

Le fallback ne démarre qu'après une commande opérateur sur une source en échec et sans document
attaché. L'ordre exact, y compris les entrées Firefox/WebKit non implémentées et HTTP/2/curl,
figure dans le [contrat M16](m16/ACQUISITION_ENGINE.md#ordre-du-registre). HTTP/2/curl signalent
`NOT_IMPLEMENTED` avec un résultat `skipped` et ne téléchargent rien. Les
téléchargements passent tous par la policy SSRF, les résolutions DNS épinglées, les domaines
interdits et les limites du collecteur. `Retry-After` est borné par le budget global et par
tentative. Les pages courtes, incohérentes, paywall, CAPTCHA ou erreur sont rejetées comme contenu
non admissible ; un statut HTTP `200` ne suffit pas. Les méthodes optionnelles restent désactivées
ou indisponibles tant que leur configuration, dépendance ou autorisation manque.

Chaque tentative écrit `strategy_name`, `strategy_version`, durée, statut HTTP, octets, SHA-256,
résultat et raison dans `collection_attempts` et dans l'événement de provenance. Le corpus
`REFERENCES` expose ces mêmes diagnostics par source. Les reçus d'archive et `SourceView` portent
la méthode, l'équivalence, la classe de preuve, la qualité et les hashes. Pour Bridge, ils portent
aussi l'identifiant de run/consultation et les hashes de prompt/réponse. Le workbench expose
`latest_attempt` et `archive_receipt`; l'historique complet reste persisté dans PostgreSQL.

Bridge ne reçoit que l'URL publique sans credentials, le titre et les métadonnées indispensables
après contrôle de `external_llm_allowed` et du TLP effectif (RED est refusé). Sa transcription
porte `model_generated=true`, `primary_source_verified=false`, `ioc_primary_verified=false` et
`evidence_class=model_contextual_unverified`. OCR porte `evidence_class=ocr_derived`; une extraction
tierce ou une corroboration ne deviennent pas primaires sans vérification indépendante. Un CORE
qui n'est disponible que sous forme Bridge/OCR/tierce impose `NEEDS_REVIEW` avec
`CRITICAL_SOURCE_MISSING`, même si des IOC confirmés existent ailleurs. Une copie indépendante
trouvée par Bridge discovery est archivée comme `independent_corroboration`, reste contextuelle et
ne peut jamais usurper l'identité primaire de la publication demandée. Une réponse modèle ambiguë
n'est jamais soumise de nouveau avant réconciliation ; seule une exécution `FAILED` avec
soumission vérifiée `not_submitted` peut être resoumise. L'endpoint HTTP `content` permet à un humain
de remplacer un fallback archivé par une archive vérifiée ; le CAS du service conserve l'ancien
document et ses blobs immuables. Les archives directes et les archives humaines déjà attachées ne
peuvent pas être remplacées et renvoient `409 source_already_archived`.

`COLLECTION_ACQUISITION_STRATEGY_ENABLED` et
`COLLECTION_ACQUISITION_STRATEGY_TIMEOUT_SECONDS` pilotent les probes. Le rendu navigateur
utilise `COLLECTION_BROWSER_CONTROL_SOCKET` (socket Unix) et le profil Compose
`playwright-acquisition`. La navigation distante reste désactivée par défaut par
`COLLECTION_BROWSER_NAVIGATION_ENABLED=false` et exige le proxy egress `BROWSER_EGRESS_PROXY_URL`.
Le sidecar Chromium rejoint uniquement le réseau interne dédié ; seul le proxy egress peut
sortir, après validation DNS/IP et policy de domaine. Le mode de rendu hors ligne, sur HTML déjà
collecté, reste disponible et bloque les requêtes secondaires. Aucun contournement de CAPTCHA,
furtivité ou rotation de proxy n'est prévu. HTTP/2/curl sont enregistrés comme non implémentés tant
qu'un adaptateur compatible avec le DNS épinglé n'existe pas.

Le temps maximal d'analyse isolée des PDF est configurable avec `PDF_PARSE_TIMEOUT_SECONDS`
(90 secondes par défaut, maximum 300). Cette limite s'applique aux PDFs reçus par collecte,
aux archives manuelles et aux extractions PDF de repli.

## Raw, decoded et document analyste

`source-raw` contient les octets après retrait du framing HTTP et avant décodage de
`Content-Encoding`; son hash est `encoded_sha256`. `source-decoded` contient les octets après
gzip/deflate ; son hash est `decoded_sha256`. Les deux blobs sont immuables et adressés par contenu.
`SourceDocument` conserve les deux références, tailles et hashes, ainsi que les URL demandée/finale,
MIME déclaré/détecté, titre, éditeur, date, TLP et identifiants de provenance.

Dans la production AW-010, `ProductionReferenceCorpusV1` capture pour chaque référence l’état
réel de collecte, sa provenance, et l’identité du `SourceDocument` effectivement rattaché à la
collecte, avec son `decoded_sha256`. Il ne recherche pas après coup le document le plus récent de
la même URL. Les sources core proviennent du `ProductionInputSnapshot`; les sources découvertes
par recherche sont collectées avec le service existant. Une source indisponible ou bloquée reste
représentée dans le corpus mais n’est pas éligible à l’extraction. La réutilisation cross-run
d’un artifact de références ne change ni son hash fonctionnel ni l’identité exacte des documents
qu’il décrit.

Ce corpus de production éditoriale est distinct du Reference corpus malware/investigation : les
deux contrats ne partagent ni module ni service.

Le fichier analyste et l'endpoint de téléchargement utilisent toujours le blob decoded et le MIME
détecté. Un document gzip HTML n'est donc jamais servi comme octets gzip sous une extension HTML.

Le nom logique suit exactement :

```text
{date-publication}_TLP {tlp}_{titre-article}_{publisher}.{extension}
```

Les caractères de contrôle et caractères de chemin sont neutralisés, Unicode est normalisé NFC,
la longueur UTF-8 est bornée et l'extension détectée est préservée. Une collision ajoute
`__{decoded_sha256_8}` avant l'extension. Les replis sont `date-inconnue`, `titre-inconnu` et
`publisher-inconnu`; le TLP vient toujours de la politique canonique.

## Workspace et téléchargement

Le workspace est une vue non canonique, supprimable et reconstructible. Les sources sont
matérialisées atomiquement sous `01_sources/original/{logical_filename}` depuis le blob decoded.
Son manifeste conserve les identifiants document/collection/candidat, chemins, deux blobs, deux
hashes/tailles, MIME, URL, métadonnées éditoriales, TLP, acquisition, méthode de matérialisation et
statut canonique. Les chemins, symlinks et collisions non identiques sont refusés.

`GET /api/subjects/{subject_id}/sources/{source_collection_id}/download` vérifie l'appartenance au
sujet et l'existence du blob decoded. La réponse utilise `Content-Disposition: attachment`, un
`filename` ASCII, `filename*` UTF-8, le MIME détecté et `X-Content-Type-Options: nosniff`. Aucun
chemin fourni par le client n'est accepté.

## Analyse ultérieure

Le parsing, les artefacts texte, claims, IOC, TTP, conversations et décisions humaines existants
restent conservés pour compatibilité, mais ne sont plus couplés à `source.collect`. Leur robustesse
et leur orchestration feront l'objet de l'incrément Analyse.
