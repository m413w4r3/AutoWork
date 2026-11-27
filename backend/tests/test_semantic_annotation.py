from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from cti_app.application.semantic_annotation import (
    EnglishTermDetector,
    SemanticAnnotator,
    semantic_entities_from_extraction,
)
from cti_app.domain.production import ProductionEvidenceBasis
from cti_app.domain.semantic_annotation import (
    SEMANTIC_ANNOTATION_SCHEMA_VERSION,
    SEMANTIC_ROLE_TYPST_FUNCTION_V1,
    SemanticRole,
    TextStyleOverrideV1,
    semantic_text_from_json,
    semantic_text_to_json,
    term_occurrence_spans,
)


def test_typed_entities_win_over_english_terms_and_preserve_every_character() -> None:
    text = (
        "APT Étoile, a campaign report names Cobalt Strike and Cobalt Strike; "
        "lateral movement followed. A loader is mentioned, but downloaders are not."
    )
    entities = (
        (SemanticRole.ACTOR, "APT Étoile"),
        (SemanticRole.TOOL, "Cobalt Strike"),
        (SemanticRole.TECHNICAL, "lateral movement"),
        (SemanticRole.ACTOR, "Étoile"),
    )
    annotated = SemanticAnnotator(
        EnglishTermDetector(("cobalt strike", "lateral movement", "loader"))
    ).annotate_paragraph(anchor="lead:0001", text=text, entities=entities)

    assert "".join(span.text for span in annotated.spans) == text
    actor_spans = [span.text for span in annotated.spans if span.role is SemanticRole.ACTOR]
    assert actor_spans == ["APT Étoile"]
    assert sum(span.role is SemanticRole.TOOL for span in annotated.spans) == 2
    assert any(
        span.text == "lateral movement" and span.role is SemanticRole.TECHNICAL
        for span in annotated.spans
    )
    assert any(
        span.text == "loader" and span.role is SemanticRole.ENGLISH_TERM for span in annotated.spans
    )
    assert not any(
        "downloaders" in span.text for span in annotated.spans if span.role is not SemanticRole.TEXT
    )
    assert any(
        span.text.startswith(",") and span.role is SemanticRole.TEXT for span in annotated.spans
    )


def test_accents_repeated_terms_and_inline_proof_have_stable_priority() -> None:
    text = "APT Étoile and apt étoile [S7]."
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="section:0:paragraph:0001",
        text=text,
        entities=((SemanticRole.ACTOR, "APT Étoile"), (SemanticRole.TOOL, "[S7]")),
    )

    assert "".join(span.text for span in annotated.spans) == text
    assert [span.text for span in annotated.spans if span.role is SemanticRole.ACTOR] == [
        "APT Étoile",
        "apt étoile",
    ]
    assert [span.role for span in annotated.spans if span.text == "[S7]"] == [SemanticRole.SOURCE]
    assert annotated.spans[-1].text == "."
    assert annotated.spans[-1].role is SemanticRole.TEXT


def test_typed_extraction_entities_are_used_without_model_proposals() -> None:
    extraction = SimpleNamespace(
        sources=(
            SimpleNamespace(
                facts=(
                    SimpleNamespace(
                        category="actors",
                        value="APT Étoile",
                        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                    ),
                ),
                indicators=(),
            ),
        )
    )
    entities = semantic_entities_from_extraction(extraction)  # type: ignore[arg-type]
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="lead:0001",
        text="The operator APT Étoile was observed.",
        entities=entities,
    )

    assert any(
        span.text == "APT Étoile" and span.role is SemanticRole.ACTOR for span in annotated.spans
    )


