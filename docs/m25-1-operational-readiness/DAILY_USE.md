# M25.1 — Usage quotidien

Parcours bref depuis l’interface AutoWork. Les résultats d’opérateur et avis Bridge restent non probants avant vérification humaine.

1. **Ouvrir une enquête.** Ouvrir le sujet, puis l’investigation en cours. Le cockpit propose six vues : Vue d’ensemble, Plan et tâches, Échantillons et résultats, Détections, Workspace et notes, Note de l’analyste.
2. **Choisir une tâche et l’attribuer à Codex.** Dans **Plan et tâches**, sélectionner une tâche prête et utiliser **Attribuer à Codex**.
3. **Ouvrir la session.** Dans **Agent et messages**, choisir **Ouvrir la session Codex CLI**. Vérifier que la tâche passe en cours et que la session apparaît dans les sessions actives.
4. **Suivre le bail.** Surveiller l’état, l’activité récente et le résultat dans la carte de tâche. En rejeu réel, les baux ont été renouvelés environ toutes les 60 secondes pendant 33 minutes. Les erreurs `lease_lock_busy` et `lock_timeout` font partie des cas de verrou documentés ; relire l’état de la tâche avant de reprendre.
5. **Lire et décider sur le résultat.** Dans **Résultats et preuves**, lire le contenu, sa révision, son SHA-256, sa provenance et son état. Choisir **Accepter le résultat** avec un motif, ou **Demander des modifications** et saisir la demande. Pour cette dernière action, le bouton **Confirmer** ne s’active qu’après une frappe réelle dans le champ. Une nouvelle version doit ensuite être relue. Laisser l’acceptation finale au responsable de l’enquête.
6. **Consulter Bridge.** Depuis la tâche, ouvrir **Demander à Bridge** et examiner l’aperçu du contexte de tâche avant tout envoi. Poser une question, puis envoyer explicitement. Dans le registre, lire la réponse en gardant son statut d’avis non probant. Si une réponse visible est éligible à la récupération, utiliser l’action de récupération et sa décision associée ; la récupération visible n’a pas été validée par un rejeu navigateur M25.1.

## Limites connues

- L’aperçu Bridge est partiel : le contexte de tâche est affiché, mais les omissions de références VT/observations du dossier final ne le sont pas complètement, et le hash affiché n’est pas lié à l’envoi.
- La récupération visible Bridge a des preuves de tests unitaires et PostgreSQL, sans parcours réel dans le navigateur.
- La phase PCAP dépend des observations disponibles et de la capacité/budget ; `has_pcap` ne prouve pas l’acquisition. La fiche par échantillon et les compteurs restent à compléter.
- `native.inspect` est indisponible sur le déploiement documenté et sa recommandation est masquée. Les lots L5, L6, L7 et L8 ne sont pas faits ; aucun verdict GO n’est acquis.
- L’état **En revue** signifie que le propriétaire doit décider. Un résultat soumis ou accepté ne devient pas automatiquement une preuve canonique ni un finding.
