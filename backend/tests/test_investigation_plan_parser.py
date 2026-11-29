"""Tolerant ``investigation-plan.v1`` text parser (ADR-0011 D2/D8, lot 04A2).

Bridge never guarantees JSON: these oracles feed realistic, deliberately messy
French and English plan prose (Markdown headings, bold labels, numbered leads,
fenced JSON, partial fields) and require a deterministic, per-field partial
parse.  An unstructured answer is never promoted: it stays advisory and
``to_plan`` refuses to build a canonical version.
"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

import pytest

from cti_app.application.investigation_plan_parser import (
    LEAD_FIELDS,
    PlanTextParseStatus,
    dependency_reference_tokens,
    parse_investigation_plan_text,
)

INVESTIGATION_ID = UUID("00000000-0000-0000-0000-000000000401")

FRENCH_MESSY_PLAN = """[UNTRUSTED ADVISORY]
Voici une proposition de plan d'investigation, à valider par l'analyste.

## Piste 1 — Vérifier la revendication de double chargeur

**Objectif** : Confirmer que le chargeur télécharge un second étage.
**Justification CTI** : L'article affirme une chaîne en deux étapes (S1P2).
**Claims** : S1P2, S1P3
**Preuves de départ** : 6f1f0c0a9b7e4d2c8a5b3e1f0d9c8b7a66554433221100ffeeddccbbaa998877
**Échantillons** : 1111111111111111111111111111111111111111111111111111111111111111
**Outils** : pe.strings, ghidra.decompile
**Préconditions** : échantillon disponible en quarantaine
**Intérêt** : élevé
**Critères de conclusion** : deux gates réseau indépendants prouvés par les octets
**Limites** : pas d'exécution hors profil confiné

## Piste 2 — Cartographier le protocole C2

Objectif: reconstruire les trames échangées
Justification CTI: le protocole C2 n'est pas documenté
Claims: S2P1
Preuves de départ: observation 9d4c2b6a-1111-2222-3333-444455556666
Échantillons: 2222222222222222222222222222222222222222222222222222222222222222
Intérêt: moyen
Critères de conclusion: une trame complète rejouable
Dépend de: Piste 1

### Lead 3 — Test a candidate YARA rule

- Objective: Test the candidate rule against the seed sample
- CTI justification: The article publishes no detection.
- Claim refs: S3P1
- Start evidence refs: observation 7e5d3c2b-1111-2222-3333-444455556666
- Sample refs: 3333333333333333333333333333333333333333333333333333333333333333
- Tools: yara, yara.compile
- Preconditions: rule candidate drafted
- Interest: low
- Conclusion criteria: the rule compiles and matches the seed without goodware hits
- Limits: bounded goodware corpus
- Depends on: Lead 2

### Lead 4 — Questions restantes

Objectif: lister les questions sans réponse.
"""

ENGLISH_FENCED_JSON_PLAN = """
I can propose this plan:

```json
{
  "leads": [
    {
      "lead_id": "L1",
      "title": "Trace the loader gate",
      "objective": "Prove the second-stage download from bytes.",
      "cti_justification": "The article claims a two-stage chain.",
      "claim_refs": ["S1P2"],
      "start_evidence_refs": ["obs-1"],
      "sample_refs": ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
      "tools": ["pe.strings"],
      "preconditions": ["sample quarantined"],
      "interest": "high",
      "conclusion_criteria": "Two independent gates are proven.",
      "limits": "No execution outside the confined profile."
    }
  ]
}
```

Tell me if you want the plan reordered.
"""

UNPARSED_PLAN = """Bonjour,

Je ne peux pas produire un plan structuré pour le moment : la question reste
ambigüe et les éléments fournis ne permettent pas de choisir des vérifications
discriminantes. Merci de préciser l'objectif et les observations de départ.
"""

# Synthetic reproduction of the live Bridge answer that produced 28 "leads":
# narrative sections, numeric collection summaries and prose fragments were all
# mistaken for leads because they were headings or bold lines.  Only the eleven
# actionable leads must survive.
BRIDGE_SECTIONED_PLAN = """[UNTRUSTED ADVISORY]
Voici une lecture de l'enquête puis un plan priorisé.

## Orientation générale de l'investigation

