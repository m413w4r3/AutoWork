# M25 — Qualité des Notes de l'analyste vs bulletins de référence

Références lues en texte et en image : CN2609 pp. 21–27, 41, 45 ; RU2609 pp. 18, 83 ; vignettes CN p. 24 et RU p. 83. Les pages 8–9, 17, 31 et RU 34/68 ont été extraites en texte mais n'ont pas changé la grille. Objet évalué : **Avis v4** (3 Notes, publication de base v3 `48d91dbb`, PDF réel 19 p., SHA-256 complets en monospace) et les Notes #1–#3.

Méthode : grille 0–5 de `REFERENCE_QUALITY.md`, appliquée à la Note et au rendu, pas au seul texte. Aucune moyenne masquante : une faiblesse de provenance ou de preuve plafonne le verdict.

| # | Dimension | Note | Justification mesurée |
|---|---|---|---|
| 1 | Fidélité aux sources | 3/5 | Les Notes décrivent fidèlement les observations VT et les affirmations de Dream ; aucune source n'est détournée. Portée limitée au corpus collecté (6 échantillons, 70 IOC), pas à l'article entier. |
| 2 | Précision technique | 3/5 | SHA-256 complets, tailles exactes, imphash `1bb93d541a713600920223b286863e9f`, 7 sections, 82 imports, dates VT. Pas d'offsets, de chaînes ni de désassemblage (outillage partiel : CAPA indisponible, FLOSS en erreur, parseurs Office absents). |
| 3 | Profondeur | 2/5 | Notes courtes (1–2 paragraphes) ; pas de reconstruction de mécanisme à partir des octets, là où CN2609 documente handlers, endpoints et codes HTTP. La rétro-conception reste au niveau métadonnées/PE partiel. |
| 4 | Valeur ajoutée | 3/5 | Note #3 apporte le regroupement par imphash/imports et borne l'inférence ; résultats négatifs utiles. Aucun nouveau protocole C2 ni nouvel échantillon qualifié. |
| 5 | Qualité des preuves | 4/5 | Observations canoniques citées par identifiant, références numérotées [1]–[6], « Références de la Note » avec SHA-256 **complets** en monospace ; garde d'acceptation `citations_invalid` active. Bruit de libellé « object_type raw = sample ». |
| 6 | Faits vs hypothèses | 5/5 | États Observé/Inféré explicites, conclusions bornées (« ne permet ni de confirmer ni d'exclure »), méta-commentaire de dossier retiré par correction ciblée. Aucune attribution déduite d'un lien technique. |
| 7 | Rigueur attributive | 4/5 | Candidats maintenus au statut candidat ; Phoenix v4 / MuddyWater non confondus avec Homeland Justice ; décisions G3 humaines « Incertain » motivées. |
| 8 | Observations négatives | 3/5 | Note #1 : absence d'octets → impossibilité de vérifier le mécanisme VBA. Note #3 : limites CAPA/FLOSS/SMDA. Manque une recherche VT négative chiffrée avec sa portée (type CN2609 « 0/5 requêtes »). |
| 9 | Pertinence des détections | 1/5 | Aucune règle YARA validée ni Suricata dans l'Avis v4 ; workbench YARA activé seulement en fin de recette. Suricata = NOT_APPLICABLE faute d'observation réseau/PCAP. |
| 10 | Reproductibilité | 3/5 | SHA-256, identifiants d'observation, outil et date sont cités ; la commande exacte d'analyse et les versions d'outil ne figurent pas dans la Note. Le PDF est pinné (version + SHA-256). |
| 11 | Rédaction | 3/5 | Français professionnel, phrases factuelles, vocabulaire CTI correct. Artefacts mécaniques : titre fusionné « Échantillons supplémentaires: » dans le corps, liste Markdown rendue en lignes « - … », libellé de référence répétitif. |
| 12 | Cohérence éditoriale | 3/5 | Notes #2/#3 cohérentes après F25/F33/F35 ; Note #1 (acceptée avant F25) conserve ses alias bruts `[E820-822]` et un sous-titre résiduel « Note de l'analyste ». |
| 13 | Placement des notes | 4/5 | Encadrés à l'ancre, juste après le paragraphe visé ; F34 réancre l'Avis sur la publication courante ; F35 corrige le flux de page (titre non orphelin). |
| 14 | Qualité visuelle | 4/5 | Encadré gris, titre violet, valeurs techniques en monospace, figure légendée, références lisibles 9 pt. Pas de sous-titres de démarche dans les encadrés, pas de figure dans la Note (CN/RU en ont). |

## Lecture d'ensemble

Les Notes M25 sont **structurellement proches** des encadrés CN2609/RU2609 (encadré, ancre, résultats bornés, références) et **nettement au-dessus** d'un simple résumé Bridge sur la provenance : chaque affirmation publiable est adossée à une observation canonique et la garde serveur refuse les alias non résolus.

Elles restent **analytiquement en dessous** des références sur trois points mesurés :
1. **Profondeur d'octets** : pas de code/strings/offsets/désassemblage exploités dans la prose (outillage confiné incomplet et parseurs Office absents) ;
2. **Observations négatives chiffrées** avec leur portée (requêtes VT, résultats 0/n) ;
3. **Détections** : aucune règle YARA validée dans le livrable au moment du PDF v4.

Verdict : la chaîne UI permet de produire une Note **de forme référence et de fond honnête mais limité** ; elle ne permet pas encore d'égaler le contenu technique des bulletins de référence sans compléter l'outillage d'analyse confinée et la boucle de détection.

## Mise à jour 2026-12-01 (orchestrateur final #2)

- **Avis v5 (F40)** : édition humaine réelle de la Note #3 (retrait du titre fusionné « Échantillons supplémentaires: »), texte Bridge d'origine conservé et référencé par SHA-256, citations [1]–[6] intactes, PDF 19 p. Côté grille, seul l'artefact mécanique visé change ; les dimensions restent celles du tableau (la cohérence éditoriale ne remonte pas au-dessus de 3/5 tant que la Note #1 garde ses alias bruts et que les libellés de références restent « sample »).
- **Session opérateur `448ed200` (Persistance)** : le rapport final (9 022 o) s'appuie sur des observations canoniques et apporte des **imports natifs exacts mesurés** (CreateFileW, WriteFile, FindFirstFileExW, SHGetFolderPathW, GetProcAddress, LoadLibrary*, SetEnvironmentVariableW…), des chaînes/offsets et une conclusion honnête (« persistance et modifications système non démontrées »). Cela améliore la précision technique (dimension 2) par rapport à l'Avis v4, sans atteindre les références : pas d'arguments d'appel, pas de références croisées, Ghidra indisponible, FLOSS/CAPA/SMDA en échec. La profondeur (dimension 3) reste limitée ; la grille de l'Avis v4 n'est pas réévaluée à la hausse sans nouveau PDF.
