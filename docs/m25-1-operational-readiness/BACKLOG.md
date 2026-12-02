# M25.1 — Backlog des défauts non bloquants

Ouvert le 2026-12-03 lors de la remise des commandes. Aucun chantier lancé pour ces éléments.

| ID | Défaut | Constat | Impact |
|---|---|---|---|
| B-01 | Latence `GET /api/investigations/{id}` | 8 mesures au repos (backend 0,1 % CPU, onglet navigateur fermé), boucle in-container vers `127.0.0.1:8000` : 8 236–9 135 ms pour 655 782 octets, après PERF (`676244cf` dans l’historique, images construites 2026-12-02 20:44). Avant PERF : 3,9–4,6 s mesurés dans le navigateur. Charge hôte ~3 pendant la mesure ; une mesure navigateur concurrente a donné 16,5 s. Cause non analysée. | L’enquête reste utilisable ; chargement lent. |
| B-02 | Rapports contradictoires | SHA déployé, image analysis-worker et Ghidra étaient incohérents entre documents ; corrigés par addendum (`HANDOVER_2026-12-03.md`). | Documentaire. |
| B-03 | Process pytest orphelin | PID 3590761/3590799 (worktree `m25-1-operator-screenshots`) actif depuis ~10 h, non lancé par cette session, non tué. | Consomme du CPU et peut fausser les mesures. |
| B-04 | Formulaires de findings non vus en rendu | Code présent dans le bundle servi (`InvestigationPanels.tsx`) ; l’enquête n’a aucun finding et aucune écriture n’a été faite. | À valider pendant l’usage. |
| B-05 | Aperçu du dossier Bridge non ouvert | Composant servi (`TaskConsultationContextPreview.tsx`) ; la carte « En revue » n’expose pas l’action ; non ouvert, rien envoyé. | À valider pendant l’usage. |
| B-06 | Vue Détections sans contenu à l’ouverture | La vue se charge sans en-tête de section (≈770 caractères de texte). Non analysé ; aucun test de règle lancé. | À regarder à la première qualification. |
