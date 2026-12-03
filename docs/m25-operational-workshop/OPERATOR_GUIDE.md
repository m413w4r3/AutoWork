# Guide de l'analyste — mener une investigation et produire une Note de l'analyste depuis l'interface

Ce guide décrit le parcours **normal depuis l'interface**, avec les libellés réellement affichés par le cockpit M25 (recette du 29–30 novembre 2026, sujet *Homeland Justice*, enquête `356be3c1`). Il n'explique aucun contournement par SQL ou API. Les passages **⚠ Limite constatée** décrivent un comportement observé qui peut vous bloquer, avec le geste à faire.

Principes :
- Le **Bridge** (ChatGPT) conseille et rédige, mais n'est **jamais une preuve**. Ses avis portent « non probant ».
- Une **note locale** ou un **résultat d'opérateur** est un contexte de travail, **pas une preuve** tant qu'il n'est pas vérifié ; un résultat accepté reste « résultat déclaré ».
- La **provenance est vérifiée par le serveur** : un refus de garde (citations, G2, politique) n'est pas un bug à contourner.
- Rien ne s'exécute automatiquement : chaque étape externe (VT, Bridge, session) demande une action humaine.

---

## 1. Ouvrir un sujet de l'édition
1. Page d'accueil **Éditions** → **Ouvrir l'édition** (ex. « Iran — novembre 2026 »).
2. Le tableau **Sujets et état de production** liste les sujets, leur TLP et l'avancement (Références, Extraction, Périmètre des preuves, Synthèse, Enrichissement, Assemblage).
3. **Ouvrir le sujet** sur la ligne voulue.
Choisissez un sujet avec des **IOC** (onglet IOC) : un sujet à 0 IOC (format *Brève*) n'offre pas de matière technique.

## 2. Lire l'article et les sources
Barre du sujet : **Article · IOC · Sources et fichiers · Pipeline · Enquête / Avis de l'analyste**.
- **Article** : texte produit, version, **Télécharger le PDF**, **Ouvrir l'atelier éditorial**. La section RÉFÉRENCES peut être très longue.
- **IOC** : inventaire des indicateurs. **Sources et fichiers** : documents archivés. **Pipeline** : état de production et avertissements non bloquants.
- Pour lire l'article paragraphe par paragraphe avec ses références, utilisez la vue **Note de l'analyste** (§ 18).

## 3. Lancer une investigation
Onglet **Enquête / Avis de l'analyste** → bloc **Synthèse et enquêtes du sujet** → bouton de l'enquête existante (`En cours · run … · synthèse … · version`) ou **Lancer l'atelier d'investigation** sur la **Synthèse exacte à investiguer** (version, SHA-256 canonique, état « Vérifiée »).
Une seule enquête existe par version de synthèse. Le cockpit s'ouvre avec six vues : **Vue d'ensemble · Plan et tâches · Échantillons et résultats · Détections · Workspace et notes · Note de l'analyste**.
**⚠ Limite constatée (UI-51)** : sur un onglet neuf, l'enquête existante n'est pas présélectionnée ; elle se trouve dans le repli **Synthèse et enquêtes du sujet** et le seul bouton visible hors repli est « Lancer l'atelier d'investigation » (risque de doublon). Ouvrez le repli et cliquez la ligne **En cours** ; ne lancez pas une seconde enquête.

## 4. Comprendre et gérer les autorisations (G2)
**Vue d'ensemble** → section **Autorisations / budgets G2** (repliée).
- **Enveloppe G2 initiale** : lectures VirusTotal, téléchargements, Bridge, divulgation TLP. Renseignez **Motif de la décision**, cochez la confirmation, **Approuver l'enveloppe**.
- **Budget et consommation** : tours Bridge, unités VT, téléchargements, secondes d'outil, **tokens et octets de contexte**. Les plafonds de contexte sont informatifs depuis l'ADR-0012 (la consommation est suivie, elle ne bloque plus la rédaction).
- **Étendre l'enveloppe** : motif + confirmation obligatoires. **Révoquer l'enveloppe** coupe les droits externes.
**⚠ Limite constatée** : chaque rédaction **et chaque correction** de Note renvoie le dossier de preuves sélectionné (un rapport VT ≈ 100 Ko). Préférez **peu de preuves ciblées** ; surveillez « Tokens de contexte ».

