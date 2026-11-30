# M25 — Baseline (2026-11-29)

- SHA de départ : `72adc0ab53e9b7634a0162961da42255d0758d8d` (main). Worktree : seule modification utilisateur préexistante = `infra/analysis-worker.Dockerfile` (pin `openjdk-17-jre-headless` retiré) — préservée, non committée.
- Alembic live : `0030_editorial_text_style_operation` (head).
- Stack `cti-bulletin-*` saine : frontend (127.0.0.1:5173), backend (8000), worker, job-recovery, analysis-worker, postgres, minio, redis. Relais Bridge (`atlas-core-atlas-relay-1`, `bridges-chatgpt-bridge-1`) up. Un second stack `cti-m14-*` existe (non utilisé).
- Navigateur : MCP Paseo browser (1 hôte). Utilisateur UI : `dev-analyst`. L'API backend directe renvoie 401 ; la lecture diagnostic passe par le proxy frontend (non utilisée comme preuve UI).
- Profils Paseo : Luna Audit/Focused/Implementer (codex gpt-6-luna), Orchestrator DeepSeek (deepseek-claude flash[1m] max), Orchestrator Sonnet. Providers actifs : claude, codex, deepseek-claude, deepseek-codex.
- Outils dans analysis-worker : suricata, tshark, java, floss, monodis, ilspycmd, jadx, yara-python 4.5.0 ; **absents** : binaire `yara`, `bwrap`, `typst` (typst présent dans le backend), ghidra (non trouvé dans PATH/opt — à revérifier via catalogue UI).

## Sujet — décision

Le sujet demandé « Attribution d'opérations de déstabilisation visant la France » n'existe pas sous ce titre. Édition Iran 2026-11 (985cf511) : deux sujets Shahid Shoostari — « …contre Charlie Hebdo » (f8c1561d) et « …prestataire d'affichage vidéo JO Paris 2024 » (3de84f3a).
- f8c1561d : format **Brève**, `no_subject_ioc`, 0 IOC, aucune enquête, onglet Article « Aucun contenu » (à contrôler dans l'atelier éditorial), 3 artefacts écartés `source_evidence_not_text_verifiable`, 8 avertissements (consilium.europa.eu access_blocked, EUR-Lex PDF illisible).
- Les deux Shoostari : 0 IOC → pas de matière technique pour une enquête sur échantillons.

**Sujet retenu (clause §3)** : *Homeland Justice — cyberespionnage visant les représentations diplomatiques européennes* (`89fba5eb-29d3-4125-9170-70af3cebcc02`) : 167 IOC confirmés (125 hash, 23 domaines, 18 IP, 1 URL), 0 enquête existante. Alternatives écartées : Prince of Persia (297 IOC, surtout domaines), DarkBlinders (123), Volant Manticore (déjà enquêté, cf. audit antérieur).