Le dossier mêle des artefacts déjà collectés et des affirmations qui restent à
vérifier. Cette section est purement narrative.

## État réel des preuves disponibles

**67 / 70**

**6 / 8**

**6**

**0**

## Une distinction essentielle entre collecte et preuve

**de corrélation, pas nécessairement des relations causales.**

## Plan d'investigation priorisé

### analyse

### Consolider le socle probatoire et résoudre les MD5

**Objectif :** Établir la liste exacte des artefacts non encore rapprochés.
**Justification CTI :** Le rapprochement conditionne toutes les conclusions.
**Preuves de départ :** observation 9d4c2b6a-1111-2222-3333-444455556666
**Échantillons :** 1111111111111111111111111111111111111111111111111111111111111111
**Outils :** vt_file_report, sha256sum
**Préconditions :** corpus monté en lecture seule
**Intérêt :** critique
**Critères de conclusion :** aucun MD5 orphelin dans le périmètre
**Limites :** corpus synthétique seulement

### Qualifier les six échantillons disponibles

**Objectif :** Qualifier les six échantillons retenus.
**Outils :** pe.strings, yara

### Vérifier indépendamment la chaîne VBA → sysProcUpdate

**Objectif :** Prouver la chaîne par les octets.

### Réévaluer l'attribution Homeland Justice / MuddyWater / MOIS

**Objectif :** Tester les trois hypothèses d'attribution.

### Hypothèses concurrentes

**Hypothèse A :** un acteur unique.
**Hypothèse B :** plusieurs acteurs.

### Niveau de confiance provisoire

La confiance reste faible à ce stade.

### Établir la nature de la compromission de fm.gov.om

**Objectif :** Déterminer si la compromission est réelle.
**Preuves de départ :** observation 7e5d3c2b-1111-2222-3333-444455556666

### Délimiter les variantes et identifier les contaminations du corpus

**Objectif :** Séparer les variantes du corpus.
**Outils :** pe.hash, vt_file_report

### Valider les capacités réelles de sysProcUpdate

**Objectif :** Valider les capacités observables.
**Limites :** aucune exécution hors profil confiné

### Qualifier l'infrastructure et reconstruire sa chronologie

**Objectif :** Reconstruire la chronologie de l'infrastructure.
**Outils :** dns.resolve, whois

### Produire des éléments de détection plus discriminants

**Objectif :** Produire des éléments de détection.
**Critères de conclusion :** une règle discriminante compile

### Vérifier les communications réseau et l'exfiltration présumée

**Objectif :** Vérifier les communications réseau.
**Preuves de départ :** observation 12345678-1111-2222-3333-444455556666

### Rechercher une continuité de campagne en 2026

**Objectif :** Rechercher une continuité de campagne.
**Outils :** vt_file_report

## Informations manquantes et caractère bloquant

**Blocage :** l'accès au corpus complet.

## Ordonnancement réaliste des travaux

Les travaux se chevauchent.

## Critères d'arrêt et de réorientation

Arrêter si aucune preuve nouvelle.

## Contributions CTI réellement nouvelles à rechercher

**Contribution :** un protocole inédit.

## Conclusion analytique provisoire

La conclusion reste provisoire.
"""

EXPECTED_REAL_LEADS = (
    "Consolider le socle probatoire et résoudre les MD5",
    "Qualifier les six échantillons disponibles",
    "Vérifier indépendamment la chaîne VBA → sysProcUpdate",
    "Réévaluer l'attribution Homeland Justice / MuddyWater / MOIS",
    "Établir la nature de la compromission de fm.gov.om",
    "Délimiter les variantes et identifier les contaminations du corpus",
    "Valider les capacités réelles de sysProcUpdate",
    "Qualifier l'infrastructure et reconstruire sa chronologie",
    "Produire des éléments de détection plus discriminants",
    "Vérifier les communications réseau et l'exfiltration présumée",
    "Rechercher une continuité de campagne en 2026",
)

LABELED_FIELDS_PLAN = """
## Lead 1 — Consolider le socle probatoire

