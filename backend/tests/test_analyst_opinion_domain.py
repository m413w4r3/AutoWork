from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from cti_app.domain.analyst_opinion import (
    AnalystObservationRelation,
    AnalystObservationState,
    AnalystObservationV1,
    AnalystOpinionStatus,
    AnalystOpinionV1,
    BridgeDraftReferenceV1,
    BridgeReviewReferenceV1,
    CitationViolationCode,
    OpinionBlock,
    OpinionBlockType,
    OpinionClaimQualification,
    OpinionOperatorFigureV1,
    missing_opinion_annex_references,
    normalize_opinion_text,
    opinion_blocks_with_observations,
    opinion_internal_text_markers,
    verify_opinion_citations,
)
from cti_app.domain.investigation import (
    EvidenceKind,
    EvidenceObservation,
    FindingAssessment,
    FindingKind,
    InvestigationFinding,
)


def _observation(investigation_id) -> EvidenceObservation:
    return EvidenceObservation(
        investigation_id=investigation_id,
        kind=EvidenceKind.BINARY_ANALYSIS,
        blob_id=uuid4(),
        sha256=hashlib.sha256(b"captured report").hexdigest(),
        source="static-analysis",
        source_version="1.2",
        observed_at=datetime.now(UTC),
        object_type="sha256",
        object_id="a" * 64,
        limitations=("static result",),
    )


def _opinion(
    blocks,
    *,
    status=AnalystOpinionStatus.DRAFT,
    reviewer_id=None,
    investigation_id=None,
):
    return AnalystOpinionV1(
        investigation_id=investigation_id or uuid4(),
        synthesis_artifact_id=uuid4(),
        synthesis_sha256="1" * 64,
        base_publication_artifact_id=uuid4(),
        base_publication_sha256="2" * 64,
        blocks=tuple(blocks),
        unresolved_points=(),
        author_id="analyst:author",
        reviewer_id=reviewer_id,
        status=status,
    )


def test_single_block_opinion_hash_is_canonical_and_reproducible() -> None:
    investigation_id = uuid4()
    observation = _observation(investigation_id)
    finding = InvestigationFinding(
        investigation_id=investigation_id,
        kind=FindingKind.CAPABILITY,
        assessment=FindingAssessment.SUPPORTED,
        statement="The sample contains a second-stage loader.",
        observation_refs=(observation.id,),
    )
    block = OpinionBlock(
        block_type=OpinionBlockType.KEY_FINDINGS,
        text="The analyzed sample contains a second-stage loader.",
        finding_refs=(finding.id,),
        evidence_refs=(observation.id,),
        qualification=OpinionClaimQualification.FACT,
        certainty=0.91,
    )
    opinion = _opinion((block,))
    repeated = AnalystOpinionV1(
        id=opinion.id,
        version=opinion.version,
        investigation_id=opinion.investigation_id,
        synthesis_artifact_id=opinion.synthesis_artifact_id,
        synthesis_sha256=opinion.synthesis_sha256,
        base_publication_artifact_id=opinion.base_publication_artifact_id,
        base_publication_sha256=opinion.base_publication_sha256,
        blocks=opinion.blocks,
        unresolved_points=opinion.unresolved_points,
        author_id=opinion.author_id,
        reviewer_id=opinion.reviewer_id,
        status=opinion.status,
        created_at=opinion.created_at,
    )
    assert opinion.content_sha256 == hashlib.sha256(opinion.canonical_bytes()).hexdigest()
    assert opinion.content_sha256 == repeated.content_sha256
    assert len(opinion.renderable_blocks) == 1
    assert verify_opinion_citations(opinion, (finding,), (observation,)) == ()


def test_legacy_opinion_hash_omits_empty_protocol_figures() -> None:
    opinion = AnalystOpinionV1(
        id=UUID(int=1),
        version=1,
        investigation_id=UUID(int=2),
        synthesis_artifact_id=UUID(int=3),
        synthesis_sha256="1" * 64,
        base_publication_artifact_id=UUID(int=4),
        base_publication_sha256="2" * 64,
        blocks=(
            OpinionBlock(
                block_type=OpinionBlockType.KEY_FINDINGS,
                text="The analyzed sample contains a second-stage loader.",
                finding_refs=(UUID(int=5),),
                evidence_refs=(UUID(int=6),),
                qualification=OpinionClaimQualification.FACT,
                certainty=0.91,
            ),
        ),
        unresolved_points=(),
        author_id="analyst:author",
        created_at=datetime(2026, 10, 19, tzinfo=UTC),
    )

    assert "protocol_figures" not in opinion.content_payload()
    assert opinion.content_sha256 == (
        "2a0b3840fec56e859518abb1b2639f11454dc8d285fc0f288d635d24b62fd6f1"
    )