def test_source_verified_ports_and_parameters_get_monospace_literal_roles() -> None:
    extraction = SimpleNamespace(
        sources=(
            SimpleNamespace(
                facts=(
                    SimpleNamespace(
                        category="other_technical",
                        value="TCP port 443 and retry_count=4",
                        evidence_basis=ProductionEvidenceBasis.SOURCE_VERIFIED,
                    ),
                ),
                indicators=(),
            ),
        )
    )
    entities = semantic_entities_from_extraction(extraction)  # type: ignore[arg-type]
    text = "TCP port 443 and retry_count=4 were documented."
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="lead:0001", text=text, entities=entities
    )

    assert "".join(span.text for span in annotated.spans) == text
    assert any(
        span.text == "443" and span.role is SemanticRole.TECHNICAL_LITERAL
        for span in annotated.spans
    )
    assert any(
        span.text == "retry_count=4" and span.role is SemanticRole.TECHNICAL_LITERAL
        for span in annotated.spans
    )


def test_attached_angle_placeholders_remain_in_full_technical_literal_spans() -> None:
    text = (
        r"NetSync_<username> C:\Users\<user>\AppData "
        r"/home/<user>/.config %USERPROFILE%\<name>.dll"
    )
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="lead:0001", text=text, entities=()
    )

    assert annotated.text == text
    assert "".join(span.text for span in annotated.spans) == text
    literals = [
        span.text for span in annotated.spans if span.role is SemanticRole.TECHNICAL_LITERAL
    ]
    assert literals == [
        "NetSync_<username>",
        r"C:\Users\<user>\AppData",
        r"/home/<user>/.config",
        r"%USERPROFILE%\<name>.dll",
    ]


def test_standalone_placeholders_and_wildcard_domains_are_technical_literals() -> None:
    text = "Commande <deno_path> vers *.cloudfront.net et fichier *.exe."
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="lead:0001", text=text, entities=()
    )

    literals = [
        span.text for span in annotated.spans if span.role is SemanticRole.TECHNICAL_LITERAL
    ]
    assert "<deno_path>" in literals
    assert "*.cloudfront.net" in literals
    assert "*.exe" in literals


def test_model_segment_resolves_every_exact_occurrence_with_punctuation_local() -> None:
    from cti_app.domain.semantic_annotation import SemanticAnnotationProposalV1

    text = "Cobalt Strike, then Cobalt Strike."
    proposal = SemanticAnnotationProposalV1(
        paragraph_anchor="lead:0001",
        role=SemanticRole.TOOL,
        text="Cobalt Strike",
    )
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="lead:0001",
        text=text,
        entities=(),
        proposals=(proposal,),
    )

    assert "".join(span.text for span in annotated.spans) == text
    assert [span.text for span in annotated.spans if span.role is SemanticRole.TOOL] == [
        "Cobalt Strike",
        "Cobalt Strike",
    ]
    assert annotated.spans[1].text.endswith(", then ")


def test_command_path_ioc_protocol_literal_and_technical_roles_are_distinct() -> None:
    text = "curl /tmp/payload 203.0.113.8 User-Agent C2 profile"
    entities = (
        (SemanticRole.COMMAND, "curl"),
        (SemanticRole.PATH, "/tmp/payload"),
        (SemanticRole.IOC, "203.0.113.8"),
        (SemanticRole.PROTOCOL_FIELD, "User-Agent"),
        (SemanticRole.TECHNICAL, "C2 profile"),
    )
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="lead:0001", text=text, entities=entities
    )

    assert "".join(span.text for span in annotated.spans) == text
    for literal, role in (
        ("curl", SemanticRole.COMMAND),
        ("/tmp/payload", SemanticRole.PATH),
        ("203.0.113.8", SemanticRole.IOC),
        ("User-Agent", SemanticRole.PROTOCOL_FIELD),
        ("C2 profile", SemanticRole.TECHNICAL),
    ):
        assert any(span.text == literal and span.role is role for span in annotated.spans)


