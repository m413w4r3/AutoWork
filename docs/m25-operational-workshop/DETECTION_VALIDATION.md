# M25 — Validation des détections (YARA / Suricata)

État au 2026-11-30. Sujet Homeland Justice, enquête 356be3c1.

## Environnement et activation

- `RULE_WORKBENCH_ENABLED` : `true` dans le backend déployé (vérifié `printenv`), épinglé dans `compose.models.yaml` (commit 9f472761) pour qu'un `.env` local ne le désactive pas ; valeurs par défaut du dépôt déjà à `true` (`compose.yaml` `${RULE_WORKBENCH_ENABLED:-true}`, `cti_app.config.rule_workbench_enabled=True`).
- Moteur : **yara-python 4.5.0** dans `analysis-worker` (vérifié `python3 -c "import yara"`). Le backend n'a **pas** de binaire `yara` ; il utilise le worker (ou `IsolatedYaraRunner` bwrap+CLI, indisponible ici).
- Inventaire opérateur après activation : `rule.get`, `rule.propose`, `rule.propose_bridge`, `rule.propose_from_candidates`, `rule.revise`, `rule.operator_syntax_fix`, `rule.test`, `rule.compare` — tous annoncés disponibles par `GET /operator-status`.
- Revue humaine : panneau **« Règles et essais facultatifs »** (`DetectionReviewPanel`) ; depuis F36 (commit 64a529a4, fusionné c0f1c015, tests frontend 1285 verts), il est exposé dans le cockpit M25 via l'onglet **« Détections »**. Décisions `approve`/`reject` motivées, avec statut de validation, rapports d'essai (rôles, positifs/négatifs réels vs synthétiques, métriques de sensibilité/faux positifs), limites connues.

## Constat de câblage opérateur (mesuré)

Le catalogue réel d'une session opérateur (`config/catalog.py` de la session `eabeac28`, lisible dans le dossier de session) **ne contient aucun outil `rule.*`** : advisor.consult, analysis.run_script, archive.extract_member, contribution.import, handoff.submit, instruction.*, note.capture, sample.analyze, shodan.*, task.*, vt.*. Les trois sources de la surface fermée (`agentic_tool_broker.AGENTIC_REGISTRY_TOOLS`, `host_operator._AGENT_SESSION_TOOL_ROWS`, `sidecars/workspace_agent/sessions/catalog.py`) n'ont aucune entrée `rule.*`. Le workbench était donc **activé côté backend mais non atteignable par une session** : un opérateur Codex ne peut ni proposer ni tester de règle, et le Bridge (`advisor.consult` type `yara_draft`) ne peut pas être persisté sans `rule.propose_bridge`.
→ Correctif **F37** (Luna xhigh, branche `m25/f37-operator-rule-tools`) : exposer la boucle `rule.*` avec schémas bornés, fail-closed si workbench indisponible, tests de cohérence manifeste/catalogue/broker. Résultat à intégrer et rejouer avant de conclure.

## Test supplémentaire hors workflow (clairement étiqueté)

Une règle candidate a été écrite **à la main** à partir des invariants mesurés du groupe A (observations `e45d4b0c…`, `c6dffc7f…`, `08202227…` ; rapport opérateur Classification) :

```yara
import "pe"

rule M25_sysProcUpdate_groupA_candidate
{
    meta:
        description = "Candidat de regle YARA pour le groupe A (3 PE sysProcUpdate) - compile seulement, non valide"
        reference = "observations e45d4b0c, c6dffc7f, 08202227"
        sample1 = "1883db6de22d98ed00f8719b11de5bf1d02fc206b89fedd6dd0df0e8d40c4c56"
        sample2 = "3ac8283916547c50501eed8e7c3a77f0ae8b009c7b72275be8726a5b6ae255e3"
        sample3 = "3d6f69cc0330b302ddf4701bbc956b8fca683d1c1b3146768dcbce4a1a3932ca"
    condition:
        uint16(0) == 0x5A4D and
        filesize < 400KB and
        pe.imphash() == "1bb93d541a713600920223b286863e9f" and
        pe.number_of_sections == 7 and
        pe.number_of_imports == 82
}
```

- **Compilation** : `yara.compile(source=…)` → **OK** avec yara-python 4.5.0 (worker). La première tentative sans `import "pe"` a échoué (`undefined identifier "pe"`), ce qui confirme que la compilation est réellement exécutée.
- **Scan** : non exécuté — les octets restent en quarantaine/MinIO et le seul chemin produit est `rule.test` (surface opérateur). Un scan manuel hors workflow n'a pas été tenté.
- **Verdict** : *compilée ≠ validée*. Aucun positif/négatif mesuré, aucune sensibilité, aucun faux positif évalué. Cette règle ne doit pas être publiée ni présentée comme validée.

## Suricata

**NOT_APPLICABLE** dans cette enquête : aucune observation réseau/PCAP n'a été collectée (A08), l'API réseau n'expose ni lecture de captures ni décodage de paquets, et les outils `network.suricata_*` exigent des observations de trafic. Écrire une règle Suricata à partir du seul article serait une invention non mesurée ; l'abstention est la conclusion honnête.

## Constats réels complémentaires (2026-12-01, session opérateur `448ed200`)