def test_operator_figure_is_hashed_with_non_probative_provenance() -> None:
    sha256 = "a" * 64
    figure = OpinionOperatorFigureV1(
        screenshot_id=UUID(int=10),
        asset_id=UUID(int=11),
        path=f"images/{sha256}.webp",
        sha256=sha256,
        mime_type="image/webp",
        byte_size=100,
        caption="Capture jointe par l’opérateur.",
        author_id="operator:human",
        uploaded_at=datetime(2026, 12, 2, tzinfo=UTC),
    )
    opinion = AnalystOpinionV1(
        investigation_id=UUID(int=12),
        synthesis_artifact_id=UUID(int=13),
        synthesis_sha256="1" * 64,
        base_publication_artifact_id=UUID(int=14),
        base_publication_sha256="2" * 64,
        blocks=(),
        author_id="analyst:human",
        operator_figures=(figure,),
    )

    payload = opinion.content_payload()["operator_figures"][0]
    assert payload["provenance"] == "screenshot fourni par l’opérateur"
    assert payload["probative"] is False
    assert opinion.content_sha256 == hashlib.sha256(opinion.canonical_bytes()).hexdigest()
    with pytest.raises(ValueError, match="non-probative"):
        OpinionOperatorFigureV1(
            screenshot_id=UUID(int=10),
            asset_id=UUID(int=11),
            path=f"images/{sha256}.webp",
            sha256=sha256,
            mime_type="image/webp",
            byte_size=100,
            caption="Capture jointe par l’opérateur.",
            author_id="operator:human",
            uploaded_at=datetime(2026, 12, 2, tzinfo=UTC),
            probative=True,
        )


def test_nonexistent_citations_are_reported_for_factual_blocks() -> None:
    opinion = _opinion(
        (
            OpinionBlock(
                block_type=OpinionBlockType.CLAIM_VERIFICATION,
                text="The article's C1 is confirmed.",
                finding_refs=(uuid4(),),
                evidence_refs=(uuid4(),),
                qualification=OpinionClaimQualification.FACT,
            ),
        )
    )
    violations = verify_opinion_citations(opinion, (), ())
    codes = {violation.code for violation in violations}
    assert CitationViolationCode.FINDING_NOT_FOUND in codes
    assert CitationViolationCode.OBSERVATION_NOT_FOUND in codes
    assert CitationViolationCode.FACT_WITHOUT_SUPPORTED_FINDING in codes


def test_factual_block_requires_supported_finding_with_existing_observation() -> None:
    investigation_id = uuid4()
    observation = _observation(investigation_id)
    refuted = InvestigationFinding(
        investigation_id=investigation_id,
        kind=FindingKind.CLAIM_VERIFICATION,
        assessment=FindingAssessment.REFUTED,
        statement="The article's claimed domain does not appear in the reports.",
        observation_refs=(observation.id,),
    )
    opinion = _opinion(
        (
            OpinionBlock(
                block_type=OpinionBlockType.CLAIM_VERIFICATION,
                text="The attribution is contradicted.",
                finding_refs=(refuted.id,),
                evidence_refs=(observation.id,),
            ),
        )
    )
    assert any(
        issue.code is CitationViolationCode.FACT_WITHOUT_SUPPORTED_FINDING
        for issue in verify_opinion_citations(opinion, (refuted,), (observation,))
    )


def test_empty_blocks_are_not_rendered_and_only_one_populated_block_is_valid() -> None:
    opinion = _opinion(
        (
            OpinionBlock(block_type=OpinionBlockType.ADDITIONAL_SAMPLES, text="  "),
            OpinionBlock(
                block_type=OpinionBlockType.UNCERTAINTIES_AND_NEXT_LEADS,
                text="The sample set is small.",
                qualification=OpinionClaimQualification.HYPOTHESIS,
                certainty=0.3,
            ),
        )
    )
    assert len(opinion.blocks) == 2
    assert len(opinion.renderable_blocks) == 1


def test_opinion_display_normalization_never_changes_the_persisted_hashed_text() -> None:
    raw_claim = (
        "Le chargement du projet pouvait amorcer l'exécution.: l'affirmation doit être nuancée."
    )
    raw_reserves = (
        "• Observation mesurée.\n"
        "  Réserves : donnée datée.; aucun lien établi.; mesure non qualifiée.."
    )
    claim = OpinionBlock(block_type=OpinionBlockType.CLAIM_VERIFICATION, text=raw_claim)
    reserves = OpinionBlock(block_type=OpinionBlockType.KEY_FINDINGS, text=raw_reserves)

    # The domain object keeps the exact text that content_sha256 covers.
    assert claim.text == raw_claim
    assert reserves.text == raw_reserves

    shown_claim = normalize_opinion_text(claim.block_type, claim.text)
    shown_reserves = normalize_opinion_text(reserves.block_type, reserves.text)
    assert shown_claim == (
        "Le chargement du projet pouvait amorcer l'exécution. L'affirmation doit être nuancée."
    )
    assert ".." not in shown_reserves
    assert ";." not in shown_reserves
    assert "donnée datée; aucun lien établi; mesure non qualifiée." in shown_reserves