def test_semantic_style_roles_resolve_overlaps_by_specificity() -> None:
    text = "Cobalt Strike, APT Étoile, lateral movement, port 443."
    annotated = SemanticAnnotator(
        EnglishTermDetector(("Cobalt Strike", "APT Étoile", "lateral movement", "443"))
    ).annotate_paragraph(
        anchor="lead:0001",
        text=text,
        entities=(
            (SemanticRole.TOOL, "Cobalt Strike"),
            (SemanticRole.PROPER_NAME, "APT Étoile"),
            (SemanticRole.TECHNICAL, "lateral movement"),
        ),
    )

    assert "".join(span.text for span in annotated.spans) == text
    assert [
        (span.text, span.role) for span in annotated.spans if span.role is not SemanticRole.TEXT
    ] == [
        ("Cobalt Strike", SemanticRole.TOOL),
        ("APT Étoile", SemanticRole.PROPER_NAME),
        ("lateral movement", SemanticRole.TECHNICAL),
        ("443", SemanticRole.TECHNICAL_LITERAL),
    ]
    assert {
        role: SEMANTIC_ROLE_TYPST_FUNCTION_V1[role]
        for role in (
            SemanticRole.ACTOR,
            SemanticRole.CAMPAIGN,
            SemanticRole.MALWARE,
            SemanticRole.TOOL,
            SemanticRole.PRODUCT,
            SemanticRole.PROPER_NAME,
            SemanticRole.ENGLISH_TERM,
            SemanticRole.TECHNICAL,
            SemanticRole.TECHNICAL_LITERAL,
            SemanticRole.IOC,
            SemanticRole.PATH,
            SemanticRole.COMMAND,
            SemanticRole.PROTOCOL_FIELD,
        )
    } == {
        SemanticRole.ACTOR: "semantic-actor",
        SemanticRole.CAMPAIGN: "semantic-campaign",
        SemanticRole.MALWARE: "semantic-malware",
        SemanticRole.TOOL: "semantic-tool",
        SemanticRole.PRODUCT: "semantic-product",
        SemanticRole.PROPER_NAME: "semantic-proper-name",
        SemanticRole.ENGLISH_TERM: "semantic-english-term",
        SemanticRole.TECHNICAL: "semantic-technical",
        SemanticRole.TECHNICAL_LITERAL: "semantic-technical-literal",
        SemanticRole.IOC: "semantic-ioc",
        SemanticRole.PATH: "semantic-path",
        SemanticRole.COMMAND: "semantic-command",
        SemanticRole.PROTOCOL_FIELD: "semantic-protocol-field",
    }


def test_schema_v1_semantic_annotation_round_trips_without_changing_its_hash() -> None:
    legacy_payload = {
        "schema_version": "1",
        "policy_version": (
            "semantic-annotation-policy-v5-technical-literal-globs-exact-occurrence-coverage"
        ),
        "paragraphs": [
            {
                "anchor": "lead:0001",
                "spans": [
                    {"role": "actor", "text": "APT Étoile"},
                    {"role": "text", "text": " was observed."},
                ],
            }
        ],
    }

    def canonical(value: object) -> bytes:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    original_bytes = canonical(legacy_payload)
    original_hash = hashlib.sha256(original_bytes).hexdigest()

    reloaded = semantic_text_from_json(json.loads(original_bytes))
    reserialized = canonical(semantic_text_to_json(reloaded))

    assert SEMANTIC_ANNOTATION_SCHEMA_VERSION == "2"
    assert reloaded.schema_version == "1"
    assert reserialized == original_bytes
    assert hashlib.sha256(reserialized).hexdigest() == original_hash


def test_extended_english_lexicon_contains_conservative_cti_phrases() -> None:
    spans = EnglishTermDetector().spans("Le lateral movement suit initial access.")
    assert len(spans) == 2


def test_term_occurrence_spans_count_overlaps_case_sensitively_from_left_to_right() -> None:
    assert term_occurrence_spans("aaaa Aaaa", "aa") == [
        (0, 2),
        (1, 3),
        (2, 4),
        (6, 8),
        (7, 9),
    ]
    assert term_occurrence_spans("ExampleRAT and ExampleRAT", "ExampleRAT") == [
        (0, 10),
        (15, 25),
    ]
    assert term_occurrence_spans("ExampleRAT", "examplerat") == []


