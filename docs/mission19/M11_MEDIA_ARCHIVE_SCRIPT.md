# M11 — backfill opérateur des images de sources

Le pipeline de production archive automatiquement, par défaut, les images
référencées par les pages HTML/PDF déjà archivées, après extraction et avant
l’enrichissement éditorial. Le plafond par sujet est de 200 observations, comme
la valeur par défaut de ce script. Le pipeline conserve la cadence existante
entre sujets de la production; le délai de 5 secondes de ce script s’applique
également entre sujets, jamais entre deux images d’un même sujet.

Ce script reste disponible pour le backfill et la réparation manuels. Il lit,
pour chaque sujet, le dernier artefact `EXTRACTION` vérifié et les documents
sources déjà archivés. Le mode par défaut est un aperçu hors réseau : il compte
les pages HTML/PDF, les observations d’images et les enregistrements présents.
Il n’appelle pas l’archiver.

L’image du worker ne copie pas `scripts/ops` en entier. Le Dockerfile inclut
uniquement ce script par une instruction `COPY` ciblée. Après reconstruction
du worker, l’aperçu se lance ainsi :

```sh
docker compose build worker
docker compose up -d worker
docker exec cti-bulletin-worker-1 python /app/scripts/ops/m19_archive_source_media.py <SUBJECT_UUID>
```

Pour autoriser les téléchargements d’images référencées par les pages déjà
archivées, les deux drapeaux explicites sont obligatoires :

```sh
docker exec cti-bulletin-worker-1 python /app/scripts/ops/m19_archive_source_media.py \
  --execute --i-confirm-user-authorized-image-fetch \
  --max-images-per-subject 200 --delay-seconds 5 <SUBJECT_UUID> [SUBJECT_UUID ...]
```

Les sujets sont traités séquentiellement. Le script affiche des comptes et des
statuts, sans URL ni clé. Les blocages d’accès ou SSRF arrêtent le traitement.
Le pipeline automatique réutilise le même `SourceMediaArchiveService`, ses
filtres et sa politique SSRF; une panne d’image individuelle est enregistrée
comme statut et n’arrête pas l’enrichissement. La collecte automatique peut
être désactivée avec `PRODUCTION_SOURCE_MEDIA_ARCHIVE_ENABLED=false`; le
plafond configurable est `PRODUCTION_SOURCE_MEDIA_MAX_IMAGES_PER_SUBJECT`
(maximum 200).

Les valeurs de configuration proviennent de l’environnement du conteneur; le
script ne lit pas `.env`.
