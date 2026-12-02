# M25.1 — Usage quotidien

État vérifié le 2026-12-03 sur le déploiement `main@0404acca` (images construites au code `78948909`, seul `docs/` diffère), Alembic `0034_investigation_finding_author`. Voir `HANDOVER_2026-12-03.md`.

Accès : http://127.0.0.1:5173/ . Enquête à reprendre : `356be3c1-f3d0-4667-8cb5-d4713fb2316f` (sujet Homeland Justice `89fba5eb-29d3-4125-9170-70af3cebcc02`). Les résultats d’opérateur et avis Bridge restent non probants avant vérification humaine.

1. **Ouvrir une enquête.** Édition → sujet → onglet **Enquête / Avis de l’analyste** → ouvrir l’enquête en cours. Le cockpit propose six vues : Vue d’ensemble, Plan et tâches, Échantillons et résultats, Détections, Workspace et notes, Note de l’analyste.
2. **Créer ou choisir une tâche.** Dans **Plan et tâches**, le formulaire **Nouvelle tâche humaine** (bouton **Créer et prendre**) crée une tâche courte prise par l’analyste. Pour une tâche prête, **Attribuer à Codex** reste disponible.
3. **Ouvrir la session.** Dans **Agent et messages**, choisir **Ouvrir la session Codex CLI** et vérifier que la tâche passe en cours.
4. **Suivre le bail.** Surveiller état, activité récente et résultat dans la carte de tâche. Les erreurs `lease_lock_busy` et `lock_timeout` sont des cas de verrou documentés ; relire l’état de la tâche avant de reprendre.
5. **Lire et décider sur un résultat.** Dans **Résultats et preuves**, lire contenu, révision, SHA-256, provenance et état. **Accepter le résultat** (avec motif) ou **Demander des modifications** (le bouton **Confirmer** ne s’active qu’après une frappe réelle). L’acceptation finale revient à l’analyste. Le résultat de la tâche `e9ab5a32` est volontairement laissé **En revue**.
6. **Fiches échantillon.** **Échantillons et résultats** liste les échantillons et IOC avec une fiche par échantillon (état G3, disponibilité, source). Six échantillons attendent une qualification humaine ; rien n’est confirmé automatiquement.
7. **Findings humains.** Les formulaires **Proposer le finding** / **Réviser ce finding** (migration 0034, auteur humain persisté) sont présents dans le code déployé. Leur rendu navigateur n’a pas été démontré le 2026-12-03 (aucun finding dans l’enquête, aucune écriture faite).
8. **Notes et avis.** **Workspace et notes** : notes humaines, d’agent et Bridge, **Nouvelle note**, **Exporter**. **Note de l’analyste** : Avis v5 (non modifié), onglet **PDF** avec aperçu réel (PDF de 873,8 Ko prêt le 2026-12-03).
9. **Consulter Bridge.** Depuis une tâche éligible, **Demander à Bridge** ouvre l’aperçu du dossier avant tout envoi ; l’envoi reste explicite. La réponse est un avis non probant. Dans **Note de l’analyste**, **Demander une proposition à Bridge** est aussi disponible.

## Capacités d’analyse (conteneur analysis-worker)

Testées sur fixtures bénignes le 2026-12-03 (analyse réussie) : YARA (yara-python), tshark, Suricata (`-T` sur règle triviale), SMDA, inspection Office DOCX/RTF (module sans dépendance, dans le backend), CAPA (avec `-r /app/rules/capa`, comme le runner), FLOSS (PE bénin, options du runner). Aucune de ces preuves ne porte sur un échantillon réel. FLOSS ne prend pas en charge les ELF ; CAPA sans `-r` échoue faute de règles embarquées (le runner passe le chemin).

**Ghidra / `native.inspect`** : `GHIDRA_ENABLED=true`, `NATIVE_ANALYSIS_ENABLED=true`, `NATIVE_ANALYSIS_PROVIDER=ghidra_mcp` résolus par Compose à partir de `.env` (persistant). `scripts/ghidra_synthetic_e2e.py` : PASS sur un ELF synthétique de 126 octets. Aucune analyse Ghidra n’a été faite sur un échantillon réel ; aucun opérateur n’a encore appelé `native.inspect`.

## Limites connues

- Latence : `GET /api/investigations/356be3c1…` (656 Ko) mesuré à 8,2–9,1 s au repos (hôte chargé), au-dessus des 3,9–4,6 s antérieurs. Voir `BACKLOG.md` (B-01).
- L’aperçu Bridge est partiel : les omissions de références VT/observations du dossier final ne sont pas toutes affichées, et le hash affiché n’est pas lié à l’envoi.
- La récupération visible Bridge a des preuves de tests unitaires et PostgreSQL, sans parcours navigateur réel.
- La phase PCAP dépend des observations disponibles ; `has_pcap` ne prouve pas l’acquisition. Aucun verdict GO M25.1 n’est acquis (voir `FINAL_REPORT.md`).
- **En revue** signifie que l’analyste doit décider ; un résultat soumis ou accepté ne devient pas automatiquement preuve canonique ni finding.
