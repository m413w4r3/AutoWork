# M25 — Grille de qualité tirée des bulletins de référence

Source lue initialement : CN2609 pp. 21–23 (extraction texte). Complément 2026-11-30 : pages CN 8–9, 17, 21–27, 31, 41, 45 et RU 18, 34, 68, 83 extraites en texte et en images 60 dpi (`pdftoppm`) ; lecture visuelle de CN 21, 22, 24, 45 et RU 18, 83. Traits confirmés en image : encadré gris à titre violet, valeurs techniques en puces monospace sur fond clair, appels de note de bas de page numérotés, sous-titres de démarche à l'intérieur de l'encadré (« Limites méthodologiques », « Recherche d'autres emails associés »), figures légendées « Figure N : … » y compris à l'intérieur d'une Note, décompte explicite « n sur N disponibles sur VirusTotal ».

## Ce que fait une « Note de l'analyste » de référence (CN2609 p. 21–22)

1. **Part d'un manque ou d'une question précise de la source** : « Plusieurs commandes n'ont pas été documentées par Proofpoint… SYNC_REGISTER, SYNC_VERIFY… ».
2. **Preuve technique locale, nommée** : fonction/handler (`chrome.runtime.onMessage` vs `self.executeCommand()`), endpoints (`/api/extensions/register`, `/heartbeat`, `/commands`, `/ack`), codes HTTP déclenchant un comportement (401/403/404 → ré-enregistrement).
3. **Explique le mécanisme et sa conséquence** (quelles données sont forcées, ce que cela change pour la lecture du C2).
4. **Cadre la disponibilité des preuves** : « 2/3 échantillons disponibles sur VirusTotal », hash SHA-256 complet, nom de fichier.
5. **Rapporte les résultats négatifs avec leur portée** : recherche `content:` VT sur 5 adresses e-mail → « aucune des cinq requêtes n'a retourné de résultat, ce qui indique qu'aucun message … n'est indexé » (conclusion bornée à ce que le résultat permet).
6. **Placement** : encadré inséré juste après le passage qu'il complète ; sous-titres de démarche (« Recherche d'autres emails associés », « Analyse des fichiers déposés par msgbox.exe »).
7. **Sourcing** : notes de bas de page numérotées vers les publications tierces ; rapports par relations VT (fichiers déposés) explicités.
8. Style : français professionnel, phrases factuelles, valeurs techniques en monospace, pas de remplissage, pas d'attribution déduite d'un simple lien technique.

## Grille d'évaluation (0–5), à appliquer à l'article initial et enrichi
fidélité aux sources · précision technique · profondeur · valeur ajoutée · qualité des preuves · faits vs hypothèses · rigueur attributive · observations négatives · pertinence des détections · reproductibilité · rédaction · cohérence éditoriale · placement des notes · qualité visuelle. Une faiblesse de provenance/sécurité plafonne la synthèse, pas de moyenne masquante.

## Applicabilité à Homeland Justice
Les motifs de CN2609 transposables : (a) manques de la source CTI MOIS (commandes/endpoints/échantillons non détaillés) ; (b) recherche VT négative bornée ; (c) comparaison d'échantillons du même cluster ; (d) rigueur attributive (MOIS ↔ Homeland Justice) sans inférer l'attribution d'une relation fournisseur.