def test_reviewed_opinion_requires_reviewer_identity_and_valid_hash() -> None:
    with pytest.raises(ValueError, match="reviewer identity"):
        _opinion((), status=AnalystOpinionStatus.APPROVED)

    draft = _opinion(())
    with pytest.raises(ValueError, match="content_sha256"):
        AnalystOpinionV1(
            investigation_id=draft.investigation_id,
            synthesis_artifact_id=draft.synthesis_artifact_id,
            synthesis_sha256=draft.synthesis_sha256,
            base_publication_artifact_id=draft.base_publication_artifact_id,
            base_publication_sha256=draft.base_publication_sha256,
            blocks=(),
            author_id=draft.author_id,
            content_sha256="0" * 64,
        )


def test_analyst_observation_projection_is_versioned_and_requires_citations() -> None:
    investigation_id = uuid4()
    observation = _observation(investigation_id)
    finding = InvestigationFinding(
        investigation_id=investigation_id,
        kind=FindingKind.NETWORK_BEHAVIOUR,
        assessment=FindingAssessment.SUPPORTED,
        statement="A preserved certificate lists both infrastructure domains.",
        observation_refs=(observation.id,),
    )
    note = AnalystObservationV1(
        id=uuid4(),
        anchor="section:1:paragraph:0001",
        text="The shared certificate links the two domains, but does not identify an operator.",
        state=AnalystObservationState.INFERRED,
        relation=AnalystObservationRelation.QUALIFIES,
        finding_refs=(finding.id,),
        evidence_refs=(observation.id,),
    )
    blocks = opinion_blocks_with_observations(
        (
            OpinionBlock(
                block_type=OpinionBlockType.KEY_FINDINGS,
                text="The report identifies two domains.",
                finding_refs=(finding.id,),
                evidence_refs=(observation.id,),
                qualification=OpinionClaimQualification.FACT,
            ),
        ),
        (note,),
    )
    opinion = _opinion(blocks, investigation_id=investigation_id)

    assert opinion.observations == (note,)
    assert len(opinion.renderable_blocks) == 1
    assert opinion.to_payload()["schema"] == "analyst-opinion.v1"
    assert verify_opinion_citations(opinion, (finding,), (observation,)) == ()

    with pytest.raises(ValueError, match="evidence references"):
        AnalystObservationV1(
            id=uuid4(),
            anchor="section:1:paragraph:0001",
            text="A factual observation without a source.",
            state=AnalystObservationState.OBSERVED,
            relation=AnalystObservationRelation.CONFIRMS,
        )


def test_bridge_block_provenance_roundtrips_through_existing_projection_payload() -> None:
    text = "Le comportement est confirmé par la mesure citée."
    draft_ref = BridgeDraftReferenceV1(
        invocation_id=str(uuid4()),
        text_sha256=hashlib.sha256(text.encode()).hexdigest(),
    )
    review_ref = BridgeReviewReferenceV1(
        invocation_id=str(uuid4()),
        output_sha256="a" * 64,
        reviewed_text_sha256=draft_ref.text_sha256,
    )
    body = OpinionBlock(
        block_type=OpinionBlockType.KEY_FINDINGS,
        text=text,
        qualification=OpinionClaimQualification.HYPOTHESIS,
        bridge_authored=True,
        bridge_draft_ref=draft_ref,
        bridge_review_ref=review_ref,
    )
    opinion = _opinion(opinion_blocks_with_observations((body,), ()))

    payload = opinion.content_payload()
    serialized_blocks = payload["blocks"]
    reconstructed_blocks = tuple(
        OpinionBlock(
            block_type=OpinionBlockType(item["type"]),
            text=item["text"],
            finding_refs=tuple(UUID(ref) for ref in item["finding_refs"]),
            evidence_refs=tuple(UUID(ref) for ref in item["evidence_refs"]),
            qualification=OpinionClaimQualification(item["qualification"]),
            certainty=item["certainty"],
        )
        for item in serialized_blocks
    )
    reconstructed = AnalystOpinionV1(
        id=opinion.id,
        version=opinion.version,
        investigation_id=opinion.investigation_id,
        synthesis_artifact_id=opinion.synthesis_artifact_id,
        synthesis_sha256=opinion.synthesis_sha256,
        base_publication_artifact_id=opinion.base_publication_artifact_id,
        base_publication_sha256=opinion.base_publication_sha256,
        blocks=reconstructed_blocks,
        author_id=opinion.author_id,
        created_at=opinion.created_at,
        content_sha256=opinion.content_sha256,
    )

    assert reconstructed.blocks[0].bridge_authored is True
    assert reconstructed.blocks[0].bridge_draft_ref == draft_ref
    assert reconstructed.blocks[0].bridge_review_ref == review_ref
    assert reconstructed.content_sha256 == opinion.content_sha256


