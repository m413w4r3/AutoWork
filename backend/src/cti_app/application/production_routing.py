"""Compute and durably adopt the deterministic publication route for a run."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from cti_app.application.persistence import ProductionUnitOfWork, ProductionUnitOfWorkFactory
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.production_brief_synthesis import (
    brief_core_primary_sources_without_source_verified_date,
    brief_timeline_from_extraction,
)
from cti_app.application.production_references import production_reference_corpus_from_json
from cti_app.application.production_repair_keys import (
    repair_key_for_source_extraction_failure,
    repair_key_for_supplemental_source,
)
from cti_app.domain.collection import CollectionState
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionInputSnapshot,
    ProductionRepairAction,
    ProductionRepairDecision,
    ProductionRepairIssueKind,
    ProductionRun,
    ProductionRunStatus,
)
from cti_app.domain.production_extraction import (
    ProductionExtractionOmissionReason,
    ProductionExtractionV1,
    production_extraction_from_json,
    production_extraction_hashes,
)
from cti_app.domain.production_references import (
    PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    ProductionEditorialRole,
    ProductionReferenceCorpusV1,
    ProductionSourceCriticality,
    ProductionSourceCriticalityReason,
    production_source_criticality,
)
from cti_app.domain.production_relevance import (
    RELEVANCE_PROJECTION_SCHEMA_VERSION,
    RelevanceProjectionV1,
    relevance_projection_from_json,
)
from cti_app.domain.production_routing import (
    ROUTING_POLICY_VERSION,
    BriefRoutingFeasibilityV1,
    ProductionRoutingArtifactInputV1,
    ProductionRoutingDecisionV1,
    RoutingCriticalSourceDiagnosticV1,
    RoutingHumanWaiverPath,
    RoutingReasonCode,
    RoutingRemainingControlCode,
    RoutingStatus,
    RoutingWaiverUnavailableReason,
    critical_source_omission_diagnostics,
    decide_publication_routing,
)
from cti_app.infrastructure.legitimate_services import load_legitimate_services


class ProductionRoutingRedecisionConflictError(RuntimeError):
    """A caller's route or run fence no longer names the adopted decision."""

    code = "production_routing_redecision_stale"


async def get_adopted_production_routing_decision(
    *, uow: ProductionUnitOfWork, run: ProductionRun
) -> ProductionRoutingDecisionV1 | None:
    """Load the valid decided route currently adopted by this production run."""
    if run.routing_decision_id is None:
        return None
    decision = await uow.production_routing_decisions.get(run.routing_decision_id)
    if (
        decision is None
        or decision.status is not RoutingStatus.DECIDED
        or decision.publication_kind is None
        or decision.production_run_id != run.id
        or decision.pipeline_generation != run.pipeline_generation
    ):
        return None
    return decision


def compute_brief_routing_feasibility(
    *,
    extraction: ProductionExtractionV1,
    projection: RelevanceProjectionV1,
    snapshot: ProductionInputSnapshot | None,
) -> BriefRoutingFeasibilityV1:
    """Run the same pre-model chronology predicate used by brief synthesis."""
    from cti_app.application.production_synthesis import build_synthesis_timeline

    if snapshot is not None and not _snapshot_matches_extraction(snapshot, extraction):
        raise ValueError("production input snapshot does not match canonical extraction")
    candidates = build_synthesis_timeline(extraction)
    timeline = brief_timeline_from_extraction(
        extraction,
        candidates,
        snapshot=snapshot,
        projection=projection,
    )
    return BriefRoutingFeasibilityV1(
        dated_entry_count=len(timeline or ()),
        reason=None if timeline else "brief_chronology_unavailable",
        missing_source_urls=brief_core_primary_sources_without_source_verified_date(extraction),
        needs=(() if timeline else ("dated source acquisition or an eligible publication date",)),
    )


def brief_feasibility_for_routing(
    *,
    extraction: ProductionExtractionV1,
    projection: RelevanceProjectionV1,
    snapshot: ProductionInputSnapshot | None,
) -> tuple[BriefRoutingFeasibilityV1, RoutingReasonCode | None]:
    """Feasibility plus the lineage error to attach to the extraction input.

    A snapshot that does not match the canonical extraction is a provenance error
    (synthesis refuses it), never an absent snapshot; only a genuinely absent
    snapshot keeps the source-dated-event behaviour.
    """
    if snapshot is not None and not _snapshot_matches_extraction(snapshot, extraction):
        return (
            BriefRoutingFeasibilityV1(
                dated_entry_count=0,
                reason="brief_feasibility_inputs_unavailable",
                needs=("a production input snapshot matching the canonical extraction",),
            ),
            RoutingReasonCode.PROVENANCE_MISMATCH,
        )
    try:
        return (
            compute_brief_routing_feasibility(
                extraction=extraction, projection=projection, snapshot=snapshot
            ),
            None,
        )
    except (KeyError, TypeError, ValueError):
        return (
            BriefRoutingFeasibilityV1(
                dated_entry_count=0,
                reason="brief_feasibility_inputs_unavailable",
                needs=("verified extraction and relevance artifacts",),
            ),
            None,
        )