| Champ | Valeur |
| --- | --- |
| Objectif | Établir la liste des artefacts non rapprochés |
| Justification CTI | Le rapprochement conditionne les conclusions |
| Claims | S1P2 |
| Preuves de départ | observation 9d4c2b6a-1111-2222-3333-444455556666 |
| Échantillons | 1111111111111111111111111111111111111111111111111111111111111111 |
| Outils | vt_file_report, sha256sum |
| Préconditions | corpus monté en lecture seule |
| Intérêt | critique |
| Critères de conclusion | aucun orphelin dans le périmètre |
| Limites | corpus synthétique seulement |

## Lead 2 — Test the candidate rule

- **Objective:** Test the candidate rule on the seed sample
- **Why:** The bulletin publishes no detection
- **Claim refs:** S2P1
- **Evidence:** observation 7e5d3c2b-1111-2222-3333-444455556666
- **Samples:** 2222222222222222222222222222222222222222222222222222222222222222
- **Tools:** yara
- **Preconditions:** rule candidate drafted
- **Interest:** low
- **Stop criteria:** the rule compiles and matches the seed
- **Limits:** bounded goodware corpus
- **Depends on:** Lead 1
"""

NO_LEAD_PLAN = """## Synthèse

L'état des preuves reste insuffisant et aucune piste n'est proposée.

## Informations manquantes

**67 / 70**

**6 / 8**

**de corrélation, pas nécessairement des relations causales.**

## Plan d'investigation priorisé

### Hypothèses concurrentes

**Hypothèse A :** un acteur unique.

### Niveau de confiance provisoire

La confiance reste faible.
"""


def _fields(lead_status) -> set[str]:
    return set(lead_status.present_fields)


def test_twelve_lead_fields_partial_parse() -> None:
    result = parse_investigation_plan_text(FRENCH_MESSY_PLAN)

    assert result.parse_status is PlanTextParseStatus.PARTIALLY_PARSED
    assert len(result.leads) == 4
    assert result.leads[0].title == "Vérifier la revendication de double chargeur"
    assert result.leads[0].lead_id == "lead-1"
    assert result.leads[0].objective.startswith("Confirmer que le chargeur")
    assert result.leads[0].claim_refs == ("S1P2", "S1P3")
    assert result.leads[0].start_evidence_refs == (
        "6f1f0c0a9b7e4d2c8a5b3e1f0d9c8b7a66554433221100ffeeddccbbaa998877",
    )
    assert result.leads[0].tools == ("pe.strings", "ghidra.decompile")
    assert result.leads[0].preconditions == ("échantillon disponible en quarantaine",)
    assert result.leads[0].interest == "élevé"
    assert result.leads[0].limits == "pas d'exécution hors profil confiné"

    first_status = result.lead_statuses[0]
    assert _fields(first_status) == set(LEAD_FIELDS) - {"depends_on"}
    assert first_status.missing_fields == ()

    second = result.leads[1]
    assert second.lead_id == "lead-2"
    assert second.title == "Cartographier le protocole C2"
    assert second.depends_on == ("lead-1",)
    second_status = result.lead_statuses[1]
    assert set(second_status.missing_fields) == {"tools", "preconditions", "limits"}

    third = result.leads[2]
    assert third.lead_id == "lead-3"
    assert third.title == "Test a candidate YARA rule"
    assert third.depends_on == ("lead-2",)
    assert third.interest == "low"
    assert "tools" in result.lead_statuses[2].present_fields

    fourth = result.leads[3]
    assert fourth.title == "Questions restantes"
    assert set(result.lead_statuses[3].missing_fields) > {"tools", "limits"}

    plan = result.to_plan(investigation_id=INVESTIGATION_ID, version=1)
    assert plan is not None
    assert plan.investigation_id == INVESTIGATION_ID
    assert plan.version == 1
    assert len(plan.leads) == 4
    assert plan.content_sha256 == hashlib.sha256(plan.canonical_bytes).hexdigest()


def test_fenced_json_plan_is_parsed() -> None:
    result = parse_investigation_plan_text(ENGLISH_FENCED_JSON_PLAN)

    assert result.parse_status is PlanTextParseStatus.PARSED
    assert len(result.leads) == 1
    lead = result.leads[0]
    assert lead.lead_id == "L1"
    assert lead.title == "Trace the loader gate"
    assert lead.claim_refs == ("S1P2",)
    assert lead.sample_refs == ("a" * 64,)
    assert result.lead_statuses[0].missing_fields == ()


def test_unparsed_plan_stays_advice() -> None:
    for text in (UNPARSED_PLAN, "", "[UNTRUSTED ADVISORY]\n\n"):
        result = parse_investigation_plan_text(text)
        assert result.parse_status is PlanTextParseStatus.UNPARSED
        assert result.leads == ()
        assert result.to_plan(investigation_id=INVESTIGATION_ID, version=1) is None


def test_partial_lead_gets_a_deterministic_title_fallback() -> None:
    text = """## Lead A — Vérifier le hash

