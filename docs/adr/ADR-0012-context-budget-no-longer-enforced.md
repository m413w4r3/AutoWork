# Context budget no longer enforced — décision du propriétaire 2026-11-30

## Contexte

Les plafonds G2 `context_bytes` et `context_tokens` bloquaient des
consultations Bridge nécessaires à la rédaction et à la correction des Notes.
Bridge est un pont ChatGPT sans coût API; une rédaction peut mesurer environ
300k tokens.

## Décision

Le propriétaire de la politique décide le 2026-11-30 de ne plus appliquer ni
réserver ces deux dimensions. Elles restent dans `BudgetDimension` et les JSON
versionnés pour compatibilité. Les nouvelles propositions utilisent
`(1 << 53) - 1`, entier JSON exactement représentable, comme sentinelle non
bornée. Les enveloppes historiques gardent leurs valeurs finies sans migration;
l’admission les ignore. Une consommation mesurée peut rester informative.

## Conséquences

L’UI, ses formulaires d’extension et ses affichages ne présentent plus de
plafond ou de consommation de contexte. La proposition API conserve ses champs
requis avec la sentinelle non bornée. Aucun changement de schéma ni migration
de données n’est requis. Les mesures existantes et nouvelles restent
disponibles pour l’observation, sans bloquer l’exécution.

## Garde-fous conservés

Les plafonds VT, téléchargements, secondes d’outil et tours Bridge restent
appliqués selon leurs contrats. TLP, `external_llm_allowed`, la portée aux IOC
cités par l’article, CAS/idempotence, provenance et décisions G2/G3 ne changent
pas.