- **F37 vérifié au catalogue** : la session réelle de la tâche Persistance expose les huit outils `rule.get/propose/propose_from_candidates/propose_bridge/revise/compare/test/operator_syntax_fix` (grep du `config/catalog.py` de la session). Aucun n'a encore été appelé : la tâche YARA est **Proposée** (dépendances VBA `ready`, Phoenix `proposed`) et la tâche en cours est Persistance. Le workbench est donc câblé côté session, mais la boucle n'est pas exercée de bout en bout dans cette recette.
- **F39 — écart de mesure natif** : `references.imports` et `methods.list` passent par le chemin d'analyse .NET ; sur les trois PE natifs, `references.imports` renvoie **`POLICY_DENIED`** avec `result.available_reason = "dotnet_metadata_not_found"`, `file_format = "non_dotnet_or_native_pe"` et `recommended_native_tool = "native.inspect"` (observation `24bc5ce3…`, SHA blob 4c9458d4…). Or `native.inspect` n'est pas exposé à la surface opérateur et n'a **aucun runner REA** (port « à fournir », `investigation_native_tools.py`) ; `ghidra.*` est bien exposé mais l'analysis-worker **n'a ni binaire Ghidra ni `analyzeHeadless`** (vérifié dans le conteneur : seul `monodis` présent). `ilspycmd`/`floss`/CAPA échouent par ailleurs. Conséquence : les noms d'imports natifs ne sont pas mesurables par l'opérateur déployé ; `sample.get_feature_pack` ne donne que le **compte** (82) et `strings.list` ne voit pas la table d'imports. C'est une limite outillage, pas un défaut de provenance : l'opérateur doit l'énoncer honnêtement.
- **Détections** : `detection_candidate_versions` = 0 ; l'onglet « Détections » affiche « Règles et essais facultatifs — Aucune règle proposée. » (F36 vérifié).
- **Boucle rule.* réellement appelée (01/12, session VBA/YARA `7d6c7608`)** : `signatures.candidates` ×6 (statut `partial`) ; candidat retenu `kernel32.dll!createthread` (feature_key `43611c6a…`, support mesuré **3/3**, `qualified=false`, seul rejet `goodware_prevalence_unknown`) ; puis **`rule.propose_from_candidates`** (invocation `54fd1003…`) → **statut `empty`, candidat `not_proposed`, refus `p09_source_provenance_unresolvable`** (« source_id non résolu pour les mesures »). Aucun identifiant de règle n'est émis ; `rule.test` n'a pas pu être lancé ; **aucune version de détection** (`detection_candidate_versions` = 0) ; l'onglet « Détections » reste vide. Conclusion : le câblage F37/F39 est réel et l'appel aboutit au backend, mais la **provenance des mesures de feature pack** (`source_id: null`) bloque la proposition (UI-85) ; la prévalence goodware reste non mesurée et un 3/3 ne vaudrait pas validation.

### Matrice mesurée des outils F39 sur les 3 PE natifs (session `448ed200`, 23:52–23:2x UTC)

| Outil | Résultat réel | Observation |
|---|---|---|
| `evidence.get` | OK ×9 | observations lues et citées |
| `sample.get_feature_pack` | OK ×4 | imphash/tailles/sections/compte d'imports/chaînes dénombrées |
| `article.get_claims` | OK ×2 (1 vide) | claims E730/E739/E771/E775/E760/E796 |
| `samples.compare` | PARTIAL ×1 | artefact `family_feature_comparison`, certains échantillons sans feature pack |
| `signatures.candidates` | PARTIAL ×2 | artefact 18,7 Mo ; candidats mesurés non qualifiés (ex. ascii `kernel32.dll!closehandle`, positif sur 4 échantillons, `qualified=false`, rejet `goodware_prevalence_unknown`) ; raisons `feature_pack_missing` par SHA |
| `features.common` | PARTIAL ×1 | limite `limit` dépassée au 1er appel (UI-82) |
| `features.explain` | PARTIAL ×1 | observation `features.explain` produite |
| `strings.list` | POLICY_DENIED | outil .NET ; PE natif |
| `methods.list` | POLICY_DENIED | outil .NET ; PE natif |
| `resources.list` | POLICY_DENIED | outil .NET ; PE natif |
| `references.imports` | POLICY_DENIED ×4 | `dotnet_metadata_not_found` ; `native.inspect` non exposé |
| `ghidra.search` / `list_functions` / `list_imports` | UNAVAILABLE ×3 | aucun binaire Ghidra/`analyzeHeadless` dans l'image worker |
| `sample.extract_obfuscated_strings` | FAILED ×5 | FLOSS 3.1.1, exit 1, sortie vide (`e3b0c442…`) |

Conclusion : la surface F39 permet une **mesure structurelle** (feature pack, comparaison, candidats de signatures) mais **pas la lecture des noms d'imports ni des chaînes natives** sur ces PE. Les outils `rule.propose_from_candidates`/`rule.test` restent disponibles au catalogue pour un usage ultérieur (non exercés).

## Verdicts

| Élément | Verdict |
|---|---|
| Activation du workbench par défaut | PASS (backend true, worker yara-python 4.5.0, outils listés) |
| Revue humaine des règles dans le cockpit | PASS après F36 (onglet « Détections », tests rejoués) |
| Boucle opérateur rule.* | CÂBLÉE (F37 : 8 outils au catalogue de session réelle) mais NON EXERCÉE de bout en bout (tâche YARA bloquée par dépendances ; 0 candidate en base) |
| Mesure native des imports pour les motifs | FAIL — `references.imports` = POLICY_DENIED sur PE natif, `native.inspect` non exposé/sans runner, Ghidra absent du worker |
| Règle YARA candidate | PARTIAL — compile-only hors workflow, non validée |
| Suricata | NOT_APPLICABLE justifié (aucun réseau/PCAP) |
