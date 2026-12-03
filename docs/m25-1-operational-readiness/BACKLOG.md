# M25.1 — Backlog des défauts non bloquants

Ouvert le 2026-12-03 lors de la remise des commandes. Aucun chantier lancé pour ces éléments.

| ID | Défaut | Constat | Impact |
|---|---|---|---|
| B-01 | Latence `GET /api/investigations/{id}` | 8 mesures au repos (backend 0,1 % CPU, onglet navigateur fermé), boucle in-container vers `127.0.0.1:8000` : 8 236–9 135 ms pour 655 782 octets, après PERF (`676244cf` dans l’historique, images construites 2026-12-02 20:44). Avant PERF : 3,9–4,6 s mesurés dans le navigateur. Charge hôte ~3 pendant la mesure ; une mesure navigateur concurrente a donné 16,5 s. Cause non analysée. | L’enquête reste utilisable ; chargement lent. |
| B-02 | Rapports contradictoires | SHA déployé, image analysis-worker et Ghidra étaient incohérents entre documents ; corrigés par addendum (`HANDOVER_2026-12-03.md`). | Documentaire. |
| B-03 | Process pytest orphelins | Arrêtés le 2026-12-03 (inactifs, 0 % CPU). Résolu. | Aucun. |
| B-04 | Formulaires de findings non vus en rendu | Code présent dans le bundle servi (`InvestigationPanels.tsx`) ; l’enquête n’a aucun finding et aucune écriture n’a été faite. | À valider pendant l’usage. |
| B-05 | Aperçu du dossier Bridge non ouvert | Composant servi (`TaskConsultationContextPreview.tsx`) ; la carte « En revue » n’expose pas l’action ; non ouvert, rien envoyé. | À valider pendant l’usage. |
| B-06 | Vue Détections sans contenu à l’ouverture | La vue se charge sans en-tête de section (≈770 caractères de texte). Non analysé ; aucun test de règle lancé. | À regarder à la première qualification. |
| B-07 | Tests préexistants en échec | 18 tests backend hors intégration (scripts confinés, bwrap, mwcp/capa dispatch) et 3 tests PostgreSQL échouent sur main dans cet environnement ; 7 erreurs tsc dans `frontend/e2e`. | Aucun impact runtime constaté ; à traiter hors usage. |
| B-08 | Stack `cti-m14-*` active | Conteneurs d'une ancienne mission tournent depuis 3 jours (worker ~50 % CPU) et chargent l'hôte. Non arrêtés (hors périmètre). | Peut expliquer B-01. |
| B-09 | Candidats de nettoyage laissés | Symboles publics sans référence interne (`PdfArtifact`, `SidecarPlaywrightAdapter`, `build_investigation_service`, `SupplementalRepairDecisionRequest`, `RenderIdentity`…), quatre scripts non référencés, exports API frontend non importés. Laissés par prudence. | Aucun. |