## 5. Déclencher la collecte initiale
**Vue d'ensemble** → **Bootstrap et inventaire IOC** → **Lancer le lot de lectures VT** → cochez « Je confirme lancer le lot… » → **Confirmer le lancement**. Le lot fait des lectures et téléchargements VirusTotal **réels** dans les limites G2.
**⚠ Limite constatée** : requête longue (≈ 1 h pour 420 opérations) ; ne redémarrez pas le backend pendant son exécution. Après une interruption, la Vue d'ensemble affiche un récapitulatif par statut (F23) ; ne relancez pas à l'aveugle.

## 6. Retrouver les échantillons et prendre une décision G3
Vue **Échantillons et résultats** : recherche par IOC/hash, filtres (Type, Seed/découvert, Disponibilité, **État G3**, Source), onglets **IOC et échantillons** / **Résultats et analyses**. Les valeurs de hash sont affichées **intégralement** ; chaque ligne a **Détail** et **Copier**.
- *Seed* = déjà dans l'article ; *Candidat — décision G3 humaine requise* = trouvé par pivot ; *Pivot VT* = source du candidat.
- Beaucoup de seeds ne sont connus que par **MD5** (« Non établie ») : non acquérables tant que le SHA-256 n'est pas résolu.
**Décision G3 (humaine)** : cliquez **Détail** sur l'échantillon → dépliez **Historique et décision humaine G3** → choisissez la **Décision G3** (`Candidat`, `Lié`, `Incertain`, `Confirmé par décision humaine`, `Rejeté par décision humaine`) → **Motif de la décision (obligatoire)** → cochez **Je confirme cette décision G3** → **Enregistrer la décision G3**. La décision est versionnée et attribuée à l'identité serveur.
- *Confirmé* ou *Rejeté* exigent **au moins une observation** de la même enquête ; *Incertain* n'en exige pas.
- Une décision *Incertain* documente honnêtement un candidat non tranchable (ex. SHA-256 sans octets) ; elle ne promeut rien.
**⚠ Limite constatée (UI-71)** : le formulaire est dans un repli et le bouton reste désactivé sans dire lequel des prérequis manque (motif vs case de confirmation). Vérifiez les deux.

## 7. Commander un plan au Bridge
**Plan et tâches** → **Plan Bridge** → champ « Question facultative pour Bridge » → **Demander un plan à Bridge**. « Opération longue : Bridge peut mettre plusieurs minutes ».
Consigne qui a produit un plan exploitable (à adapter) :
> Révise ton plan en le restituant sous forme exploitable en tâches. Garde uniquement les pistes d'investigation. Pour chaque piste, utilise ce gabarit : un titre « ### Piste N — <titre court> » suivi de puces étiquetées : Objectif ; Justification CTI ; Affirmations de l'article visées ; Preuves de départ ; Échantillons ; Outils (parmi ceux réellement disponibles) ; Prérequis ; Intérêt ; Critères de conclusion ; Limites ; Dépendances. Distingue ce qui est déjà documenté de ce qui serait nouveau.
Le **Registre des consultations Bridge** liste chaque demande ; **Lire la réponse** déplie le texte (SHA-256, « Avis Bridge — non probant »). Un échec affiche désormais son motif (budget G2, indisponibilité) et non plus « réponse non parsée ».

## 8. Examiner les pistes proposées
Sélectionnez une version (« Version 2 · Partiellement parsé · 9 piste(s) »). Chaque piste affiche OBJECTIF, JUSTIFICATION CTI, PREUVES DE DÉPART, OUTILS, LIMITES, DÉPENDANCES. « Partiellement parsé » = certains champs manquent (ex. références d'affirmations inconnues du Bridge) ; ce n'est pas bloquant.

## 9. Créer et affecter des tâches
Cochez « Je confirme l'acceptation de cette version… » → **Accepter le plan et créer les tâches**. Les tâches sont **Proposée / Prête / Attribuée / En cours / En attente d'instruction / En revue / Bloquée / Terminée / Annulée**.
- Une tâche **Proposée** n'est pas encore attribuable : elle devient **Prête** quand **toutes ses dépendances sont terminées** (le graphe de dépendances du plan est respecté).
- Sur une tâche **Prête** : **Je prends cette tâche**, **Attribuer à Codex**, **Attribuer à Claude Code**, **Transférer**.
- L'attribution crée une **passation versionnée** (« Passation v1 créée pour Codex CLI — aucune session ouverte pour l'instant »), pas une session.
**⚠ Limite constatée (UI-18)** : si l'attribution échoue, la tâche peut rester « Attribuée » sans passation ; faites **Libérer la tâche** puis attribuez de nouveau.