def _snapshot_matches_extraction(
    snapshot: ProductionInputSnapshot, extraction: ProductionExtractionV1
) -> bool:
    return (
        snapshot.subject_id == extraction.subject_id
        and snapshot.input_hash == extraction.production_input_hash
    )


async def decide_and_adopt_production_routing(
    *,
    uow_factory: ProductionUnitOfWorkFactory,
    artifact_store: ProductionArtifactStore,
    production_run_id: UUID,
    expected_version: int,
    decided_at: datetime | None = None,
) -> ProductionRoutingDecisionV1:
    """Load exact current artifacts, decide, append, and adopt in one UOW."""
    now = decided_at or datetime.now(UTC)
    async with uow_factory() as uow:
        run = await uow.production_runs.get(production_run_id)
        if run is None:
            raise ValueError("production routing run does not exist")
        stored = await decide_production_routing_in_uow(
            uow=uow,
            artifact_store=artifact_store,
            run=run,
            expected_version=expected_version,
            decided_at=now,
        )
        await uow.commit()
        return stored


async def redecide_production_routing(
    *,
    uow_factory: ProductionUnitOfWorkFactory,
    artifact_store: ProductionArtifactStore,
    production_run_id: UUID,
    expected_routing_decision_id: UUID,
    expected_decision_hash: str,
    expected_pipeline_generation: int,
    expected_run_version: int,
    decided_at: datetime | None = None,
) -> ProductionRoutingDecisionV1:
    """Recompute current routing behind route, generation, and run-version CAS fences."""
    now = decided_at or datetime.now(UTC)
    async with uow_factory() as uow:
        get_for_update = getattr(uow.production_runs, "get_for_update", None)
        if callable(get_for_update):
            run = await get_for_update(production_run_id)
        else:
            run = await uow.production_runs.get(production_run_id)
        if run is None:
            raise ValueError("production routing run does not exist")
        if (
            run.version != expected_run_version
            or run.pipeline_generation != expected_pipeline_generation
            or run.routing_decision_id != expected_routing_decision_id
        ):
            raise ProductionRoutingRedecisionConflictError
        current = await uow.production_routing_decisions.get(expected_routing_decision_id)
        if (
            current is None
            or current.production_run_id != run.id
            or current.pipeline_generation != expected_pipeline_generation
            or current.decision_hash != expected_decision_hash
        ):
            raise ProductionRoutingRedecisionConflictError
        decision = await decide_production_routing_in_uow(
            uow=uow,
            artifact_store=artifact_store,
            run=run,
            expected_version=expected_run_version,
            decided_at=now,
        )
        await uow.commit()
        return decision