Objectif: recalculer le SHA-256
Limites: lecture seule
"""
    first = parse_investigation_plan_text(text)
    second = parse_investigation_plan_text(text)
    assert first.parse_status is PlanTextParseStatus.PARTIALLY_PARSED
    assert first.leads[0].title == "Vérifier le hash"
    assert first.leads == second.leads
    assert first.lead_statuses == second.lead_statuses


def test_identifiers_are_not_corrupted_by_markdown_cleanup() -> None:
    text = """## Lead 1 — Inspecter le chargeur

Objectif: analyser cache_loader_payload
Outils: vt_file_report, file_read, **yara_compile**
Préconditions: **sample_quarantined**
"""
    result = parse_investigation_plan_text(text)

    lead = result.leads[0]
    assert lead.objective == "analyser cache_loader_payload"
    assert lead.tools == ("vt_file_report", "file_read", "yara_compile")
    assert lead.preconditions == ("sample_quarantined",)


def test_bridge_sections_keep_only_real_leads() -> None:
    result = parse_investigation_plan_text(BRIDGE_SECTIONED_PLAN)

    assert result.parse_status is PlanTextParseStatus.PARTIALLY_PARSED
    assert tuple(lead.title for lead in result.leads) == EXPECTED_REAL_LEADS
    # Narrative headings, numeric summaries and sentence fragments are not leads.
    rejected = {
        "Orientation générale de l'investigation",
        "État réel des preuves disponibles",
        "67 / 70",
        "6 / 8",
        "6",
        "0",
        "Une distinction essentielle entre collecte et preuve",
        "de corrélation, pas nécessairement des relations causales.",
        "Plan d'investigation priorisé",
        "analyse",
        "Hypothèses concurrentes",
        "Niveau de confiance provisoire",
        "Informations manquantes et caractère bloquant",
        "Ordonnancement réaliste des travaux",
        "Critères d'arrêt et de réorientation",
        "Contributions CTI réellement nouvelles à rechercher",
        "Conclusion analytique provisoire",
    }
    assert rejected.isdisjoint({lead.title for lead in result.leads})

    first = result.leads[0]
    assert first.objective.startswith("Établir la liste exacte")
    assert first.start_evidence_refs == ("9d4c2b6a-1111-2222-3333-444455556666",)
    assert first.tools == ("vt_file_report", "sha256sum")

    plan = result.to_plan(investigation_id=INVESTIGATION_ID, version=7)
    assert plan is not None
    assert len(plan.leads) == len(EXPECTED_REAL_LEADS)


def test_fields_are_extracted_from_bold_bullets_and_tables() -> None:
    result = parse_investigation_plan_text(LABELED_FIELDS_PLAN)

    assert result.parse_status is PlanTextParseStatus.PARSED
    assert len(result.leads) == 2

    first, second = result.leads
    assert first.lead_id == "lead-1"
    assert first.title == "Consolider le socle probatoire"
    assert first.objective == "Établir la liste des artefacts non rapprochés"
    assert first.cti_justification == "Le rapprochement conditionne les conclusions"
    assert first.claim_refs == ("S1P2",)
    assert first.start_evidence_refs == ("9d4c2b6a-1111-2222-3333-444455556666",)
    assert first.sample_refs == ("1" * 64,)
    assert first.tools == ("vt_file_report", "sha256sum")
    assert first.preconditions == ("corpus monté en lecture seule",)
    assert first.interest == "critique"
    assert first.conclusion_criteria == "aucun orphelin dans le périmètre"
    assert first.limits == "corpus synthétique seulement"

    assert second.lead_id == "lead-2"
    assert second.title == "Test the candidate rule"
    assert second.objective == "Test the candidate rule on the seed sample"
    assert second.cti_justification == "The bulletin publishes no detection"
    assert second.claim_refs == ("S2P1",)
    assert second.start_evidence_refs == ("7e5d3c2b-1111-2222-3333-444455556666",)
    assert second.sample_refs == ("2" * 64,)
    assert second.tools == ("yara",)
    assert second.preconditions == ("rule candidate drafted",)
    assert second.interest == "low"
    assert second.conclusion_criteria == "the rule compiles and matches the seed"
    assert second.limits == "bounded goodware corpus"
    assert second.depends_on == ("lead-1",)
    assert all(not status.missing_fields for status in result.lead_statuses)


def test_narrative_answer_without_lead_stays_advice() -> None:
    result = parse_investigation_plan_text(NO_LEAD_PLAN)

    assert result.parse_status is PlanTextParseStatus.UNPARSED
    assert result.leads == ()
    assert result.to_plan(investigation_id=INVESTIGATION_ID, version=1) is None


# Exact ``depends_on`` values of the live Bridge answer that was refused with
# HTTP 422 "plan_dependency_unresolved" although all nine leads are valid.
LIVE_PROSE_DEPENDENCIES_PLAN = json.dumps(
    {
        "leads": [
            {
                "lead_id": "lead-1",
                "title": "Statuer sur la priorité des travaux",
                "depends_on": [
                    "Aucune. Piste prioritaire. Le plan précédent n'étant pas "
                    "reproduit dans le dossier transmis",
                    "l'organisation des tâches est reconstruite à partir des éléments disponibles.",
                ],
            },
            {
                "lead_id": "lead-2",
                "title": "Tracer les artefacts déjà collectés",
                "depends_on": [
                    "Piste 1 pour la traçabilité",
                    "les analyses locales peuvent néanmoins commencer en parallèle.",
                ],
            },
            {
                "lead_id": "lead-3",
                "title": "Corréler les variantes du corpus",
                "depends_on": ["Pistes 1 et 2."],
            },
            {
                "lead_id": "lead-4",
                "title": "Cartographier l'infrastructure observée",
                "depends_on": ["lead-2"],
            },
            {
                "lead_id": "lead-5",
                "title": "Qualifier les échantillons disponibles",
                "depends_on": ["Pistes 2 et 4."],
            },
            {
                "lead_id": "lead-6",
                "title": "Établir la chronologie de la compromission",
                "depends_on": ["Pistes 1 et 2."],
            },
            {
                "lead_id": "lead-7",
                "title": "Vérifier l'exfiltration présumée",
                "depends_on": ["Pistes 2", "lead-4", "5 et 6."],
            },
            {
                "lead_id": "lead-8",
                "title": "Rechercher une continuité de campagne",
                "depends_on": ["Pistes 2", "3 et 7."],
            },
            {
                "lead_id": "lead-9",
                "title": "Analyser le PCAP disponible",
                "depends_on": [
                    "Piste 6 et disponibilité effective d'un PCAP existant. "
                    "Cette piste ne doit pas bloquer les investigations "
                    "statiques ni le développement des règles YARA.",
                ],
            },
        ]
    }
)

EXPECTED_LIVE_DEPENDENCIES = {
    "lead-1": (),
    "lead-2": ("lead-1",),
    "lead-3": ("lead-1", "lead-2"),
    "lead-4": ("lead-2",),
    "lead-5": ("lead-2", "lead-4"),
    "lead-6": ("lead-1", "lead-2"),
    "lead-7": ("lead-2", "lead-4", "lead-5", "lead-6"),
    "lead-8": ("lead-2", "lead-3", "lead-7"),
    "lead-9": ("lead-6",),
}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Piste 1", ("lead-1",)),
        ("Pistes 1 et 2", ("lead-1", "lead-2")),
        ("Pistes 2, 3 et 7", ("lead-2", "lead-3", "lead-7")),
        ("lead-2", ("lead-2",)),
        ("Lead 3", ("lead-3",)),
        ("piste n°4", ("lead-4",)),
        ("Track/Lead 5", ("lead-5",)),
        ("Aucune. Piste prioritaire.", ()),
        ("None of the other leads", ()),
        ("sans dépendance", ()),
        ("disponibilité effective d'un PCAP existant", ()),
        ("Piste 6 et disponibilité effective d'un PCAP existant.", ("lead-6",)),
        ("lead-0123456789abcdef01234567", ()),
    ],
)
def test_dependency_reference_tokens_extract_french_and_english_lead_refs(
    raw: str, expected: tuple[str, ...]
) -> None:
    assert dependency_reference_tokens(raw) == expected


def test_live_prose_dependencies_resolve_to_the_real_lead_graph() -> None:
    result = parse_investigation_plan_text(LIVE_PROSE_DEPENDENCIES_PLAN)

    assert result.parse_status is PlanTextParseStatus.PARTIALLY_PARSED
    by_lead_id = {lead.lead_id: lead for lead in result.leads}
    assert tuple(by_lead_id) == tuple(f"lead-{number}" for number in range(1, 10))
    assert {lead_id: lead.depends_on for lead_id, lead in by_lead_id.items()} == (
        EXPECTED_LIVE_DEPENDENCIES
    )

    # A prose dependency that names no lead is not a dependency, but it is not
    # lost silently either: it becomes a readable precondition.
    assert by_lead_id["lead-1"].preconditions == (
        "Dépendance non résolue : l'organisation des tâches est reconstruite à "
        "partir des éléments disponibles.",
    )
    assert by_lead_id["lead-2"].preconditions == (
        "Dépendance non résolue : pour la traçabilité",
        "Dépendance non résolue : les analyses locales peuvent néanmoins commencer en parallèle.",
    )
    assert by_lead_id["lead-9"].preconditions == (
        "Dépendance non résolue : disponibilité effective d'un PCAP existant. "
        "Cette piste ne doit pas bloquer les investigations statiques ni le "
        "développement des règles YARA.",
    )

    plan = result.to_plan(investigation_id=INVESTIGATION_ID, version=1)
    assert plan is not None
    assert len(plan.leads) == 9


def test_dependency_by_title_still_resolves() -> None:
    text = """## Piste 1 — Cartographier le protocole C2

