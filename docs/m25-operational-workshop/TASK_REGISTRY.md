# M25 — Registre des corrections et délégations

Base : main 72adc0ab. Sous-agents : deepseek-claude / deepseek-flash[1m], mode auto, thinking max, worktrees isolés (Paseo). Le parent intègre et valide ; aucun push/merge.

| ID | Défaut | Agent | Worktree / branche | Statut |
|---|---|---|---|---|
| M25-F1 | UI-08 P1 : retry CAS enveloppe G2 pour effets externes (Bridge) | 7eb81c18 | m25-f1-envelope-retry / m25/f1-bridge-envelope-retry | livré 13076bd2 (agent fermé avant commit ; diff relu, tests rejoués par le parent : 19/19 + 204 passés, 2 tests PG ignorés faute de DSN) |
| M25-F2 | UI-09 P1 : message « Bridge a répondu » faux quand l'invocation a échoué ; libellé registre | 278909a2 | m25-f2-plan-message / m25/f2-plan-failure-message | livré 27e82551, diff relu par le parent ; tests agent : 6/6 ciblés, 1231/1231 suite, typecheck OK ; à intégrer + rejouer dans le navigateur |
| M25-F3 | UI-14 P1 : parseur de plan (28 pistes dont 15 parasites, champs vides) | 87d64f0b | m25-f3-plan-parser / m25/f3-plan-parser-leads (base m25/integration) | livré d00e43f9, 49 tests rejoués par le parent, mergé (ba569ae9) et déployé ; rejeu live : plan v2 = 9 vraies pistes (v1 = 28) |
| M25-F4 | UI-15 P1 : acceptation du plan refusée (422) car depends_on en prose non résolu | 94472d77 | m25-f4-plan-deps / m25/f4-plan-dependencies | livré e1fb2fce, 73 tests rejoués par le parent, mergé (48f5e0e2), déployé ; REJEU NAVIGATEUR OK : plan v2 accepté → 9 tâches (1 prête, 8 proposées) |
| M25-F5 | UI-17 P1 : « Attribuer à Codex » → transfer_handoff_too_large (409) brut | 2c9d25b4 | m25-f5-handoff / m25/f5-handoff-too-large | livré c52a93e3, 114 tests rejoués par le parent, mergé (bb39c0d7), déployé ; REJEU NAVIGATEUR OK : Libérer → Attribuer à Codex → « Passation v1 créée » → session Codex CLI ouverte |
| M25-F6 | UI-19 P1 : l'opérateur Codex ne reçoit que la référence de la passation, pas son contenu | b26c1525 | m25-f6-handoff-content / m25/f6-handoff-content-delivery | livré 0fa997c1 ; 820 tests sidecar rejoués par le parent ; mergé (c7951a62) ; déployé (backend + redémarrage agent hôte) ; REJEU : tâche bloquée → « Reprendre » → prête → Attribuer à Codex → Passation v2 → 2e session ouverte (résultat à lire) |
| M25-F7a | UI-23 P1 : bail de tâche (180 s) renouvelé seulement si le modèle appelle task.heartbeat → session `lost` + tâche `blocked` après ~3 min | 9aa2bfe8 | m25-f7a-lease / m25/f7a-session-lease-keepalive | livré 703bae93 ; 108+13 tests rejoués par le parent (agent : 831 sidecar, 161 backend) ; mergé (6878445a) ; déployé (backend + agent hôte) ; REJEU NAVIGATEUR : à faire avec F7b |
| M25-F7b (à lancer après F7a, même zone supervisor.py) | UI-24 P1 : l'opérateur n'a AUCUN outil de lecture (notes humaines/Bridge, résultats, plans, observations VT collectées) ; seules les entrées brief/handoff lui parviennent → paquet de contexte de tâche dans le cwd de session | — | — | livré cd66590a (agent : 833 sidecar, 228 ciblés ; mypy src OK) ; 158 tests rejoués par le parent ; mergé (849f5759) ; déployé (backend + agent hôte) ; REJEU : session Codex #3 (passation v3) ouverte — résultat à lire. Constat : Codex et Claude lisent leur cwd → pas d'outil MCP `context.read` ajouté ; le préambule disait à tort « no shell / only MCP tools » |
| M25-F8 | UI-26 P1 : réponse d'une consultation Bridge « lisible » mais invisible dans l'UI (registre + relecture de note) | 94be2e96 | m25-f8-bridge-answer / m25/f8-bridge-answer-visible | livré cca2a9e0 ; tests rejoués (29+5) ; mergé (c5cb5d0a) ; déployé ; REJEU NAVIGATEUR OK : « Lire la réponse » affiche la critique (SHA c0c6e3cd…, étiquette non probant) |
| M25-F9 | UI-27 P1 : le texte de la note n'est pas joint à « Demander à Bridge » (note_excerpt jamais envoyé) | e9646d72 | m25-f9-note-text / m25/f9-note-text-to-bridge | livré e43a2027 ; 13 tests rejoués (agent : 1242 front) ; mergé (04d53f0c) ; déployé ; REJEU NAVIGATEUR : case « Joindre le texte de la note à la demande » cochée, divulgation « 1730 caractères » affichée, consultation Interprétation envoyée |
| M25-F10 | UI-10/30/31 P1 : sélecteur de preuves des Notes (libellés opaques, recherche inopérante, bouton désactivé sans motif) | a157d817 (DeepSeek, ÉCHEC : 402 Insufficient Balance, 2 tentatives dont une reprise sur le même id ; aucune modification faite) puis 5e4069aa (Luna xhigh, nouvelle session, même worktree) | m25-f10-evidence-picker / m25/f10-note-evidence-picker | livré 63d68c99 (Luna) ; 72 tests ciblés rejoués (agent : 1245 front) ; mergé (f3262f96) ; déployé frontend ; REJEU NAVIGATEUR OK : recherche `3ac82839` / `40dead1e` / `3d6f69cc` retrouve échantillon + 12 observations, libellés « Rapport VirusTotal · fichier · … », « Comportement VirusTotal », « virustotal sample download · échantillon » ; bouton actif après sélection |
| (à créer) | UI-07 P2 progression du lot VT | — | — | à déléguer |
| (à créer) | UI-03 P2 ancre directe vers le formulaire G2 | — | — | à déléguer |