async def decide_production_routing_in_uow(
    *,
    uow: Any,
    artifact_store: ProductionArtifactStore,
    run: ProductionRun,
    expected_version: int,
    decided_at: datetime | None = None,
) -> ProductionRoutingDecisionV1:
    """Compute and append a route within a caller-owned transaction."""
    now = decided_at or datetime.now(UTC)
    extraction_input, diagnostics = await _load_extraction_input(
        uow=uow,
        artifact_store=artifact_store,
        run_id=run.id,
    )
    relevance_input = await _load_relevance_input(
        uow=uow,
        artifact_store=artifact_store,
        run_id=run.id,
    )
    if isinstance(extraction_input.payload, ProductionExtractionV1):
        diagnostics = (
            *diagnostics,
            *critical_source_omission_diagnostics(
                extraction_input.payload,
                existing_source_urls=frozenset(item.source_url for item in diagnostics),
            ),
        )
    if diagnostics:
        references_artifact, reference_corpus = await _load_reference_corpus(
            uow=uow,
            artifact_store=artifact_store,
            run_id=run.id,
        )
    else:
        references_artifact, reference_corpus = None, None
    effective_decisions = await _effective_source_repair_decisions(uow, run)
    diagnostics = await _resolve_source_repair_dispositions(
        uow=uow,
        run=run,
        extraction_input=extraction_input,
        references_artifact=references_artifact,
        reference_corpus=reference_corpus,
        diagnostics=diagnostics,
        effective_decisions=effective_decisions,
    )
    snapshot = await uow.production_input_snapshots.get_by_run(run.id)
    snapshot_provenance_mismatch = False
    if snapshot is not None and (
        not isinstance(snapshot, ProductionInputSnapshot)
        or snapshot.production_run_id != run.id
        or snapshot.subject_id != run.subject_id
    ):
        snapshot_provenance_mismatch = True
        snapshot = None
    if (
        isinstance(snapshot, ProductionInputSnapshot)
        and isinstance(extraction_input.payload, ProductionExtractionV1)
        and not _snapshot_matches_extraction(snapshot, extraction_input.payload)
    ):
        snapshot_provenance_mismatch = True
        snapshot = None
    if snapshot_provenance_mismatch and extraction_input.validation_error is None:
        extraction_input = replace(
            extraction_input,
            validation_error=RoutingReasonCode.PROVENANCE_MISMATCH,
        )
    if isinstance(extraction_input.payload, ProductionExtractionV1) and isinstance(
        relevance_input.payload, RelevanceProjectionV1
    ):
        if snapshot_provenance_mismatch:
            brief_feasibility = BriefRoutingFeasibilityV1(
                dated_entry_count=0,
                reason="brief_feasibility_inputs_unavailable",
                needs=("a production input snapshot matching the canonical extraction",),
            )
        else:
            try:
                brief_feasibility = compute_brief_routing_feasibility(
                    extraction=extraction_input.payload,
                    projection=relevance_input.payload,
                    snapshot=snapshot,
                )
            except (KeyError, TypeError, ValueError):
                brief_feasibility = BriefRoutingFeasibilityV1(
                    dated_entry_count=0,
                    reason="brief_feasibility_inputs_unavailable",
                    needs=("verified extraction and relevance artifacts",),
                )
    else:
        brief_feasibility = BriefRoutingFeasibilityV1(
            dated_entry_count=0,
            reason="brief_feasibility_inputs_unavailable",
            needs=("verified extraction and relevance artifacts",),
        )
    decision = decide_publication_routing(
        production_run_id=run.id,
        subject_id=run.subject_id,
        pipeline_generation=run.pipeline_generation,
        extraction_input=extraction_input,
        relevance_input=relevance_input,
        legitimate_services=load_legitimate_services(),
        decided_at=now,
        brief_feasibility=brief_feasibility,
        critical_source_diagnostics=diagnostics,
    )
    return cast(
        ProductionRoutingDecisionV1,
        await uow.production_routing_decisions.append_and_adopt(
            decision,
            expected_version=expected_version,
        ),
    )


async def _load_reference_corpus(
    *,
    uow: Any,
    artifact_store: ProductionArtifactStore,
    run_id: UUID,
) -> tuple[ProductionArtifact | None, ProductionReferenceCorpusV1 | None]:
    if getattr(uow, "production_artifacts", None) is None:
        return None, None
    artifact, payload, _error = await _load_artifact_payload(
        uow=uow,
        artifact_store=artifact_store,
        run_id=run_id,
        stage=ProductionArtifactStage.REFERENCES,
    )
    if artifact is None or payload is None:
        return artifact, None
    try:
        return artifact, production_reference_corpus_from_json(payload)
    except (KeyError, TypeError, ValueError):
        return artifact, None


async def _effective_source_repair_decisions(
    uow: Any, run: ProductionRun
) -> tuple[ProductionRepairDecision, ...]:
    repository = getattr(uow, "production_repair_decisions", None)
    if repository is None:
        return ()
    getter = getattr(repository, "effective_decisions", None)
    if callable(getter):
        return tuple(await getter(run.edition_id, run.subject_id))
    listing = getattr(repository, "list_for_edition", None)
    if callable(listing):
        history = await listing(run.edition_id, run.subject_id)
        latest: dict[str, ProductionRepairDecision] = {}
        for item in history:
            latest[item.repair_key] = item
        return tuple(latest.values())
    return ()