def test_style_override_forces_only_the_selected_repeated_occurrence() -> None:
    text = "Cobalt Strike and Cobalt Strike."
    override = TextStyleOverrideV1("lead:0001", "Cobalt Strike", 1, SemanticRole.MALWARE)
    annotator = SemanticAnnotator(EnglishTermDetector(()))

    annotated = annotator.annotate_paragraphs(
        (("lead:0001", text),),
        entities=((SemanticRole.TOOL, "Cobalt Strike"),),
        text_style_overrides=(override,),
    )[0]

    styled = [span for span in annotated.spans if span.role is not SemanticRole.TEXT]
    assert [(span.text, span.role, span.forced) for span in styled] == [
        ("Cobalt Strike", SemanticRole.TOOL, False),
        ("Cobalt Strike", SemanticRole.MALWARE, True),
    ]
    assert "".join(span.text for span in annotated.spans) == text


def test_plain_override_beats_english_detection_and_is_deterministic() -> None:
    text = "payload and payload."
    override = TextStyleOverrideV1("lead:0001", "payload", 0, None)
    annotator = SemanticAnnotator(EnglishTermDetector(("payload",)))
    paragraphs = (("lead:0001", text),)

    first = annotator.annotate_paragraphs(
        paragraphs, entities=(), text_style_overrides=(override,)
    )[0]
    second = annotator.annotate_paragraphs(
        paragraphs, entities=(), text_style_overrides=(override,)
    )[0]

    assert first.spans == second.spans
    assert [
        (span.text, span.role, span.forced) for span in first.spans if span.text == "payload"
    ] == [
        ("payload", SemanticRole.TEXT, True),
        ("payload", SemanticRole.ENGLISH_TERM, False),
    ]
    assert "".join(span.text for span in first.spans) == text


def test_style_override_clips_only_the_overlap_with_a_longer_automatic_span() -> None:
    text = "Cobalt Strike remains documented."
    override = TextStyleOverrideV1("lead:0001", "Strike", 0, SemanticRole.PRODUCT)
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraph(
        anchor="lead:0001",
        text=text,
        entities=((SemanticRole.TOOL, "Cobalt Strike"),),
        text_style_overrides=(override,),
    )

    assert [(span.text, span.role, span.forced) for span in annotated.spans[:2]] == [
        ("Cobalt ", SemanticRole.TOOL, False),
        ("Strike", SemanticRole.PRODUCT, True),
    ]
    assert "".join(span.text for span in annotated.spans) == text


def test_overrides_do_not_add_terms_to_the_propagated_document_lexicon() -> None:
    text = "ExampleRAT"
    annotated = SemanticAnnotator(EnglishTermDetector(())).annotate_paragraphs(
        (("lead:0001", text), ("lead:0002", text)),
        entities=(),
        text_style_overrides=(TextStyleOverrideV1("lead:0001", text, 0, SemanticRole.MALWARE),),
    )

    assert [(span.role, span.forced) for span in annotated[0].spans] == [
        (SemanticRole.MALWARE, True)
    ]
    assert [(span.role, span.forced) for span in annotated[1].spans] == [(SemanticRole.TEXT, False)]
    assert all(paragraph.text == text for paragraph in annotated)


def test_missing_override_occurrence_or_anchor_is_ignored() -> None:
    text = "ExampleRAT is present."
    overrides = (
        TextStyleOverrideV1("lead:0001", "absent", 0, SemanticRole.TOOL),
        TextStyleOverrideV1("lead:0002", "ExampleRAT", 0, SemanticRole.TOOL),
        TextStyleOverrideV1("lead:0001", "ExampleRAT", 1, SemanticRole.TOOL),
    )
    annotator = SemanticAnnotator(EnglishTermDetector(()))

    with_overrides = annotator.annotate_paragraphs(
        (("lead:0001", text),), entities=(), text_style_overrides=overrides
    )
    without_overrides = annotator.annotate_paragraphs((("lead:0001", text),), entities=())

    assert with_overrides == without_overrides