Objectif: reconstruire les trames

## Piste 2 — Vérifier l'exfiltration

Dépend de: Cartographier le protocole C2
"""
    result = parse_investigation_plan_text(text)

    assert result.leads[1].depends_on == ("lead-1",)
    assert result.leads[1].preconditions == ()


def test_comma_split_dependency_list_is_reconstituted() -> None:
    text = (
        "## Piste 1 — Consolider le socle probatoire\n\n"
        "Objectif: établir la liste des artefacts\n\n"
        "## Piste 2 — Corréler les variantes du corpus\n\n"
        "Objectif: rapprocher les variantes\n\n"
        "## Piste 3 — Vérifier l'exfiltration présumée\n\n"
        "Dépend de: Pistes 1, 2 et la disponibilité d'un PCAP existant.\n"
    )
    result = parse_investigation_plan_text(text)

    assert result.leads[2].depends_on == ("lead-1", "lead-2")
    assert result.leads[2].preconditions == (
        "Dépendance non résolue : la disponibilité d'un PCAP existant.",
    )


def test_existing_task_key_dependency_is_kept_for_the_materialiser() -> None:
    task_key = "lead-0123456789abcdef01234567"
    text = f"## Piste 1 — Consolider le socle probatoire\n\nDépend de: {task_key}\n"
    result = parse_investigation_plan_text(text)

    assert result.leads[0].depends_on == (task_key,)
    assert result.leads[0].preconditions == ()


def test_prose_only_dependency_never_fails_the_plan() -> None:
    text = (
        "## Piste 1 — Vérifier le chargeur\n\n"
        "Dépend de: Analyse conditionnée à la disponibilité effective "
        "d'un PCAP existant.\n"
    )
    result = parse_investigation_plan_text(text)

    assert result.parse_status is PlanTextParseStatus.PARTIALLY_PARSED
    assert result.leads[0].depends_on == ()
    assert result.leads[0].preconditions == (
        "Dépendance non résolue : Analyse conditionnée à la disponibilité "
        "effective d'un PCAP existant.",
    )
    assert result.to_plan(investigation_id=INVESTIGATION_ID, version=1) is not None