async def source_loss_route_matches_current_inputs(
    *,
    uow: Any,
    artifact_store: ProductionArtifactStore | None,
    run: ProductionRun,
    decision: ProductionRoutingDecisionV1,
    extraction_artifact: ProductionArtifact | None,
    relevance_artifact: ProductionArtifact | None,
) -> bool:
    """Check a persisted source-loss route against the exact inputs synthesis loaded.

    This deliberately reads only EXTRACTION and RELEVANCE_PROJECTION. Recomputing
    the route would also load REFERENCES to resolve its repair context.
    """
    if artifact_store is None:
        return False
    if (
        extraction_artifact is None
        or extraction_artifact.production_run_id != run.id
        or extraction_artifact.subject_id != run.subject_id
        or extraction_artifact.stage is not ProductionArtifactStage.EXTRACTION
        or extraction_artifact.status is not ProductionArtifactStatus.VERIFIED
        or relevance_artifact is None
        or relevance_artifact.production_run_id != run.id
        or relevance_artifact.subject_id != run.subject_id
        or relevance_artifact.stage is not ProductionArtifactStage.RELEVANCE_PROJECTION
        or relevance_artifact.status is not ProductionArtifactStatus.VERIFIED
    ):
        return False

    extraction_input, _diagnostics = await _load_extraction_input(
        uow=uow,
        artifact_store=artifact_store,
        run_id=run.id,
        artifact=extraction_artifact,
    )
    relevance_input = await _load_relevance_input(
        uow=uow,
        artifact_store=artifact_store,
        run_id=run.id,
        artifact=relevance_artifact,
    )
    if (
        extraction_input.artifact is None
        or extraction_input.artifact_hash is None
        or relevance_input.artifact is None
        or relevance_input.artifact_hash is None
        or decision.extraction_artifact_id != extraction_artifact.id
        or decision.extraction_artifact_hash != extraction_input.artifact_hash
        or decision.relevance_artifact_id != relevance_artifact.id
        or decision.relevance_artifact_hash != relevance_input.artifact_hash
    ):
        return False

    consumed_diagnostics: list[RoutingCriticalSourceDiagnosticV1] = []
    for diagnostic in decision.critical_source_diagnostics:
        consumed = diagnostic.human_waiver_path is RoutingHumanWaiverPath.CONSUMED_BY_ROUTING
        if diagnostic.repair_decision_id is not None and not consumed:
            return False
        if consumed:
            if (
                diagnostic.repair_key is None
                or diagnostic.repair_decision_id is None
                or diagnostic.expected_effective_decision_id != diagnostic.repair_decision_id
            ):
                return False
            consumed_diagnostics.append(diagnostic)

    if not consumed_diagnostics:
        return True

    effective_by_key = {
        item.repair_key: item for item in await _effective_source_repair_decisions(uow, run)
    }
    return all(
        (effective := effective_by_key.get(diagnostic.repair_key or "")) is not None
        and effective.id == diagnostic.repair_decision_id
        for diagnostic in consumed_diagnostics
    )