## 10. Ouvrir une session opérateur
Tâche attribuée → onglet **Agent et messages** → **Ouvrir la session Codex CLI** (proposé seulement si le sondage des capacités atteste le confinement isolé). La session reçoit la passation et un dossier `context/` (inventaire VT/échantillons/MD5→SHA-256, notes liées à la tâche).
La tâche passe **En cours** ; le panneau **Sessions actives (1)** affiche l'état, la dernière activité, le dernier résultat.
**⚠ Limite constatée (UI-70)** : l'alerte « aucune session ouverte » peut rester affichée après l'ouverture ; fiez-vous à l'état **En cours**.
**⚠ Limite constatée** : les outils réellement disponibles dépendent du déploiement. Vérifiez dans le contexte de session ou la Vue d'ensemble ; les outils indisponibles sont listés avec leur motif (ex. `rule_workbench_disabled` avant activation).
**Outils statiques de mesure (F39, vérifiés en réel)** : une session opérateur dispose de `evidence.get`, `strings.list`, `references.imports`, `methods.list`, `resources.list`, `types.list`, `field.data.read`, `sample.get_feature_pack`, `sample.extract_obfuscated_strings`, `features.common`, `features.explain`, `samples.compare`, `signatures.candidates`, `article.get_claims`, `assembly.inspect`, `method.decompile` et `ghidra.*` (list_imports, list_functions, search, xrefs, decompile_function). Chaque appel réussi produit une observation canonique `tool_call` (source = nom de l'outil) étiquetée « Tool output is untrusted provider or analysis data » : utilisable comme preuve de mesure, jamais comme conclusion. Précisez dans l'instruction les SHA-256 cibles et demandez des offsets/noms exacts ; l'opérateur ne doit pas exécuter les échantillons.
**⚠ Limite constatée (UI-79)** : « Envoyer l'instruction » sur une session **En cours** met la consigne en file ; elle n'est délivrée qu'à la fin du tour courant (session `awaiting_instruction`). L'UI n'indique pas ce délai.

## 11. Communiquer avec un opérateur pendant son travail
Onglet **Agent et messages** : « Instruction à envoyer (mise en file si la session est occupée) » → **Envoyer l'instruction** ; **Voir les sorties**, **Transférer**, **Interrompre la session**, **Afficher le journal borné**. Depuis une note : **Envoyer à l'agent** (choisir la tâche, écrire la question, **Transmettre l'instruction**).

## 12. Examiner et vérifier un résultat
Onglet **Résultats et preuves** de la tâche : **Résultat déclaré — Non probant avant vérification**, **État de vérification : En attente de revue**, **Contenu du résultat déclaré** (fichier, révision, SHA-256, texte complet).
1. Si le message « Résultat soumis mais pas encore synchronisé » apparaît, cliquez **Actualiser** (onglet Workspace et notes) puis rouvrez l'onglet ; depuis F32 la synchronisation est automatique à la soumission, mais un workspace déjà ouvert peut nécessiter un rafraîchissement.
2. Lisez le contenu, puis **Accepter le résultat** (motif obligatoire) ou **Demander des modifications**. Accepter termine la tâche et débloque les dépendantes ; cela ne crée **aucun finding** et ne promeut **aucun candidat**.
3. Ne confondez pas « session terminée » et « tâche réussie » : un résultat accepté reste une déclaration vérifiée par l'humain, pas une preuve canonique.

## 13. Notes et workspace
**Workspace et notes** : explorateur (Notes humaines, Notes d'agent, Notes de Bridge, Résultats, VirusTotal, Plans, Échantillons de référence, Tous les fichiers), **Actualiser**, **Nouvelle note**, **Exporter**.
- **Nouvelle note** : renseignez **Chemin de la note** (créée dans `notes/humaines/`, `.md` ajouté automatiquement) puis **Contenu Markdown** → **Enregistrer la note**.
- Actions d'une note : **Copier le chemin exact · Éditer · Associer à une tâche · Envoyer à l'agent · Demander à Bridge · Créer une observation · Versions & provenance**.
- **⚠ Limite constatée (UI-68/UI-69)** : après **Enregistrer la note**, cliquez **Actualiser** pour la voir dans l'explorateur ; après **Associer à une tâche** (« Annotation enregistrée »), la liaison est bien persistée mais l'en-tête peut encore afficher « Aucune tâche associée » jusqu'au rechargement.
- Un message « Workspace local indisponible » = l'agent hôte est arrêté (voir § 24).

## 14. Discuter d'une note ou d'un résultat avec le Bridge
Sur une note : **Demander à Bridge** → type **Interprétation** ou **Critique**, question, case **Joindre le texte de la note à la demande** (cochée par défaut ; le nombre de caractères transmis est affiché) → **Demander à Bridge de relire**. La réponse se lit dans **Plan et tâches → Registre → Lire la réponse** (« Avis Bridge — non probant »).
Exemple de question : « À partir de la note jointe, propose une stratégie de pivot pour trouver de nouveaux échantillons liés aux six candidats : quels champs des rapports VT exploiter, dans quel ordre, avec quels critères écarter les faux rapprochements, et quelle décision G3 humaine prendre avant d'associer un candidat ? Cite uniquement ce qui figure dans la note et le dossier ; signale ce que tu ne peux pas affirmer. »

## 15. Faire émerger de nouvelles pistes
La réponse du Bridge propose des priorités (relations de fichiers, similarité, noms, domaines, dates, tags). Un candidat « **Pivot VT** » n'est **pas** confirmé : il exige une décision **G3 humaine** (§ 6). Une similarité de taille n'est qu'une piste.

## 16. Règles YARA et Suricata
Le **workbench YARA** est activé par défaut (`RULE_WORKBENCH_ENABLED=true`) et adossé à yara-python dans l'analysis-worker. Parcours :
1. Une tâche de détection (ex. « Développement et validation de règles YARA ») est attribuée à un opérateur ; sa session dispose des outils **rule.propose**, **rule.propose_from_candidates**, **rule.propose_bridge**, **rule.revise**, **rule.compare**, **rule.test**, **rule.get**.
2. L'opérateur propose une règle à partir de **marqueurs mesurés** (imports, chaînes, offsets issus des analyses confinées) puis la **teste** sur le corpus de quarantaine. Une règle qui ne compile pas est refusée ; une règle compilée n'est **pas** une règle validée.
3. Revue humaine : cockpit → onglet **Détections** → **Règles et essais facultatifs** (candidat, version, SHA-256 de la source, source YARA dépliable, rapports d'essai). **Approuver** ou **Rejeter** avec un motif ; un match est une correspondance d'octets, pas une attribution.
**⚠ Limite constatée** : sans corpus étiqueté réel, la sensibilité n'est pas calculable ; un seul positif ne valide pas la règle.
**⚠ Limite constatée (01/12)** : les outils `rule.*` sont bien présents au catalogue d'une session (F37) et la boucle a été **réellement appelée** (session VBA/YARA `7d6c7608` : `signatures.candidates` ×6 puis `rule.propose_from_candidates` → statut `empty` ; comparaison `partial_feature_coverage`, 4 packs manquants/8, prévalence goodware non mesurée) → **aucune version de détection créée**. La tâche « Développement et validation de règles YARA » reste **Proposée** (dépend de VBA et Phoenix). Ne présentez pas une règle compilée en atelier comme validée ; un seul positif ne vaut pas validation.
**Suricata** : les outils `network.suricata_*` exigent des observations réseau/PCAP. **Sans PCAP ni trafic observé, la détection réseau est NOT_APPLICABLE** — ne rédigez pas de règle Suricata « au jugé ».

## 17. Formaliser les constats et les limites
Les findings s'alimentent depuis les observations et résultats vérifiés. Dans une Note, indiquez l'**état** (Observé / Inféré / Non résolu) et la **relation aux références** (Confirme / Réfute / Nuance / Sans relation tranchée).

## 18. Rédiger une Note de l'analyste
Vue **Note de l'analyste** : l'article est en lecture seule, **+ Insérer une Note** sous chaque paragraphe ; le formulaire est dans le sous-onglet **Notes N**.
1. Cliquez **+ Insérer une Note** (le formulaire s'ouvre) ou sélectionnez la cible : **Cible de note sélectionnée : Section 3, §2 · …**.
2. **Sélection avancée** → **Observations disponibles** : **Rechercher une observation** (libellés lisibles « Rapport VirusTotal · fichier · 3ac828391654… », « Comportement VirusTotal », « analyse statique d'un échantillon · échantillon »). Cochez les observations utiles ; le récapitulatif **N observations sélectionnées** et **Tout retirer** sont affichés près du bouton d'envoi. **Choisissez peu de preuves** (§ 4).
3. **Action demandée à Bridge** : **Rédiger** / **Réviser / corriger (note Bridge existante requise)** / **Critiquer**. En mode **Rédiger**, la zone **Consigne pour Bridge (facultatif)** permet de cadrer angle, ton et limites.
4. **Bloc de l'avis visé** et **Qualification et contenu vérifiable** : état, relation, **Tâche liée** (titres lisibles).
5. **Demander à Bridge**. Le bouton reste désactivé sans référence cochée (le motif s'affiche).
**⚠ Limite constatée (UI-31 résiduel)** : la liste est plafonnée à 50 observations affichées ; la recherche ne retrouve pas les observations par nom d'outil source et il n'y a pas de pagination au-delà de « Afficher plus d'observations ». Ciblez par hash d'objet.
**⚠ Limite constatée (UI-50)** : un rapport VT fichier n'est transmis au Bridge que si son blob est citable (bucket evidence, SHA concordant, JSON VT cohérent) ; sinon il est remplacé par une carte « Référence VT omise » et le Bridge ne voit que id/SHA. L'UI n'avertit pas encore avant l'envoi : préférez les observations `virustotal.sample_download` / analyses confinées.

## 19. Demander une correction
Sous-onglet **Propositions N** → filtre **Par statut** / **Par ancre** → **Examiner la proposition** → **Demander une correction à Bridge** (le formulaire passe en « Réviser / corriger » ; la zone de consigne est plus bas) → **Envoyer la demande de correction**.
- Le texte stocké de la proposition est transmis avec la demande (F12) ; une réponse sans texte de Note n'est plus acceptable (statut « Réponse sans texte de Note »).
- La table **[E…] → observation** de la proposition permet de vérifier chaque alias avant d'accepter ; les alias non résolus sont refusés par le serveur (`citations_invalid`).
**⚠ Limite constatée (UI-64/65)** : le Bridge ajoute parfois un paragraphe de méta-commentaire sur le dossier ; demandez explicitement « ne pas commenter le dossier » dans la consigne. Un échec « Échec avant envoi » peut survenir après plusieurs minutes d'attente (indisponibilité) ; renvoyez la consigne.

## 20. Choisir l'emplacement dans l'article
Le sélecteur d'ancre affiche des libellés lisibles (`Section 3 · §2 — L'analyse du projet VBA révèle… · remplace la note existante`). Une Note se place **à proximité immédiate** du passage qu'elle complète, pas en fin d'article.

## 21. Atelier éditorial
**Ouvrir l'atelier éditorial** (depuis le sujet ou une proposition) : titre, chapeau, sections, paragraphes, tableaux, figures et légendes. **Modifier le texte** d'un paragraphe → **Enregistrer** (≈ 20 s).
**⚠ Limite constatée (UI-56)** : l'atelier **ne connaît pas les Notes de l'analyste** — aucun marqueur, aucune édition de Note. La prose d'une Note se modifie uniquement **par le Bridge** (autorité `bridge_only`, ADR-0011), via une correction ciblée demandée depuis la vue Note.
**⚠ Limite constatée (UI-57/58/59/60)** : une édition dont une source est indisponible est refusée (`manual_edit_evidence_not_admitted`) avec un message qui ne dit pas quelle source ; enregistrer une édition peut marquer la publication `stale` — l'onglet Article affiche alors **Publication obsolète après modification éditoriale — reconstruire la publication** (F31) et l'Avis épinglé sur l'ancienne publication doit être réancré (§ 22).

## 22. Accepter une Note, obtenir l'Avis et l'aperçu PDF
Proposition → cochez « J'ai relu ce texte et ses références ; je confirme qu'il peut être publié à cet emplacement » → **Accepter** (ou **Refuser**). L'acceptation est une décision humaine qui intègre la Note à l'**Avis** ; approbation et publication restent des décisions distinctes.
- Sous-onglets **Notes N | Propositions N | Avis vN | PDF**. L'Avis affiche les Notes ancrées, la base de publication et le SHA-256 ; **Approuver l'avis vN · SHA-256 …** est une décision distincte (hors périmètre d'une simple recette).
- **PDF** : aperçu Typst réel (brouillon non approuvé). Les Notes sont rendues en encadrés « Observation de l'analyste » avec citations numérotées et **Références de la Note** (SHA-256 complets en monospace).
- **Si l'Avis est épinglé sur une ancienne publication** (publication régénérée) : bouton **Actualiser l'Avis sur la publication courante** → **Confirmer l'actualisation** → nouvelle version DRAFT de l'Avis. Les Notes conservent leurs ancres ; celles dont l'ancre a disparu sont marquées à revoir.
**⚠ Limite constatée (UI-46/PDF-03)** : une Note acceptée **avant** l'arrivée du rendu par citations conserve ses alias bruts `[E…]` et un sous-titre résiduel ; il n'existe pas encore de bouton « reprojeter » cette Note.

### Éditer humainement une Note (F40, vérifié en réel le 2026-12-01)
Dans « Notes existantes », chaque Note porte un bouton **Éditer la Note** (la vue rappelle : « Bridge reste l'auteur du texte d'origine. Une édition humaine est attribuée et crée une nouvelle version ; approbation et publication restent des décisions distinctes. »).
1. **Texte exact de la Note** : le texte courant (max. 6 000 caractères) ; modifiez-le sans toucher aux appels `[1]…[n]` si vous voulez conserver les mêmes références.
2. **Motif obligatoire** (max. 4 000 caractères) : pourquoi vous éditez.
3. Cochez **Je confirme la création d'une nouvelle version DRAFT de l'avis**, puis **Confirmer l'édition**.
Résultat : une **nouvelle version DRAFT** de l'Avis est créée ; le texte Bridge d'origine et ses empreintes restent conservés (`bridge_note_text_sha256`, version d'origine) ; l'édition est attribuée à l'identité humaine avec un horodatage. L'UI indique alors « L'avis vN est un nouveau brouillon après édition humaine. Il doit être revu et approuvé de nouveau avant publication. » — **Approuver l'avis vN** reste une décision humaine distincte. Le refus d'une identité non humaine est couvert par les tests du serveur (l'API exige une identité humaine vérifiée et refuse `human_edit` forgé).

## 22 bis. Récupérer une réponse Bridge visible non consommée (F38)
Quand une consultation a échoué côté AutoWork alors que la réponse était visible dans l'onglet ChatGPT, le **Registre des consultations Bridge** (panneau plan) propose **Récupérer la réponse visible** avec un **Motif de récupération** et la case « Je confirme récupérer le texte actuellement visible comme avis non probant. ».
Procédure prévue : saisir le motif → récupérer → vérifier le texte, son SHA-256, la provenance `visible_recovery` et l'étiquette **non probant** dans le registre. L'adoption est unique (CAS/idempotence), ne renvoie aucune requête au Bridge et ne produit ni finding ni preuve exploitable.
**⚠ Limite constatée (UI-78, corrigée par F41 le 01/12)** : avant F41, le bouton restait désactivé avec « Aucun ModelRun Bridge unique n'est associé à cette invocation » alors qu'il existe exactement un ModelRun Bridge par invocation. Cause : les claims étaient enregistrées avec la famille `advisor.consultation.v1` mais les lecteurs filtraient `advisor.consult` (5 sites, dont 2 requêtes SQL). Après F41 (déployé) : `214c3289` redevient éligible ; `5f0b4abd` affiche le motif précis « La soumission Bridge n'est pas ambiguë » ; la récupération de `214c3289` renvoie **409 `bridge_run_unresolved`**. Limite indépendante : une réponse vue par l'humain mais **non capturée par l'extension Bridge** (run `failed`, `preview_json` vide) n'est pas récupérable ; le repli honnête est la note humaine (« la réponse visible a été copiée par l'analyste »). Un test positif exige une consultation fraîche dont la réponse est capturée pendant l'échec ou un onglet cible encore vivant.

## 23. Interrompre et reprendre
Rechargez la page à tout moment : décisions, tâches et notes sont conservées. Une tâche **Bloquée** → onglet **Agent et messages** → **Reprendre** (« Tâche reprise : elle est de nouveau prête ») → **Attribuer** → **Ouvrir la session**. Ne relancez jamais une opération externe ambiguë (lot VT, téléchargement) : vérifiez d'abord l'état ; les invocations ambiguës s'affichent avec leur action de réconciliation.

## 24. Erreurs et indisponibilités courantes
| Message / situation | Cause probable | Que faire |
|---|---|---|
| « Workspace local indisponible — Agent workspace indisponible » | agent hôte arrêté (redémarrage machine) | démarrer l'agent hôte (`make host-agent-up`), actualiser |
| « Note enregistrée » mais absente de l'explorateur | synchro workspace non relancée | **Actualiser** |
| « Tâche — Aucune tâche associée » après liaison | affichage non rafraîchi | recharger ; la liaison est persistée |
| « Échec avant envoi » (consultation Bridge) | refus avant envoi ou indisponibilité en cours d'attente | consulter **Budget et consommation**, relancer la consigne |
| « Acceptation refusée … citations_invalid » | alias [E…] non résolus | demander une correction retirant les alias non résolus, ou une nouvelle rédaction avec les bonnes observations |
| « Réponse sans texte de Note » | réponse Bridge non publiable | ne pas accepter ; demander une correction |
| « Demander à Bridge » désactivé | aucune preuve sélectionnée / confirmation manquante | cocher une observation (et la case de confirmation G3 le cas échéant) |
| « Session perdue » | bail expiré / hôte arrêté | **Reprendre**, nouvelle passation |
| « Publication obsolète » (onglet Article) | édition éditoriale ayant marqué la publication stale | reconstruire la publication (Pipeline), puis **Actualiser l'Avis sur la publication courante** |
| Bouton G3 « Enregistrer la décision G3 » désactivé | motif vide ou case « Je confirme cette décision G3 » non cochée | remplir les deux |
| Règle YARA « candidate » sans positif réel | corpus non étiqueté | considérer la sensibilité non calculable ; ne pas publier comme validée |

## Évolutions M25.1

Le cockpit comporte désormais six vues : **Vue d'ensemble · Plan et tâches · Échantillons et résultats · Détections · Workspace et notes · Note de l'analyste**.

- Dans une session de tâche, `task.get` permet à l’opérateur de relire l’état de sa tâche. Les références de résultats fichier sont typées et validées ; une révision provenant d’une autre session peut être adoptée. Une référence reste un résultat déclaré, non une preuve canonique.
- Le registre Bridge permet la récupération d’une réponse visible éligible. L’adoption de la réponse récupérée et la résolution associée d’une claim en revue sont implémentées ; l’action « irrécupérable » permet de conclure lorsqu’une réponse ne peut pas être récupérée. **La récupération visible n’a pas été rejouée en navigateur réel** : ces évolutions sont couvertes par les tests unitaires/PostgreSQL rapportés, pas par un parcours Bridge réel.
- La collecte comporte une phase PCAP dépendante des observations de comportement et des capacités/budgets disponibles. Les compteurs et la fiche détaillée par échantillon restent incomplets ; `has_pcap` indique une disponibilité signalée, pas une acquisition accomplie.
- Avant d’envoyer une demande Bridge depuis une tâche, l’aperçu du contexte de tâche assaini affiche un SHA-256, des catégories, des comptes et des éléments masqués. La couverture reste partielle : les omissions VT/observations du dossier final ne sont pas toutes exposées et le hash n’est pas lié à la requête envoyée.
- La recommandation `native.inspect` est masquée quand la capacité n’est pas disponible dans le déploiement.
- Les erreurs `lease_lock_busy` et `lock_timeout` font partie des cas de verrou documentés.
- Pour **Demander des modifications**, renseigner le motif dans le formulaire : le bouton **Confirmer** ne s’active qu’après une saisie clavier réelle. Le rejeu R4b a soumis une seconde version, qui reste en attente de revue jusqu’à la décision humaine.