def test_bridge_draft_reference_preserves_original_text_when_operator_adapts_it() -> None:
    bridge_text = "Bridge : le protocole C2 n'a pas été testé sur cet échantillon."
    final_text = "Le protocole C2 n'a pas été testé sur cet échantillon."
    reference = BridgeDraftReferenceV1(
        invocation_id=str(uuid4()),
        text_sha256=hashlib.sha256(final_text.encode()).hexdigest(),
        source_text_sha256=hashlib.sha256(bridge_text.encode()).hexdigest(),
        source_observation_id=UUID(int=704),
    )
    opinion = _opinion(
        (
            OpinionBlock(
                block_type=OpinionBlockType.NETWORK_AND_INFRASTRUCTURE,
                text=final_text,
                bridge_authored=True,
                bridge_draft_ref=reference,
            ),
        )
    )

    assert reference.operator_modified is True
    assert reference.original_text_sha256 == hashlib.sha256(bridge_text.encode()).hexdigest()
    assert reference.final_text_sha256 == hashlib.sha256(final_text.encode()).hexdigest()
    assert reference.to_payload()["source_observation_id"] == str(UUID(int=704))
    assert opinion_internal_text_markers(opinion) == ()


def test_publication_text_linter_detects_internal_markers_and_missing_annexes() -> None:
    opinion = _opinion(
        (
            OpinionBlock(
                block_type=OpinionBlockType.KEY_FINDINGS,
                text=(
                    "SUPPORTED PARTIAL bridge_authored (observation_ref=123); "
                    "confidence=0.9; status=draft; bridge_draft_ref=abc; "
                    "bridge_invocation_id=abc; source_observation_id=abc; "
                    "source_text_sha256=abc; usable=false. Voir annexe A."
                ),
            ),
        )
    )

    markers = opinion_internal_text_markers(opinion)
    assert {item["marker"] for item in markers} >= {
        "SUPPORTED",
        "PARTIAL",
        "bridge_authored",
        "observation_ref",
        "confidence=",
        "workflow_status",
        "provenance_identifier",
    }
    assert missing_opinion_annex_references(opinion) == ("A",)
    assert missing_opinion_annex_references(opinion, available_annex_ids=("A",)) == ()


def test_opinion_text_cleanup_preserves_uncertainty_reservations() -> None:
    text = "Réserves : attribution non déterminée; protocole non testé."

    normalized = normalize_opinion_text(OpinionBlockType.KEY_FINDINGS, text)

    assert "non déterminée" in normalized
    assert "non testé" in normalized


def test_bridge_authorship_marker_requires_reference_and_note_target_type() -> None:
    with pytest.raises(ValueError, match="require a draft reference"):
        OpinionBlock(
            block_type=OpinionBlockType.KEY_FINDINGS,
            text="Texte marqué comme rédigé avec Bridge.",
            bridge_authored=True,
        )

    note_text = "Une réserve reste à établir."
    note_ref = BridgeDraftReferenceV1(
        invocation_id=str(uuid4()),
        text_sha256=hashlib.sha256(note_text.encode()).hexdigest(),
    )
    with pytest.raises(ValueError, match="target block type"):
        AnalystObservationV1(
            id=uuid4(),
            anchor="section:1:paragraph:0001",
            text=note_text,
            state=AnalystObservationState.UNRESOLVED,
            relation=AnalystObservationRelation.UNRESOLVED,
            bridge_authored=True,
            bridge_draft_ref=note_ref,
        )

    note = AnalystObservationV1(
        id=uuid4(),
        anchor="section:1:paragraph:0001",
        text=note_text,
        state=AnalystObservationState.UNRESOLVED,
        relation=AnalystObservationRelation.UNRESOLVED,
        bridge_authored=True,
        bridge_block_type=OpinionBlockType.UNCERTAINTIES_AND_NEXT_LEADS,
        bridge_draft_ref=note_ref,
    )
    assert AnalystObservationV1.from_payload(note.to_payload()) == note
    opinion = _opinion(opinion_blocks_with_observations((), (note,)))
    assert opinion.observations == (note,)