async def re_adopt_source_loss_route_for_generation(
    *,
    uow_factory: ProductionUnitOfWorkFactory,
    artifact_store: ProductionArtifactStore,
    run: ProductionRun,
    decision: ProductionRoutingDecisionV1,
) -> ProductionRoutingDecisionV1 | None:
    """Carry a verified source-loss route into a retry generation without REFERENCES.

    This only re-adopts the same policy result after checking the exact current
    extraction, relevance projection, and effective repair decisions. The
    current routing policy is re-evaluated over the persisted diagnostics so
    the new generation receives its normal identity and hash.
    """
    async with uow_factory() as uow:
        get_for_update = getattr(uow.production_runs, "get_for_update", None)
        latest = (
            await get_for_update(run.id)
            if callable(get_for_update)
            else await uow.production_runs.get(run.id)
        )
        if (
            latest is None
            or latest.status is ProductionRunStatus.CANCELLED
            or latest.pipeline_generation != run.pipeline_generation
            or latest.routing_decision_id != decision.decision_id
            or decision.production_run_id != latest.id
            or decision.pipeline_generation >= latest.pipeline_generation
            or decision.policy_version != ROUTING_POLICY_VERSION
            or decision.status is not RoutingStatus.DECIDED
            or decision.publication_kind is None
        ):
            return None

        current = await uow.production_routing_decisions.get(decision.decision_id)
        if current is None or current.decision_hash != decision.decision_hash:
            return None
        extraction_artifact = await uow.production_artifacts.get_current(
            latest.id, ProductionArtifactStage.EXTRACTION.value
        )
        relevance_artifact = await uow.production_artifacts.get_current(
            latest.id, ProductionArtifactStage.RELEVANCE_PROJECTION.value
        )
        if not await source_loss_route_matches_current_inputs(
            uow=uow,
            artifact_store=artifact_store,
            run=latest,
            decision=current,
            extraction_artifact=extraction_artifact,
            relevance_artifact=relevance_artifact,
        ):
            return None

        extraction_input, _ = await _load_extraction_input(
            uow=uow,
            artifact_store=artifact_store,
            run_id=latest.id,
            artifact=extraction_artifact,
        )
        relevance_input = await _load_relevance_input(
            uow=uow,
            artifact_store=artifact_store,
            run_id=latest.id,
            artifact=relevance_artifact,
        )
        snapshot = await uow.production_input_snapshots.get_by_run(latest.id)
        snapshot_provenance_mismatch = (
            snapshot is not None
            and isinstance(extraction_input.payload, ProductionExtractionV1)
            and not _snapshot_matches_extraction(snapshot, extraction_input.payload)
        )
        if snapshot_provenance_mismatch:
            extraction_input = replace(
                extraction_input,
                validation_error=RoutingReasonCode.PROVENANCE_MISMATCH,
            )
        if (
            isinstance(extraction_input.payload, ProductionExtractionV1)
            and isinstance(relevance_input.payload, RelevanceProjectionV1)
            and not snapshot_provenance_mismatch
        ):
            try:
                brief_feasibility = compute_brief_routing_feasibility(
                    extraction=extraction_input.payload,
                    projection=relevance_input.payload,
                    snapshot=snapshot,
                )
            except (KeyError, TypeError, ValueError):
                brief_feasibility = BriefRoutingFeasibilityV1(
                    dated_entry_count=0,
                    reason="brief_feasibility_inputs_unavailable",
                    needs=("verified extraction and relevance artifacts",),
                )
        else:
            brief_feasibility = BriefRoutingFeasibilityV1(
                dated_entry_count=0,
                reason="brief_feasibility_inputs_unavailable",
                needs=("verified extraction and relevance artifacts",),
            )

        rebound = decide_publication_routing(
            production_run_id=latest.id,
            subject_id=latest.subject_id,
            pipeline_generation=latest.pipeline_generation,
            extraction_input=extraction_input,
            relevance_input=relevance_input,
            legitimate_services=load_legitimate_services(),
            decided_at=datetime.now(UTC),
            brief_feasibility=brief_feasibility,
            critical_source_diagnostics=current.critical_source_diagnostics,
        )
        original_identity = replace(
            rebound,
            decision_id=current.decision_id,
            pipeline_generation=current.pipeline_generation,
            input_hash=current.input_hash,
            decided_at=current.decided_at,
            decision_hash=current.decision_hash,
        )
        if original_identity != current:
            return None

        adopted = await uow.production_routing_decisions.append_and_adopt(
            rebound,
            expected_version=latest.version,
        )
        await uow.commit()
        return adopted