Règle : pas de redéploiement backend tant que le lot VT 356be3c1 est en cours (interromprait la requête). Frontend-only seulement après vérification.

## Intégration (parent)
- Branche `m25/integration` (main checkout) = 72adc0ab + F1 + F2 (917b8fb8). Non poussée.
- Redéploiement non destructif : `docker compose -f compose.yaml -f compose.models.yaml up -d --build --wait backend worker job-recovery frontend` (override models conservé ; analysis-worker non touché pour préserver la modif Dockerfile de l'utilisateur). Alembic reste 0030.
- Replay navigateur : « Demander un plan à Bridge » → invocation `running` (admission passée). F1 non démontrable en concurrence réelle : le lot VT avait été interrompu par un redémarrage machine ; validation F1 = offline + admission OK sans contention.
| M25-F11 | UI-34 P1 : écran blanc en modifiant un plafond du formulaire « Étendre l'enveloppe » (currentTarget lu dans un updater) | 6129e550 (Luna high) | m25-f11-extension-crash / m25/f11-extension-form-crash | livré 1eb5c453 ; 87 tests ciblés rejoués (agent : 1247) ; mergé (8d3bcb1f) ; déployé frontend ; REJEU NAVIGATEUR OK : saisie des plafonds sans crash, extension confirmée (contexte 2 000 000 tokens / 8 Mo ; VT et téléchargements inchangés) |
| M25-F12 | UI-37/38 P1 : la correction de Note ne transmet pas le texte à corriger ; une réponse Bridge non-Note devient « Texte proposé » acceptable ; libellés de propositions ambigus | ea326e4c (Luna xhigh) | m25-f12-revision-context / m25/f12-note-revision-context | en cours |

## Blocage fournisseur (2026-11-30)
DeepSeek flash : `API Error: 402 Insufficient Balance` sur F10 (reprise sur le même agent id refusée aussi). Les sous-agents DeepSeek sont indisponibles jusqu'à recharge du solde ; repli sur Luna xhigh (autorisé par la mission pour les corrections bornées). Les agents F1–F9 avaient tous terminé avant ; aucun travail perdu.

## Session orchestrateur 2026-11-30 (suite)
| ID | Défaut | Agent | Branche | Statut |
|---|---|---|---|---|
| M25-F12 | UI-37/38 : correction de Note sans texte source, réponses non-Note acceptables, table [E…]→observation | ea326e4c (Luna xhigh) | m25/f12-note-revision-context | livré a444b170+3137f8f9 ; 315 backend + 76 frontend rejoués ; mergé 060e8f17 ; décision : rejet serveur des alias non résolus = OUI (garde citations_invalid conservée) |
| M25-F13 | Demande 1 : plafonds G2 context_tokens/context_bytes supprimés (décision propriétaire 2026-11-30, ADR-0012) | 69963d55 (Luna xhigh) | m25/f13-remove-context-budget | livré 6089dd75 SANS tests exécutés → 21 échecs ; corrigé par F13b |
| M25-F13b | cohérence tests/consommation informative | 2ca2dc87 (Luna xhigh) | m25/f13b-budget-tests-consistency | 4cdd1b77 (commité par le parent) ; 730 tests ciblés rejoués verts ; mergé + déployé |
| M25-F14 | UI-25 sweep orphelins dans le backend ; fin de session lisible (migration 0031) | f59688e8 (Luna xhigh) | m25/f14-sweep-via-backend | 22513d09, 3 régressions trouvées par le parent |
| M25-F14b | correction des 3 régressions | c413e1a9 (Luna high) | m25/f14b-fix-regressions | 17840d17 ; 113 tests rejoués ; mergé 01a0b2c7 ; déployé, alembic 0031 appliqué |
UI-18 non modifié (transfert avec open_session=false, ouverture = action séparée rejouable).
Session Codex #4 (passation v4) ouverte depuis l'UI : ff4cff92.
| M25-F15 | UI-29 cause: index de contexte sans IDs/SHA-256 (n'inclut que les observations citées) → inventaire borné VT/échantillons/MD5→SHA-256 | 8d2ccd12 (DeepSeek flash max) | m25/f15-context-pack-inventory | d0ac8080 ; 57 tests rejoués ; mergé ce8b9a4f ; déployé ; REJEU session #5 : 9 appels d'outils signés (vt.file_report ×6, sample.analyze ×3) |
| M25-F16 | UI-39: correction de Note refusée (note_revision_reference_unresolved) alors que c'est le chemin de réparation | cda66a9a (DeepSeek) | m25/f16-revise-with-unresolved-refs | 9bd6d449 ; 434 tests ciblés rejoués ; mergé 5bbc88b8 ; déployé ; REJEU UI à faire |
| M25-F17 | UI-41: keepalive de bail arrêté définitivement sur RelayOutcomeUnknown (relais mono-thread occupé par sample.analyze) → session lost/lease_expired à 399 s | cae945e6 (DeepSeek) | m25/f17-keepalive-transport-tolerance | en cours (sidecar → redémarrage agent hôte requis) |
| M25-F18 | UI-42: contrainte PG ck_budget_reservation_amounts_values vs consommation de contexte informative (migration 0032) | f113e07a (Luna xhigh) | m25/f18-context-commit-constraint | 4862080a ; 421 tests rejoués ; mergé + déployé ; REJEU RÉEL : consultation Bridge de correction réussie (`succeeded`, #14) |
| M25-F19 | UI-40: acceptation de Note refusée `analyst_observation_not_supported` (aucun finding dans l'enquête) ; message d'erreur sans motif | 12e66062 (Luna xhigh) | m25/f19-note-acceptance-citations | f04297d3 ; 333 backend + 79 frontend rejoués ; mergé b867fa75 ; déployé ; REJEU RÉEL : Note acceptée → Avis v1 enregistré (1 Note) |
| M25-F20 | UI-28 troncature silencieuse du dossier de note à 8 000 car. | edc64f93 (DeepSeek) | m25/f20-note-question-truncation | en cours |
| M25-F21 | UI-21/22 champ chemin de note + sélecteur d'échantillon illisible | 0bbecbec (DeepSeek) | m25/f21-notes-ui-labels | en cours |
| M25-F22 | UI-18 attribution + passation atomiques | 088cd887 (DeepSeek) | m25/f22-atomic-assign-handoff | en cours |
| M25-F23 | UI-12/07 compte rendu du lot VT interrompu + progression | ad2818c7 (DeepSeek) | m25/f23-vt-batch-honesty | en cours |
| M25-F24 | UI-44: aperçu PDF de l'Avis « indisponible » : ValueError « Graph edges cannot point to the same node » (investigation_graph_source.project) | a474d5b5 (DeepSeek) | m25/f24-preview-graph-self-edge | en cours |
| M25-F20 | (livré) UI-28 dossier de note transmis intégralement | edc64f93 | m25/f20-note-question-truncation | c286dff4 ; 15 tests rejoués ; mergé ; déployé |
| M25-F21 | (livré) UI-21/22 | 0bbecbec | m25/f21-notes-ui-labels | ec31b45e ; 22 tests rejoués ; mergé ; déployé (manque API : nom/type/taille d'échantillon) |
| M25-F23 | (livré) UI-12/07 compte rendu du lot VT | ad2818c7 | m25/f23-vt-batch-honesty | 59d5431c ; 73 backend + 180 frontend rejoués ; mergé c0642379 ; déployé ; REJEU UI à faire |
| M25-F24 | (livré) UI-44 aperçu PDF | a474d5b5 | m25/f24-preview-graph-self-edge | 0601a7d7 ; 22 tests rejoués ; mergé ; déployé ; REJEU RÉEL : PDF 18 p., 0 avertissement, Note rendue p.14 (log : auto-boucles écartées) |
| (parent) | régression F12 : BRIDGE_RESPONSE_UNUSABLE non mappé (KeyError→500) | parent | m25/integration | 3808e346 ; 22 tests ; déployé |
| M25-F25 | UI-46 : alias [E820] bruts et titre dupliqué « Note de l'analyste / Faits clés » dans le PDF ; nature observation | a3122002 (Luna xhigh) | m25/f25-note-citations-rendering | en cours |
| M25-F22 | (livré) UI-18 compensation attribution/passation | 088cd887 | m25/f22-atomic-assign-handoff | ba498725 ; 150 backend + 114 frontend rejoués ; mergé ; déployé 86228de1 ; tests PG non exécutés ; rejeu du chemin d'échec impossible à provoquer |
| M25-F25 | (livré) UI-46 citations numérotées + liste de références, titre « Observation de l'analyste » | a3122002 | m25/f25-note-citations-rendering | 3874d0f9 ; 89 backend + 84 frontend rejoués ; mergé 86228de1 ; déployé ; REJEU RÉEL partiel : titre OK sur PDF de la Note v1 (acceptée avant F25, alias conservés) ; 2e Note en cours pour valider la projection d'acceptation |
| M25-F27 | UI-61/62 résultat opérateur lisible + session terminée ≠ perdue | 0919e612 (Luna xhigh) | m25/f27-operator-result-visible : 77bdef88 ; 126 tests frontend rejoués par le parent (tsc OK) ; mergé ab986593 ; déployé ; REJEU RÉEL OK après sync workspace (UI-63) |

## Session orchestrateur Sonnet 32623534 (2026-11-30 ~15h–16h) — aucun correctif lancé, seulement diagnostics
| ID | Défaut | Agent | Statut |
|---|---|---|---|
| scout UI-50 | cause racine rapports VT omis du dossier | c64c1878 (Luna high, lecture seule) | livré : garde voulue (bucket evidence/SHA/JSON VT), défaut = UX (avertissement avant envoi) ; tests non exécutés |
| scout UI-60 | Article « Aucun contenu » après édition atelier | c47b9d59 (Luna high, lecture seule) | livré : worker marque la publication stale, /content 404 voulu, défaut UX + base d Avis stale (STALE_BASE) ; voir UI_FRICTIONS UI-60 |
| F26 (à créer) | UI-50 : avertir avant envoi que les rapports VT cochés seront omis (+ motif) | — | à déléguer |
| F27 (à créer) | UI-61 : afficher le contenu du résultat opérateur (Résultats et preuves) ; UI-62 libellé session terminée vs perdue | — | à déléguer (priorité haute pour la rétro-conception) |
| F28 (à créer) | UI-60 selon le scout | — | à déléguer après diagnostic |
| F29 (à créer) | PDF-01 keep-with-next de l'encadré de Note ; PDF-02 références (hash complets, police) ; PDF-03 reprojection Note #1 | — | à déléguer |
| F30 (à créer) | UI-51/52/53 : « Insérer une Note » ouvre le formulaire ; tri/filtre des propositions ; libellés de tâches | — | à déléguer |

## Orchestrateur final (2026-11-30 ~19h30) — base ab986593
| ID | Défaut | Agent (Luna) | Branche | Statut |
|---|---|---|---|---|
| M25-F28 | UI-43 réconciliation humaine advisor needs_review + message sans code brut | c5e419d4 (xhigh) | m25/f28-human-reconcile | lancé |
| M25-F29 | UI-47 sélecteur de preuves (doublons, récap N sélectionnées) | bc5e9b3b (high) | m25/f29-evidence-picker | LIVRÉ 751652df ; 85 tests rejoués par le parent ; mergé ; récap à insérer dans BridgeRequestPanel (après F30) |
| M25-F30 | UI-48/49/51/52/53 formulaire Note (consigne Rédiger, ancre lisible, ouvrir formulaire, tri propositions, libellés tâches) | 1ab1d98d (high) | m25/f30-note-form-anchor | lancé |
| M25-F31 | UI-60 message « publication obsolète » vs « aucun contenu » | 56f399a6 (high) | m25/f31-stale-article-msg | lancé |
| M25-F32 | UI-63 synchro auto du résultat opérateur | 4234b299 (xhigh) | m25/f32-operator-result-autosync | lancé |
| M25-F33 | PDF-01/02/03 rendu encadré Note | 90b8ffb1 (high) | m25/f33-note-pdf-layout | LIVRÉ 7d9f5b09 (agent n a pas rejoué les tests) ; parent : 1 attente de test corrigée, 62 tests test_typst_rendering verts ; mergé ; rendu réel à rejouer (PDF bloqué par UI-67) |
| M25-F30 | (livré) UI-48/49/51/52/53 | 1ab1d98d | dcb93524 ; agent n'avait pas pu lancer vitest ; parent : 1 test faux (prop contrôlée) corrigé, 88 tests opinion/ verts + tsc ; mergé fbdbabd8 ; récap F29 inséré dans BridgeRequestPanel |
| M25-F31 | (livré) UI-60 409 publication_stale + message Article | 56f399a6 | 3afbc5bc ; parent : 18 backend + 8 frontend rejoués ; mergé |
| M25-F34 | UI-67 réancrer l'Avis sur la publication courante (rebase pour publication régénérée, Notes à revoir) | 4ddd9fab (Luna xhigh) | m25/f34-opinion-rebase-regenerated | lancé |
Incident git (parent, 2026-11-30) : mon `commit -am` a embarqué le Dockerfile utilisateur et un `stash pop` a appliqué un vieux stash ; nettoyé par le parent (HEAD 20182aca). Règles : add chemin par chemin, jamais stash.
| M25-F32 | (livré) UI-63 synchro auto du résultat | 4234b299 | 22f961f9 ; parent : 119 tests tasks + tsc ; mergé ; tests backend non exécutés par l agent (non nécessaire : frontend seul) |
| M25-F28 | (livré) UI-43 réconciliation humaine « Marquer comme échouée » + message sans code brut | c5e419d4 | 9b6ca9d3 ; parent : 44 tests backend (reconcil/human/needs_review) + 89 tests frontend opinion/ + tsc ; conflit BridgeRequestPanel résolu à la main (F30 + F28) ; mergé d17e388c |
| M25-F34 | (livré) UI-67 POST /opinions/{id}/rebase-current-publication + bouton « Actualiser l'Avis sur la publication courante » | 4ddd9fab | 69574294 ; l'agent n'avait exécuté aucun test backend ; parent : 3 tests rouges → bug réel (`_validate_citations` refusait une Note dont l'ancre a disparu bien que marquée `anchor_review_required`) corrigé + 2 tests cassés corrigés ; 91 tests analyst_opinion*/opinion_note*/preview verts ; 65 tests Typst réels verts ; frontend 1284 verts. `test_analyst_opinion_domain::…projection_is_versioned…` ÉCHOUE déjà sur la base d17e388c (préexistant, non lié) |
| M25-F35 | régression Typst réelle (bloc d Avis absent après F33) + 2 attentes périmées depuis F25 | 407dcf61 (Luna xhigh) | m25/f35-typst-note-regression | lancé ; à relire/rejouer/fusionner par l orchestrateur suivant |

## Orchestrateur final DeepSeek (2026-11-30 ~21h) — base 9f7fcf58
| ID | Défaut | Agent | Branche | Statut |
|---|---|---|---|---|
| M25-F35 | régression Typst (page 2) + attentes F25 périmées | agent Luna 407dcf61 (commits ea58b302 + 79a3c9b9) | m25/f35-typst-note-regression | ea58b302 (attentes) commité par le parent après rejeu ; 79a3c9b9 (sticky limité au titre) relu et rejoué par le parent : chp_parity 20/20, rendering+placement 65/65, article03 1/1 ; fusionné e5be82bb |
| M25-F36 | UI-72 : revue humaine YARA (DetectionReviewPanel) inaccessible dans le cockpit M25 | 5cecdb61 (Luna xhigh) | m25/f36-cockpit-detections | lancé |
| (parent) | activation par défaut RULE_WORKBENCH (`compose.models.yaml`) | parent | m25/integration | 9f472761 ; vérifié : `printenv RULE_WORKBENCH_ENABLED=true`, tous les outils rule.* disponibles (worker yara-python 4.5.0) |
| (parent) | fixtures de tests périmées F19/migrations 0031-0032 | parent | m25/integration | e70f7337 ; 31/31 |
| M25-F37 | UI-72b : outils rule.* absents de la surface opérateur (allowlist broker + manifeste + shim) | c2efb068 (Luna xhigh) | m25/f37-operator-rule-tools | 4ecaae5b ; diff relu (5 fichiers, +442), tests rejoués par le parent : 72 verts (broker + host sessions + shim contract) ; fusionné 92d6eac9 ; déploiement avec F36 (backend+frontend+agent hôte) |
| M25-F38 | UI-76/UI-77 : récupérer une réponse Bridge visible non consommée (provenance visible_recovery, humain, motif, SHA-256, CAS/idempotence, une adoption, aucun renvoi) | 6e43c11e (Luna xhigh) | m25/f38-visible-recovery | lancé (base 92d6eac9) |
| M25-F39 | Priorité utilisateur : exposer les outils statiques de lecture/mesure aux sessions opérateur (evidence.get, strings.list, imports/méthodes/ressources/types, features.*, signatures.candidates, Ghidra…) | 087f0a67 (Luna xhigh) + F39b 03e8bf47 | m25/f39-operator-static-tools | livré d04491ca ; parent : 3 rouges (schéma shim `field.data.read`, assertion broker) → F39b ; 77 verts rejoués ; fusionné 81c994ef ; **VU en réel** : session `448ed200` appelle `sample.get_feature_pack` ×3 et `article.get_claims` ×2 |
| M25-F40 | Édition humaine auditée des Notes (provenance `human_edit`, texte Bridge original conservé, re-approbation, CAS/idempotence) | 7e748bfc (Luna xhigh) + F40b c82be5d4 | m25/f40-human-note-edit | livré bd655d46 + e7793140 ; fusionné 2bba19e0 ; **VU en réel** : Note #3 éditée → Avis v5 DRAFT `e44a3894…`, `human_edit` complet, PDF 19 p. ; 10 tests `human` rejoués verts |
| M25-F41 | F38 inopérant : claims créées `advisor.consultation.v1`, filtrées `advisor.consult` dans 5 lecteurs (dont 2 SQL) | 5e4dcee3 (Luna xhigh, session fraîche) | m25/f41-advisor-claim-family | livré 286d8b5b (7 fichiers, +108/−6) ; parent : 65 tests rejoués worktree + checkout, 266 tests connexes, ruff OK ; fusionné `50d9f9ce` ; **déployé** ; **VÉRIFIÉ EN RÉEL** : éligibilité `214c3289` corrigée (bouton actif), motif précis pour `5f0b4abd`, tentative de récupération → 409 `bridge_run_unresolved` (run bridge `failed`, sans preview) |
| M25-UI83 (doc) | Résultat opérateur soumis avec une révision périmée du handoff (UI-83) ; correct revision importée après sync ; resoumission pilotée par une session fraîche | — (décision/process, pas de code) | — | documenté UI_FRICTIONS UI-83 ; contournement appliqué (Demander des modifications → nouvelle session → resoumission `rev-535056fc…`) |
| M25-F41 note | décision de compatibilité : famille canonique `advisor.consultation.v1` + alias hérité `advisor.consult` accepté par constante `ADVISOR_CONSULTATION_CLAIM_FAMILIES` ; aucun changement de schéma | — | — | — |