async def _resolve_source_repair_dispositions(
    *,
    uow: Any,
    run: ProductionRun,
    extraction_input: ProductionRoutingArtifactInputV1,
    references_artifact: ProductionArtifact | None,
    reference_corpus: ProductionReferenceCorpusV1 | None,
    diagnostics: tuple[RoutingCriticalSourceDiagnosticV1, ...],
    effective_decisions: tuple[ProductionRepairDecision, ...],
) -> tuple[RoutingCriticalSourceDiagnosticV1, ...]:
    """Bind each blocking diagnostic to an exact current Q1 or Q2 source issue."""
    extraction = extraction_input.payload
    extraction_artifact = extraction_input.artifact
    if not isinstance(extraction, ProductionExtractionV1):
        return tuple(
            replace(
                diagnostic,
                waiver_unavailable_reason=(
                    RoutingWaiverUnavailableReason.NO_CURRENT_REPAIR_ISSUE
                    if diagnostic.criticality is ProductionSourceCriticality.CRITICAL
                    else None
                ),
            )
            for diagnostic in diagnostics
        )

    decisions_by_key = {item.repair_key: item for item in effective_decisions}
    references_by_url = (
        {source.canonical_url: source for source in reference_corpus.sources}
        if reference_corpus is not None
        else {}
    )
    covered_urls = (
        frozenset(source.canonical_url for source in extraction.sources)
        if extraction_artifact is not None and extraction_artifact.status.value == "verified"
        else frozenset()
    )
    extraction_omissions = {
        omission.canonical_url: omission for omission in extraction.omitted_sources
    }
    resolved: list[RoutingCriticalSourceDiagnosticV1] = []
    for diagnostic in diagnostics:
        if diagnostic.criticality is not ProductionSourceCriticality.CRITICAL:
            resolved.append(diagnostic)
            continue

        key: str | None = None
        issue_kind: ProductionRepairIssueKind | None = None
        observed_artifact: ProductionArtifact | None = None
        issue_failure_code: str | None = None
        issue_criticality: ProductionSourceCriticality = diagnostic.criticality
        issue_criticality_reason = diagnostic.criticality_reason

        omission = extraction_omissions.get(diagnostic.source_url)
        if (
            omission is not None
            and omission.reason is ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED
            and omission.error_code == diagnostic.failure_code
            and extraction_artifact is not None
        ):
            key = repair_key_for_source_extraction_failure(
                edition_id=run.edition_id,
                subject_id=run.subject_id,
                source_url=omission.canonical_url,
                observed_artifact_id=extraction_artifact.id,
                observed_references_artifact_id=(
                    references_artifact.id if references_artifact is not None else None
                ),
                failure_code=omission.error_code,
            )
            issue_kind = ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED
            observed_artifact = extraction_artifact
            issue_failure_code = omission.error_code
            source = references_by_url.get(omission.canonical_url)
            if source is None:
                issue_criticality = ProductionSourceCriticality.CRITICAL
                issue_criticality_reason = ProductionSourceCriticalityReason.COVERAGE_UNKNOWN.value
            else:
                issue_criticality, reason = production_source_criticality(
                    source,
                    sources=tuple(
                        candidate
                        for candidate in reference_corpus.sources
                        if candidate.canonical_url in covered_urls
                    )
                    if reference_corpus is not None
                    else (),
                )
                issue_criticality_reason = reason.value
        elif references_artifact is not None and reference_corpus is not None:
            source = references_by_url.get(diagnostic.source_url)
            if source is not None and not source.eligible_for_extraction:
                collection_repository = getattr(uow, "source_collections", None)
                lookup_collection = getattr(collection_repository, "get_by_canonical_url", None)
                collection = (
                    await lookup_collection(run.subject_id, source.canonical_url)
                    if callable(lookup_collection)
                    else None
                )
                collection_failure = getattr(collection, "failure_reason_code", None)
                issue_failure_code = getattr(
                    collection_failure, "value", collection_failure
                ) or getattr(collection, "error_reason", None)
                collection_state = getattr(collection, "state", None)
                collection_state = getattr(collection_state, "value", collection_state)
                collection_is_archived = collection_state in {
                    CollectionState.ARCHIVED.value,
                    CollectionState.EXTRACTED.value,
                    CollectionState.COMPLETED.value,
                }
                if collection is not None and not collection_is_archived:
                    key = repair_key_for_supplemental_source(
                        edition_id=run.edition_id,
                        subject_id=run.subject_id,
                        source_url=source.canonical_url,
                    )
                    issue_kind = ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED
                    observed_artifact = references_artifact
                    issue_criticality, reason = production_source_criticality(
                        source,
                        sources=tuple(
                            candidate
                            for candidate in reference_corpus.sources
                            if candidate.canonical_url in covered_urls
                        ),
                    )
                    issue_criticality_reason = reason.value

        if key is None or issue_kind is None or observed_artifact is None:
            resolved.append(
                replace(
                    diagnostic,
                    observed_artifact_id=(
                        extraction_artifact.id if extraction_artifact is not None else None
                    ),
                    observed_pipeline_generation=run.pipeline_generation,
                    expected_effective_decision_id=None,
                    waiver_unavailable_reason=(
                        RoutingWaiverUnavailableReason.NO_CURRENT_REPAIR_ISSUE
                    ),
                )
            )
            continue

        decision = decisions_by_key.get(key)
        observed_decision = decision is not None and (
            decision.production_run_id == run.id
            and decision.edition_id == run.edition_id
            and decision.subject_id == run.subject_id
            and decision.issue_kind is issue_kind
            and decision.observed_artifact_id == observed_artifact.id
            and decision.observed_pipeline_generation == run.pipeline_generation
        )
        expected_effective_id = decision.id if decision is not None and observed_decision else None
        identity_matches = (
            (
                issue_kind is ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED
                or issue_failure_code == diagnostic.failure_code
            )
            and issue_criticality is diagnostic.criticality
            and issue_criticality_reason == diagnostic.criticality_reason
            and diagnostic.policy_version == PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION
        )
        if not identity_matches:
            resolved.append(
                replace(
                    diagnostic,
                    repair_key=key,
                    observed_artifact_id=observed_artifact.id,
                    observed_pipeline_generation=run.pipeline_generation,
                    expected_effective_decision_id=expected_effective_id,
                    waiver_unavailable_reason=(
                        RoutingWaiverUnavailableReason.REPAIR_ISSUE_IDENTITY_MISMATCH
                    ),
                )
            )
            continue

        waiver_matches = (
            observed_decision
            and decision is not None
            and decision.action is ProductionRepairAction.CONTINUE_WITHOUT_SOURCE
            and bool((decision.reason or "").strip())
            and decision.failure_code
            == (
                issue_failure_code
                if issue_kind is ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED
                else diagnostic.failure_code
            )
            and decision.source_criticality is diagnostic.criticality
            and decision.criticality_reason is not None
            and decision.criticality_reason.value == diagnostic.criticality_reason
            and decision.criticality_policy_version == diagnostic.policy_version
            and diagnostic.policy_version == PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION
        )
        resolved.append(
            replace(
                diagnostic,
                repair_key=key,
                observed_artifact_id=observed_artifact.id,
                observed_pipeline_generation=run.pipeline_generation,
                expected_effective_decision_id=expected_effective_id,
                repair_decision_id=decision.id if waiver_matches and decision is not None else None,
                repair_decision_actor_id=(
                    decision.actor_id if waiver_matches and decision is not None else None
                ),
                repair_decision_reason=(
                    decision.reason if waiver_matches and decision is not None else None
                ),
                remaining_control_code=(
                    RoutingRemainingControlCode.NO_ROUTING_BLOCK
                    if waiver_matches
                    else RoutingRemainingControlCode.HUMAN_REVIEW_REQUIRED
                ),
                human_waiver_path=(
                    RoutingHumanWaiverPath.CONSUMED_BY_ROUTING
                    if waiver_matches
                    else RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING
                ),
                waiver_unavailable_reason=(
                    None
                    if waiver_matches
                    else (
                        RoutingWaiverUnavailableReason.REPAIR_ISSUE_IDENTITY_MISMATCH
                        if observed_decision
                        else (
                            RoutingWaiverUnavailableReason.REPAIR_ISSUE_STALE
                            if decision is not None
                            else None
                        )
                    )
                ),
            )
        )
    return tuple(resolved)


async def _load_artifact_payload(
    *,
    uow: Any,
    artifact_store: ProductionArtifactStore,
    run_id: UUID,
    stage: ProductionArtifactStage,
    artifact: ProductionArtifact | None = None,
) -> tuple[ProductionArtifact | None, dict[str, Any] | None, RoutingReasonCode | None]:
    if artifact is None:
        artifact = await uow.production_artifacts.get_current(run_id, stage.value)
    if artifact is None:
        return None, None, None
    if artifact.canonical_blob_id is None:
        return (
            artifact,
            None,
            (
                RoutingReasonCode.INVALID_EXTRACTION_ARTIFACT
                if stage is ProductionArtifactStage.EXTRACTION
                else RoutingReasonCode.INVALID_RELEVANCE_ARTIFACT
            ),
        )
    blob = await uow.blobs.get(artifact.canonical_blob_id)
    if blob is None:
        return (
            artifact,
            None,
            (
                RoutingReasonCode.INVALID_EXTRACTION_ARTIFACT
                if stage is ProductionArtifactStage.EXTRACTION
                else RoutingReasonCode.INVALID_RELEVANCE_ARTIFACT
            ),
        )
    try:
        raw = await artifact_store.read_bytes(artifact.canonical_blob_id)
        if hashlib.sha256(raw).hexdigest() != blob.descriptor.sha256:
            raise ValueError("canonical artifact bytes do not match the blob SHA-256")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("canonical artifact payload must be an object")
    except Exception:
        return (
            artifact,
            None,
            (
                RoutingReasonCode.INVALID_EXTRACTION_ARTIFACT
                if stage is ProductionArtifactStage.EXTRACTION
                else RoutingReasonCode.INVALID_RELEVANCE_ARTIFACT
            ),
        )
    return artifact, payload, None


async def _load_extraction_input(
    *,
    uow: Any,
    artifact_store: ProductionArtifactStore,
    run_id: UUID,
    artifact: ProductionArtifact | None = None,
) -> tuple[ProductionRoutingArtifactInputV1, tuple[RoutingCriticalSourceDiagnosticV1, ...]]:
    artifact, payload, error = await _load_artifact_payload(
        uow=uow,
        artifact_store=artifact_store,
        run_id=run_id,
        stage=ProductionArtifactStage.EXTRACTION,
        artifact=artifact,
    )
    if artifact is None or payload is None:
        return ProductionRoutingArtifactInputV1(artifact, None, None, error), ()
    try:
        extraction = production_extraction_from_json(payload)
    except (KeyError, TypeError, ValueError):
        return (
            ProductionRoutingArtifactInputV1(
                artifact,
                None,
                None,
                RoutingReasonCode.INVALID_EXTRACTION_ARTIFACT,
            ),
            (),
        )
    diagnostics, diagnostics_error = _source_loss_diagnostics(artifact)
    artifact_hash = production_extraction_hashes(extraction)[0]
    return (
        ProductionRoutingArtifactInputV1(
            artifact,
            artifact_hash,
            extraction,
            diagnostics_error or error,
        ),
        diagnostics,
    )


async def _load_relevance_input(
    *,
    uow: Any,
    artifact_store: ProductionArtifactStore,
    run_id: UUID,
    artifact: ProductionArtifact | None = None,
) -> ProductionRoutingArtifactInputV1:
    artifact, payload, error = await _load_artifact_payload(
        uow=uow,
        artifact_store=artifact_store,
        run_id=run_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        artifact=artifact,
    )
    if artifact is None or payload is None:
        return ProductionRoutingArtifactInputV1(artifact, None, None, error)
    try:
        projection = relevance_projection_from_json(payload)
    except (KeyError, TypeError, ValueError):
        reason = (
            RoutingReasonCode.INCOMPLETE_PROJECTION
            if _projection_has_incomplete_coverage(payload)
            else RoutingReasonCode.INVALID_RELEVANCE_ARTIFACT
        )
        return ProductionRoutingArtifactInputV1(
            artifact,
            None,
            None,
            reason,
        )
    stored_projection_hash = artifact.metadata.get("projection_hash")
    if (
        stored_projection_hash is not None and stored_projection_hash != projection.projection_hash
    ) or artifact.input_hash != projection.input_hash:
        error = RoutingReasonCode.PROVENANCE_MISMATCH
    return ProductionRoutingArtifactInputV1(
        artifact,
        projection.projection_hash,
        projection,
        error,
    )


def _projection_has_incomplete_coverage(payload: dict[str, Any]) -> bool:
    """Recognize an omitted/duplicated classification before schema parsing hides it."""
    refs = payload.get("extraction_evidence_refs")
    classifications = payload.get("classifications")
    if not isinstance(refs, list) or not isinstance(classifications, list):
        return False
    if len(refs) != len(classifications):
        return True
    if payload.get("schema_version") != RELEVANCE_PROJECTION_SCHEMA_VERSION:
        return False
    indexes = [item.get("evidence_ref_index") for item in classifications if isinstance(item, dict)]
    if len(indexes) != len(classifications) or any(type(index) is not int for index in indexes):
        return False
    return set(indexes) != set(range(len(refs)))


def _source_loss_diagnostics(
    artifact: ProductionArtifact,
) -> tuple[tuple[RoutingCriticalSourceDiagnosticV1, ...], RoutingReasonCode | None]:
    verification = artifact.metadata.get("deterministic_verification", {})
    if not isinstance(verification, dict):
        return (), RoutingReasonCode.PROVENANCE_MISMATCH
    raw_diagnostics = verification.get("source_loss_diagnostics", [])
    if not isinstance(raw_diagnostics, list):
        return (), RoutingReasonCode.PROVENANCE_MISMATCH
    diagnostics: list[RoutingCriticalSourceDiagnosticV1] = []
    try:
        for item in raw_diagnostics:
            if not isinstance(item, dict):
                raise ValueError("source loss diagnostic must be an object")
            diagnostics.append(
                RoutingCriticalSourceDiagnosticV1(
                    source_id=item.get("source_id"),
                    source_url=item["source_url"],
                    failure_code=item["failure_code"],
                    tier=item["tier"],
                    criticality=ProductionSourceCriticality(item["source_criticality"]),
                    criticality_reason=item["criticality_reason"],
                    policy_version=item["criticality_policy_version"],
                    editorial_role=(
                        ProductionEditorialRole(item["editorial_role"])
                        if item.get("editorial_role") is not None
                        else None
                    ),
                )
            )
    except (KeyError, TypeError, ValueError):
        return (), RoutingReasonCode.PROVENANCE_MISMATCH
    return tuple(diagnostics), None
