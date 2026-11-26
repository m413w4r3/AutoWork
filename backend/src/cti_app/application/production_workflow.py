"""Main production workflow orchestration service."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from cti_app.application.analyst_vt_enrichment import VirusTotalSeedEnrichmentService
from cti_app.application.analytic_chart_compilation import AnalyticChartCompiler
from cti_app.application.collection import SupplementalSource
from cti_app.application.diagnostics import DiagnosticsLog
from cti_app.application.diagram_compilation import DiagramCompiler
from cti_app.application.jobs import JobCancelledError, JobExecutionContext
from cti_app.application.media_assets import MediaAssetStore
from cti_app.application.model_gateway import (
    ModelGateway,
    ModelGatewayError,
    ModelRequest,
    ModelRoutingHint,
)
from cti_app.application.persistence import (
    PRODUCTION_ROUTING_DECISION_STALE_CODE,
    ProductionRoutingDecisionRepository,
    UnitOfWork,
    UnitOfWorkFactory,
)
from cti_app.application.production_artifact_reuse import (
    ProductionArtifactReuseService,
    cross_run_reuse_allowed,
)
from cti_app.application.production_artifact_store import (
    ProductionArtifactStore,
    ProductionReuseStorageUnavailableError,
)
from cti_app.application.production_context import build_subject_production_context
from cti_app.application.production_editorial_enrichment import (
    EditorialEnrichmentExecutionStatus,
    ProductionEditorialEnrichmentExecution,
    ProductionEditorialEnrichmentService,
    validate_editorial_enrichment,
)
from cti_app.application.production_extraction import (
    PRODUCTION_EXTRACTION_SERVICE_VERSION,
    ExtractionPlan,
    ExtractionProgressEvent,
    ExtractionRejection,
    ProductionExtractionControlError,
    ProductionExtractionService,
    production_extraction_metadata,
    source_text_contract_version,
)
from cti_app.application.production_pacing import ProductionPacingPolicy
from cti_app.application.production_parsers import (
    ParseResult,
)
from cti_app.application.production_prompts import (
    REFERENCES_PROMPT_VERSION,
    ProductionPromptTemplates,
)
from cti_app.application.production_references import (
    PRODUCTION_REFERENCE_CORPUS_SCHEMA_VERSION,
    PRODUCTION_REFERENCE_PARSER_VERSION,
    ProductionReferenceProposal,
    build_production_reference_corpus,
    has_usable_core_source,
    observe_reference_collections,
    parse_production_reference_proposals,
    production_reference_corpus_from_json,
    production_reference_corpus_metadata,
)
from cti_app.application.production_relevance import (
    ProductionRelevanceProjectionService,
    RelevanceProjectionExecution,
    RelevanceProjectionExecutionStatus,
)
from cti_app.application.production_repair_payloads import ProductionRepairPayloadResolver
from cti_app.application.production_repairs import (
    build_repair_evidence_pack,
    reconcile_effective_repairs_in_uow,
    repair_key_for_rejection,
)
from cti_app.application.production_resume import EXTRACTION_PROGRESS_COMPLETED_STATUSES
from cti_app.application.production_routing import (
    decide_and_adopt_production_routing,
    re_adopt_source_loss_route_for_generation,
    source_loss_route_matches_current_inputs,
)
from cti_app.application.production_stages import (
    EditorialEnrichmentService,
    ExtractionService,
    ReferenceResearchService,
    SynthesisService,
    compute_input_hash,
)
from cti_app.application.production_synthesis import (
    ProductionSynthesisExecution,
    ProductionSynthesisService,
    SynthesisExecutionStatus,
)
from cti_app.application.publication_assembly import PublicationAssemblyService
from cti_app.application.publication_builder import PublicationAssemblyValidationError
from cti_app.application.publication_qa import ProductionQAService
from cti_app.config import get_settings
from cti_app.domain.collection import CollectionState
from cti_app.domain.production import (
    PRODUCTION_ROUTING_REVIEW_ERROR_CODE,
    DetectionRuleType,
    ExtractionProfile,
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionInputSnapshot,
    ProductionRepairIssueKind,
    ProductionRun,
    ProductionRunStatus,
    ProductionStage,
)
from cti_app.domain.production_editorial_enrichment import editorial_enrichment_from_json
from cti_app.domain.production_extraction import (
    ExtractionIndicatorStatus,
    ExtractionReuseState,
    ProductionExtractionOmissionReason,
    ProductionExtractionV1,
    production_extraction_from_json,
)
from cti_app.domain.production_references import (
    PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    ProductionReferenceCorpusV1,
    ProductionSourceCriticality,
    ProductionSourceCriticalityReason,
    production_source_criticality,
)
from cti_app.domain.production_relevance import relevance_projection_from_json
from cti_app.domain.production_routing import (
    ROUTING_POLICY_VERSION,
    ProductionRoutingDecisionV1,
    RoutingStatus,
)
from cti_app.domain.production_synthesis import production_synthesis_from_json
from cti_app.domain.publication import is_publication_ioc_artifact_type
from cti_app.domain.publication_document import parse_publication_document
from cti_app.domain.publication_kind import PublicationKind
from cti_app.logging import redact_sensitive_value

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from cti_app.application.collection import SubjectCollectionService


# Collection states that count as "the source is available for analysis".
_ARCHIVED_STATES = {"archived", "extracted", "completed"}

# REFERENCES names only the role and routing hint; the ModelRouter owns the
# backend choice, so this version carries no provider.
REFERENCES_ROUTING_POLICY_VERSION = "model-router-web-research-v1"
REFERENCES_PROMPT_TEMPLATE_ID = "production-references"

# Keep archive reads within the same decoded-document limit as collection and
# deterministic source processing. This is a local proof read, never prompt
# material.
MAX_ARCHIVED_SOURCE_BYTES = 25 * 1024 * 1024

# Bridge and network hiccups are worth retrying; anything else is a dead end
# for this attempt and must not silently burn the subject.
_TRANSIENT_CODES = {
    "bridge_server_error",
    "bridge_idle_timeout",
    "bridge_total_timeout",
    "bridge_timeout",
    "bridge_ui_timeout",
    "bridge_extension_disconnected",
    "bridge_unreachable",
    "bridge_rate_limited",
}

# The conversation itself is the problem, not the pipeline: retrying the same
# turn cannot help, but nothing is broken either.
_REVIEW_CODES = {
    "conversation_unavailable",
    "conversation_profile_mismatch",
    "conversation_busy",
    "external_llm_blocked",
}

_MODEL_SUBMISSION_RECONCILIATION_CODE = "model_submission_reconciliation_required"


def _transient_or_terminal(stage: str, exc: Exception) -> dict[str, Any]:
    code = str(getattr(exc, "code", "") or "")
    retryable = bool(getattr(exc, "retryable", False))
    if code == _MODEL_SUBMISSION_RECONCILIATION_CODE or code in _REVIEW_CODES:
        # The conversation is gone or busy: an operator has to look, but the
        # subject is not corrupted and the batch must keep moving.
        status = "needs_review"
    elif retryable or code in _TRANSIENT_CODES:
        status = "transient_error"
    else:
        status = "terminal_error"
    result = {
        "stage": stage,
        "status": status,
        "error_code": code or f"{stage}_failed",
        "error": str(exc),
        "details": getattr(exc, "details", None),
    }
    model_run_id = getattr(exc, "model_run_id", None)
    if isinstance(model_run_id, UUID):
        result["model_run_id"] = str(model_run_id)
    return result


def _durable_collection_fields(
    collection: Any | None, *, state_before_attempt: str
) -> dict[str, Any]:
    """Authoritative post-attempt collection facts; the pre-fetch state is only context."""

    def value(item: Any) -> Any:
        return getattr(item, "value", item)

    fields: dict[str, Any] = {"state_before_attempt": str(state_before_attempt)}
    if collection is None:
        return fields
    fields["collection_state"] = str(value(collection.state))
    fields["failure_reason_code"] = (
        None
        if collection.failure_reason_code is None
        else str(value(collection.failure_reason_code))
    )
    fields["collection_id"] = str(collection.id)
    fields["attempt_count"] = int(collection.attempt_count)
    fields["latest_attempt_id"] = (
        None if collection.latest_attempt_id is None else str(collection.latest_attempt_id)
    )
    return fields


def _supplemental_failure_fields(
    exc: Exception,
    *,
    canonical_url: str | None = None,
    collection_state: str | None = None,
    retry_attempted: bool = False,
) -> dict[str, Any]:
    """Keep structured collection failure context without exposing raw values."""
    raw_details = getattr(exc, "details", None)
    details = dict(raw_details) if isinstance(raw_details, dict) else {}
    fields: dict[str, Any] = {}
    if canonical_url is not None:
        fields["canonical_url"] = canonical_url
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        fields["error_code"] = code
    if collection_state is not None:
        fields["collection_state"] = collection_state
    retryable = getattr(exc, "retryable", None)
    if retryable is None:
        retryable = getattr(exc, "transient", None)
    if "failed_retryable" in details:
        retryable = bool(details["failed_retryable"])
    if isinstance(retryable, bool):
        fields["retryable"] = retryable
    if retry_attempted:
        fields["retry_attempted"] = True
    for key in ("failed_retryable", "blocked", "unavailable", "failed_terminal"):
        if key in details:
            fields[key] = details[key]
    if details:
        fields["details"] = details
    fields["error_type"] = type(exc).__name__
    # A supplemental publication that cannot be collected is a warning, never a pipeline failure.
    fields["classification"] = "warning"
    fields["operation"] = "supplemental_collection"
    fields["recovery_action"] = (
        "bounded_retry" if fields.get("retryable") is True else "reacquire_or_replace_source"
    )
    message = str(exc).strip()
    if message and message != fields.get("error_code"):
        fields["error_message"] = message[:1000]
    return fields


def _supplemental_failure_warning(
    exc: Exception,
    *,
    canonical_url: str | None = None,
) -> str:
    """Render a compact UI warning; full fields stay in structured diagnostics."""
    raw_details = getattr(exc, "details", None)
    details = raw_details if isinstance(raw_details, dict) else {}
    parts = ["supplemental_collection_failed"]
    if canonical_url is not None:
        parts.append(f"url={redact_sensitive_value(canonical_url)}")
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        parts.append(f"code={code}")
    else:
        parts.append(f"type={type(exc).__name__}")
    retryable = getattr(exc, "retryable", None)
    if retryable is None:
        retryable = getattr(exc, "transient", None)
    if isinstance(retryable, bool) and not any(
        key in details for key in ("failed_retryable", "blocked", "unavailable", "failed_terminal")
    ):
        parts.append(f"retryable={int(retryable)}")
    for key in ("failed_retryable", "blocked", "unavailable", "failed_terminal"):
        if key in details:
            parts.append(f"{key}={details[key]}")
    failures = details.get("collection_failures")
    if isinstance(failures, list):
        reason_codes = sorted(
            {
                item["reason_code"]
                for item in failures
                if isinstance(item, dict) and isinstance(item.get("reason_code"), str)
            }
        )
        if reason_codes:
            parts.append(f"reason_code={','.join(reason_codes)}")
    return ":".join(parts)


def _canonical_extraction_progress(
    plan: ExtractionPlan,
    *,
    extraction: ProductionExtractionV1 | None = None,
    model_calls: int = 0,
    failed_source_id: str | None = None,
    failure_code: str | None = None,
) -> dict[str, Any]:
    """Publish the canonical per-source verdict the desk and resume planner read.

    The corpus is the authority on which sources the stage owned: every planned
    source and every omitted source stays visible, with the status the
    canonical execution recorded for it.
    """

    produced = (
        {source.source_document_id: source for source in extraction.sources}
        if extraction is not None
        else {}
    )
    failed_urls = {
        omission.canonical_url
        for omission in (extraction.omitted_sources if extraction is not None else ())
        if omission.reason is ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED
    }
    failures_by_url = {
        omission.canonical_url: omission
        for omission in (extraction.omitted_sources if extraction is not None else ())
        if omission.reason is ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED
    }
    covered_source_urls = (
        {source.canonical_url for source in extraction.sources} if extraction is not None else set()
    )
    coverage_sources = tuple(
        source for source in plan.sources if source.canonical_url in covered_source_urls
    )
    sources: list[dict[str, Any]] = []
    for planned in plan.sources:
        source = produced.get(planned.source_document_id)
        if source is not None:
            status = (
                "succeeded"
                if source.reuse_state is ExtractionReuseState.FRESH
                else "reused"
                if source.reuse_state is ExtractionReuseState.CONTENT_DUPLICATE
                else "cached"
            )
        elif (
            planned.canonical_url in failed_urls
            or str(planned.source_document_id) == failed_source_id
        ):
            status = "failed"
        else:
            status = "pending"
        entry: dict[str, Any] = {
            "source_id": str(planned.source_document_id),
            "title": planned.title,
            "canonical_url": planned.canonical_url,
            "tier": planned.tier.value,
            "profile": planned.profile.value,
            "editorial_role": planned.editorial_role.value,
            "profile_reason_code": planned.profile_reason_code.value,
            "status": status,
            "reuse_state": source.reuse_state.value if source is not None else None,
            "ioc_count": len(source.indicators) if source is not None else 0,
            "rule_count": len(source.rules) if source is not None else 0,
            "scope": (
                {
                    "kind": planned.scope.kind.value,
                    "case_id": planned.scope.case_id,
                    "kept_sections": planned.scope.kept_sections,
                    "total_sections": planned.scope.total_sections,
                    "kept_chars": planned.scope.kept_chars,
                    "total_chars": planned.scope.total_chars,
                }
                if planned.scope is not None
                else None
            ),
            "chunks_done": 0,
            "chunks_total": None,
            "chunks_total_is_estimate": False,
        }
        failure = failures_by_url.get(planned.canonical_url)
        failed_source = str(planned.source_document_id) == failed_source_id
        if failure is not None or failed_source:
            criticality, criticality_reason = production_source_criticality(
                planned, sources=coverage_sources
            )
            if failure is not None or failure_code is not None:
                entry["failure_code"] = failure.error_code if failure is not None else failure_code
            entry.update(
                {
                    "source_criticality": criticality.value,
                    "criticality_reason": criticality_reason.value,
                    "criticality_policy_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
                }
            )
        sources.append(entry)
    for omitted in plan.omitted_sources:
        sources.append(
            {
                "source_id": omitted.canonical_url,
                "title": None,
                "canonical_url": omitted.canonical_url,
                "tier": omitted.tier.value,
                "profile": None,
                "status": "omitted",
                "reuse_state": None,
                "ioc_count": 0,
                "rule_count": 0,
                "scope": None,
                "chunks_done": 0,
                "chunks_total": 0,
                "chunks_total_is_estimate": False,
            }
        )
    rules = [rule for source in produced.values() for rule in source.rules]
    indicators = [item for source in produced.values() for item in source.indicators]
    completed = [
        entry for entry in sources if entry["status"] in EXTRACTION_PROGRESS_COMPLETED_STATUSES
    ]

    def profile_count(entries: list[dict[str, Any]], profile: ExtractionProfile) -> int:
        return sum(entry["profile"] == profile.value for entry in entries)

    return {
        "total_sources": len(sources),
        "completed_sources": len(completed),
        "full_total": profile_count(sources, ExtractionProfile.FULL),
        "full_completed": profile_count(completed, ExtractionProfile.FULL),
        "ioc_rules_total": profile_count(sources, ExtractionProfile.IOC_RULES),
        "ioc_rules_completed": profile_count(completed, ExtractionProfile.IOC_RULES),
        "cache_hits": sum(entry["status"] in {"cached", "reused"} for entry in sources),
        "model_calls": model_calls,
        "skipped_sources": sum(entry["status"] in {"omitted", "failed"} for entry in sources),
        "confirmed_iocs": sum(
            item.indicator_status is ExtractionIndicatorStatus.CONFIRMED_IOC for item in indicators
        ),
        "contextual_iocs": sum(
            item.indicator_status
            in {
                ExtractionIndicatorStatus.CONTEXTUAL,
                ExtractionIndicatorStatus.UNVERIFIED_CONTEXTUAL,
            }
            for item in indicators
        ),
        "rules_total": len(rules),
        **{
            f"{rule_type.value}_rules": sum(rule.rule_type is rule_type for rule in rules)
            for rule_type in DetectionRuleType
        },
        "sources": sources,
        "profile_policy_version": plan.profile_policy_version,
        "references_corpus_hash": plan.references_corpus_hash,
        "source_criticality_policy_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    }


def _source_loss_diagnostics(
    plan: ExtractionPlan,
    extraction: ProductionExtractionV1,
) -> list[dict[str, Any]]:
    """Join durable Q2 failure codes to their planned source criticality."""
    planned_by_url = {source.canonical_url: source for source in plan.sources}
    covered_source_urls = {source.canonical_url for source in extraction.sources}
    coverage_sources = tuple(
        source for source in plan.sources if source.canonical_url in covered_source_urls
    )
    diagnostics: list[dict[str, Any]] = []
    for omission in extraction.omitted_sources:
        if (
            omission.reason is not ProductionExtractionOmissionReason.SOURCE_EXTRACTION_FAILED
            or omission.error_code is None
        ):
            continue
        planned = planned_by_url.get(omission.canonical_url)
        if planned is None:
            criticality = ProductionSourceCriticality.CRITICAL
            criticality_reason = (
                ProductionSourceCriticalityReason.CORE_TIER
                if omission.tier.value == "core"
                else ProductionSourceCriticalityReason.COVERAGE_UNKNOWN
            )
            source_id = None
            title = None
            role = None
            editorial_role = None
        else:
            criticality, criticality_reason = production_source_criticality(
                planned, sources=coverage_sources
            )
            source_id = str(planned.source_document_id)
            title = planned.title
            role = planned.role.value
            editorial_role = planned.editorial_role.value
        diagnostics.append(
            {
                "source_id": source_id,
                "source_title": title,
                "source_url": omission.canonical_url,
                "failure_code": omission.error_code,
                "extraction_warnings": [
                    warning
                    for warning in extraction.warnings
                    if omission.canonical_url in warning or warning.startswith("q2_parse_error:")
                ],
                "tier": omission.tier.value,
                "role": role,
                "editorial_role": editorial_role,
                "source_criticality": criticality.value,
                "criticality_reason": criticality_reason.value,
                "criticality_policy_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
            }
        )
    return diagnostics


def _merge_live_extraction_progress(canonical: dict[str, Any], live: dict[str, Any]) -> None:
    """Carry call counters and partial source progress into the final snapshot."""
    live_sources = {
        source.get("source_id"): source
        for source in live.get("sources", [])
        if isinstance(source, dict)
    }
    for source in canonical.get("sources", []):
        previous = live_sources.get(source.get("source_id"))
        if previous is None:
            continue
        for key in ("scope", "chunks_done", "chunks_total", "chunks_total_is_estimate"):
            if key in previous:
                source[key] = previous[key]
        if source.get("status") == "pending" and previous.get("status") != "pending":
            source["status"] = "cached" if previous["status"] == "reused" else previous["status"]
    completed = [
        source
        for source in canonical.get("sources", [])
        if source.get("status") in {"cached", "reused", "succeeded"}
    ]
    canonical["completed_sources"] = len(completed)
    canonical["full_completed"] = sum(
        source.get("profile") == ExtractionProfile.FULL.value for source in completed
    )
    canonical["ioc_rules_completed"] = sum(
        source.get("profile") == ExtractionProfile.IOC_RULES.value for source in completed
    )
    canonical["cache_hits"] = sum(
        source.get("status") in {"cached", "reused"} for source in canonical.get("sources", [])
    )
    canonical["skipped_sources"] = sum(
        source.get("status") in {"omitted", "failed"} for source in canonical.get("sources", [])
    )
    for key in (
        "stage_started_at",
        "last_call_at",
        "last_call_duration_ms",
        "current_model_run_id",
        "current_model_call_started_at",
        "current_source_id",
        "current_chunk_index",
    ):
        canonical[key] = live.get(key)
    canonical["model_calls"] = live.get("model_calls", canonical.get("model_calls", 0))


def _should_persist_live_extraction_progress(
    event: ExtractionProgressEvent, *, elapsed_seconds: float
) -> bool:
    """Keep progress-only updates at 2s while always recording call boundaries."""
    if event.event in {"call_started", "call_finished"}:
        return True
    if event.status in {"succeeded", "failed", "reused", "omitted"}:
        return True
    return elapsed_seconds >= 2.0


def _repair_evidence(
    run: ProductionRun, rejections: Sequence[ExtractionRejection]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Turn evidence-gate rejections into the inert Repair Desk evidence.

    Returns the complete repair entries (stored in the evidence pack blob) and
    the bounded diagnostics kept in the artifact metadata.
    """

    entries: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    for item in rejections:
        rejection = item.rejection
        value_sha256 = hashlib.sha256(rejection.value.encode("utf-8")).hexdigest()
        identity = {
            "source_id": str(item.source.source_document_id),
            "source_url": item.source.canonical_url,
            "batch_id": None,
            "model_run_id": str(item.model_run_id) if item.model_run_id is not None else None,
            "proposal_index": rejection.proposal_index,
            "proposal_kind": rejection.proposal_kind,
            "artifact_type": rejection.artifact_type,
            "reason_code": rejection.reason_code,
        }
        entries.append(
            {
                "repair_key": repair_key_for_rejection(
                    edition_id=run.edition_id,
                    subject_id=run.subject_id,
                    kind=(
                        ProductionRepairIssueKind.REJECTED_RULE
                        if rejection.proposal_kind == "rule"
                        else ProductionRepairIssueKind.REJECTED_INDICATOR
                    ),
                    source_url=item.source.canonical_url,
                    artifact_type=rejection.artifact_type,
                    value=rejection.value,
                ),
                "source_title": item.source.title,
                **identity,
                "value": rejection.value,
                "value_sha256": value_sha256,
            }
        )
        diagnostics.append({**identity, "value": rejection.value[:512], "value_hash": value_sha256})
    return entries, diagnostics


@dataclass(frozen=True, slots=True)
class _ReferenceCollectionOutcome:
    """What the supplementary collection pass added or failed to add."""

    new_sources: int = 0
    warnings: tuple[str, ...] = ()
    failures: tuple[dict[str, Any], ...] = ()


def _reference_corpus_result(
    *,
    corpus: ProductionReferenceCorpusV1,
    artifact: ProductionArtifact,
    warnings: Sequence[str],
    new_sources: int,
    research_model_run_id: UUID | None,
    rebuilt: bool = False,
) -> dict[str, Any]:
    """One deterministic stage result shape for a first run and a rebuild."""
    result: dict[str, Any] = {
        "stage": "references",
        "artifact_id": str(artifact.id),
        **production_reference_corpus_metadata(corpus),
        "sources_count": len(corpus.sources),
        "new_sources": new_sources,
        "warnings": list(warnings),
        "research_model_run_id": (
            str(research_model_run_id) if research_model_run_id is not None else None
        ),
        "rebuilt": rebuilt,
    }
    if has_usable_core_source(corpus):
        result["status"] = "success"
    else:
        result.update(
            {
                "status": "needs_review",
                "error_code": "references_no_usable_core_source",
                "error": "No core source of this run is archived and extractable",
            }
        )
    return result


class ProductionWorkflowOrchestrator:
    """Orchestrates the single article publication workflow."""

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        model_gateway: ModelGateway | None = None,
        collection_service: SubjectCollectionService | None = None,
        artifact_store: ProductionArtifactStore | None = None,
        diagnostics: DiagnosticsLog | None = None,
        seed_enrichment: VirusTotalSeedEnrichmentService | None = None,
        pacing: ProductionPacingPolicy | None = None,
        media_asset_store: MediaAssetStore | None = None,
        diagram_compiler: DiagramCompiler | None = None,
        chart_compiler: AnalyticChartCompiler | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._model_gateway = model_gateway
        self._repair_payloads = ProductionRepairPayloadResolver(self._model_gateway)
        self._collection_service = collection_service
        self._artifact_store = artifact_store
        self._diagnostics = diagnostics or DiagnosticsLog(None)
        self._correlation_id = "-"
        self._active_generation: int | None = None
        production_uow_factory = cast(Any, uow_factory)
        self._references = ReferenceResearchService(production_uow_factory, artifact_store)
        self._extraction = ExtractionService(production_uow_factory, artifact_store)
        # The EXTRACTION stage asks the gateway for one structured capability
        # and reads the exact archived documents; without both it fails
        # explicitly.
        self._canonical_extraction: ProductionExtractionService | None = (
            ProductionExtractionService(
                uow_factory=production_uow_factory,
                model_gateway=self._model_gateway,
                artifact_store=artifact_store,
            )
            if self._model_gateway is not None and artifact_store is not None
            else None
        )
        self._synthesis = SynthesisService(production_uow_factory, artifact_store)
        self._artifact_reuse = ProductionArtifactReuseService(
            production_uow_factory, artifact_store, self._diagnostics
        )
        self._relevance_projection = (
            ProductionRelevanceProjectionService(
                production_uow_factory,
                artifact_store,
                model_gateway=self._model_gateway,
                model_enabled=get_settings().production_relevance_classifier_enabled,
                artifact_reuse=self._artifact_reuse,
            )
            if artifact_store is not None
            else None
        )
        self._editorial_enrichment = EditorialEnrichmentService(
            production_uow_factory, artifact_store
        )
        # The canonical SYNTHESIS stage consumes only the frozen snapshot and
        # the current canonical EXTRACTION artifact. Without a gateway and a
        # store it fails explicitly instead of falling back to the legacy path.
        self._canonical_synthesis: ProductionSynthesisService | None = (
            ProductionSynthesisService(
                uow_factory=production_uow_factory,
                artifact_store=artifact_store,
                model_gateway=self._model_gateway,
                synthesis_service=self._synthesis,
                artifact_reuse=self._artifact_reuse,
            )
            if self._model_gateway is not None and artifact_store is not None
            else None
        )
        # EDITORIAL_ENRICHMENT owns its evidence pack, access-policy checks,
        # structured model call, canonical validation and reuse. The workflow
        # only resolves the two upstream artifact identities and maps status.
        self._canonical_editorial_enrichment: ProductionEditorialEnrichmentService | None = (
            ProductionEditorialEnrichmentService(
                uow_factory=production_uow_factory,
                artifact_store=artifact_store,
                model_gateway=self._model_gateway,
                editorial_enrichment_service=self._editorial_enrichment,
                artifact_reuse=self._artifact_reuse,
                media_asset_store=media_asset_store,
                diagram_compiler=diagram_compiler,
                chart_compiler=chart_compiler,
                source_media_archiver=(
                    getattr(collection_service, "source_media_archiver", None)
                    if collection_service is not None
                    else None
                ),
                resource_search_enabled=get_settings().production_editorial_resource_search_enabled,
                source_media_archive_enabled=(
                    get_settings().production_source_media_archive_enabled
                ),
            )
            if self._model_gateway is not None and artifact_store is not None
            else None
        )
        self._seed_enrichment = seed_enrichment
        self._media_asset_store = media_asset_store
        self._diagram_compiler = diagram_compiler
        self._pacing = pacing or ProductionPacingPolicy.zero()
        self._settings = get_settings()

    async def _check_cancellation(self, run_id: UUID, context: JobExecutionContext | None) -> None:
        """Fence both the job cancellation flag and the persistent run state."""
        if context is not None:
            await context.check_cancelled()
        uow_factory = getattr(self, "_uow_factory", None)
        if uow_factory is None:
            return
        async with uow_factory() as uow:
            runs = getattr(uow, "production_runs", None)
            if runs is None:
                return
            run = await runs.get(run_id)
        if run is not None and (
            run.status is ProductionRunStatus.CANCELLED
            or (
                self._active_generation is not None
                and run.pipeline_generation != self._active_generation
            )
        ):
            raise JobCancelledError

    async def _routing_decision(self, run: ProductionRun) -> ProductionRoutingDecisionV1 | None:
        """Return the route currently adopted by this run, if available."""
        if run.routing_decision_id is None:
            return None
        async with self._uow_factory() as uow:
            repository: ProductionRoutingDecisionRepository | None = getattr(
                uow, "production_routing_decisions", None
            )
            if repository is None:
                return None
            return await repository.get(run.routing_decision_id)

    @staticmethod
    def _has_source_loss_diagnostics(artifact: ProductionArtifact) -> bool:
        """Whether route recomputation would need the REFERENCES repair context."""
        metadata = getattr(artifact, "metadata", {})
        if not isinstance(metadata, dict):
            return True
        verification = metadata.get("deterministic_verification", {})
        if not isinstance(verification, dict):
            return True
        diagnostics = verification.get("source_loss_diagnostics", [])
        return not isinstance(diagnostics, list) or bool(diagnostics)

    async def _ensure_current_routing_decision(
        self, run: ProductionRun
    ) -> ProductionRoutingDecisionV1 | None:
        """Adopt the current deterministic policy before any route-dependent stage."""
        decision = await self._routing_decision(run)
        if (
            decision is not None
            and decision.pipeline_generation == run.pipeline_generation
            and decision.policy_version == ROUTING_POLICY_VERSION
        ):
            if decision.production_run_id != run.id:
                return None
            if decision.status is RoutingStatus.DECIDED and decision.critical_source_diagnostics:
                if self._artifact_store is None:
                    return None
                async with self._uow_factory() as uow:
                    extraction_artifact = await uow.production_artifacts.get_current(
                        run.id, ProductionArtifactStage.EXTRACTION.value
                    )
                    relevance_artifact = await uow.production_artifacts.get_current(
                        run.id, ProductionArtifactStage.RELEVANCE_PROJECTION.value
                    )
                    if not await source_loss_route_matches_current_inputs(
                        uow=uow,
                        artifact_store=self._artifact_store,
                        run=run,
                        decision=decision,
                        extraction_artifact=extraction_artifact,
                        relevance_artifact=relevance_artifact,
                    ):
                        return None
            return decision
        if self._artifact_store is None:
            return decision
        async with self._uow_factory() as uow:
            latest = await uow.production_runs.get(run.id)
        if latest is None or latest.status is ProductionRunStatus.CANCELLED:
            raise JobCancelledError
        previous_hash = decision.decision_hash if decision is not None else None
        previous_kind = decision.publication_kind if decision is not None else None
        decision = await decide_and_adopt_production_routing(
            uow_factory=cast(Any, self._uow_factory),
            artifact_store=self._artifact_store,
            production_run_id=latest.id,
            expected_version=latest.version,
        )
        if previous_hash is not None and decision.decision_hash != previous_hash:
            dependent_stages = {ProductionArtifactStage.PUBLICATION.value}
            if decision.publication_kind is not previous_kind:
                dependent_stages.add(ProductionArtifactStage.SYNTHESIS.value)
                if (
                    decision.publication_kind is PublicationKind.ARTICLE
                    or previous_kind is PublicationKind.ARTICLE
                ):
                    dependent_stages.add(ProductionArtifactStage.EDITORIAL_ENRICHMENT.value)
            async with self._uow_factory() as uow:
                artifacts = getattr(uow, "production_artifacts", None)
                if artifacts is not None:
                    await artifacts.mark_stages_stale(run.id, dependent_stages)
                    await uow.commit()
        return decision

    async def _mark_route_review(
        self,
        decision: ProductionRoutingDecisionV1,
        *,
        stage: ProductionStage = ProductionStage.RELEVANCE_PROJECTION,
    ) -> dict[str, Any]:
        """Map an undecidable route to a durable, explicit review result."""
        return {
            "stage": stage.value,
            "status": "needs_review",
            "error_code": PRODUCTION_ROUTING_REVIEW_ERROR_CODE,
            "error": "La décision de format de publication requiert une revue.",
            "details": {
                "routing_decision_id": str(decision.decision_id),
                "routing_decision_hash": decision.decision_hash,
                "routing_policy_version": decision.policy_version,
                "reason_code": decision.reason_code.value,
                "routing_status": decision.status.value,
            },
        }

    async def _persist_extraction_progress(
        self,
        run_id: UUID,
        progress: dict[str, Any],
    ) -> None:
        """Write one compact progress snapshot in its own short transaction."""
        async with self._uow_factory() as uow:
            runs = getattr(uow, "production_runs", None)
            if runs is None:
                return
            get_for_update = getattr(runs, "get_for_update", None)
            get_run = get_for_update or getattr(runs, "get", None)
            if get_run is None:
                return
            persisted = await get_run(run_id)
            if persisted is None:
                return
            if (
                self._active_generation is not None
                and persisted.pipeline_generation != self._active_generation
            ):
                return
            persisted.set_extraction_progress(progress)
            save = getattr(runs, "save", None)
            if save is not None:
                await save(persisted)
            commit = getattr(uow, "commit", None)
            if commit is not None:
                await commit()

    async def execute_stage(
        self,
        run_id: UUID,
        expected_stage: ProductionStage,
        context: JobExecutionContext | None = None,
        correlation_id: str = "-",
    ) -> dict[str, Any]:
        """Idempotent: if stage is already complete, returns cached result."""
        self._correlation_id = correlation_id

        # Read the run without locking it. A stage spans a full model
        # round-trip; holding `FOR UPDATE` on the run for that long deadlocks
        # the stage against itself as soon as it opens its own unit of work,
        # and blocks the batch besides. State transitions take their own short
        # lock, in the job handler.
        async with self._uow_factory() as uow:
            run = await uow.production_runs.get(run_id)
            snapshot = (
                await uow.production_input_snapshots.get_by_run(run.id) if run is not None else None
            )
        if not run:
            raise ValueError(f"Production run {run_id} not found")
        self._active_generation = run.pipeline_generation
        if snapshot is None:
            raise RuntimeError("production_input_snapshot_missing")

        await self._check_cancellation(run.id, context)

        if run.current_stage != expected_stage:
            raise ValueError(
                f"Run on stage {run.current_stage.value}, expected {expected_stage.value}"
            )

        try:
            if expected_stage == ProductionStage.SOURCES:
                result = await self._execute_sources_stage(run, context, snapshot)
            elif expected_stage == ProductionStage.REFERENCES:
                result = await self._execute_references_stage(run, context, snapshot)
            elif expected_stage == ProductionStage.EXTRACTION:
                result = await self._execute_extraction_stage(run, context, snapshot)
            elif expected_stage == ProductionStage.RELEVANCE_PROJECTION:
                result = await self._execute_relevance_projection_stage(run, context, snapshot)
            elif expected_stage == ProductionStage.SYNTHESIS:
                result = await self._execute_synthesis_stage(run, context, snapshot)
            elif expected_stage == ProductionStage.EDITORIAL_ENRICHMENT:
                result = await self._execute_editorial_enrichment_stage(run, context, snapshot)
            elif expected_stage == ProductionStage.ASSEMBLY:
                result = await self._execute_assembly_stage(run, context, snapshot)
            else:
                raise ValueError(f"Unknown stage: {expected_stage.value}")
        except ProductionReuseStorageUnavailableError as exc:
            result = self._handle_stage_exception(run, expected_stage.value, exc)

        await self._check_cancellation(run.id, context)

        self._diagnostics.record_stage_outcome(
            run_id=run.id,
            subject_id=run.subject_id,
            stage=expected_stage.value,
            correlation_id=correlation_id,
            result=result,
        )
        return result

    def _handle_stage_exception(
        self, run: ProductionRun, stage: str, exc: Exception
    ) -> dict[str, Any]:
        """Preserves the original exception's traceback in diagnostics before
        converting it to a safe error result for the caller."""
        self._diagnostics.record_failure(
            event="stage.exception",
            run_id=run.id,
            subject_id=run.subject_id,
            stage=stage,
            correlation_id=self._correlation_id,
            error=exc,
        )
        return _transient_or_terminal(stage, exc)

    async def _reuse_artifact(
        self,
        run: ProductionRun,
        stage: str,
        input_hash: str,
    ) -> dict[str, Any] | None:
        artifact_stage = ProductionArtifactStage(stage)
        result = await self._artifact_reuse.find_or_reuse(
            run=run,
            stage=artifact_stage,
            input_hash=input_hash,
            allow_cross_run=cross_run_reuse_allowed(run, artifact_stage),
        )
        if result is None:
            return None
        return {
            "stage": stage,
            "status": "reused" if result.reused else "cached",
            "artifact_id": str(result.artifact.id),
            "reused": result.reused,
            "reused_from_artifact_id": (
                str(result.artifact.reused_from_artifact_id)
                if result.artifact.reused_from_artifact_id is not None
                else None
            ),
        }

    async def _collect_reference_proposals(
        self,
        run: ProductionRun,
        proposals: Sequence[ProductionReferenceProposal],
        context: JobExecutionContext | None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> _ReferenceCollectionOutcome:
        """Attach, collect and archive the supplementary URLs Q1 proposed.

        Collection is additive: a failed download never removes a source from
        the corpus and never fails the stage on its own. A URL already attached
        to the subject is reused, never re-downloaded.
        """
        warnings: list[str] = []
        supplemental_failures: list[dict[str, Any]] = []
        new_sources = 0

        if self._collection_service is not None and proposals:
            supplemental = [
                SupplementalSource(
                    url=proposal.canonical_url,
                    title=proposal.title,
                    publisher=proposal.publisher,
                    published_at=proposal.published_at,
                    role=proposal.role,
                )
                for proposal in proposals
            ]
            proposed_urls = {proposal.canonical_url for proposal in proposals}
            try:
                await self._check_cancellation(run.id, context)
                added = await self._collection_service.add_supplemental_sources(
                    run.subject_id, supplemental
                )
                new_sources = len(added)
                if context is not None:
                    for collection in await self._collection_service.list_sources(run.subject_id):
                        if (
                            collection.canonical_url not in proposed_urls
                            or collection.state.value in _ARCHIVED_STATES
                        ):
                            continue
                        collection_state = getattr(collection.state, "value", collection.state)
                        retry_attempted = False
                        try:
                            await self._check_cancellation(run.id, context)
                            if (
                                collection_state == CollectionState.FAILED_RETRYABLE.value
                                and callable(
                                    getattr(self._collection_service, "prepare_retry", None)
                                )
                            ):
                                # One targeted retry is allowed for a retryable
                                # supplemental collection. Blocked and terminal
                                # states never enter this branch.
                                await self._collection_service.prepare_retry(collection.id)
                                retry_attempted = True
                                await self._check_cancellation(run.id, context)
                            await self._collection_service.collect_subject(
                                run.subject_id,
                                context.job_id,
                                context,
                                collection_id=collection.id,
                                snapshot=snapshot,
                            )
                        except JobCancelledError:
                            raise
                        except Exception as exc:
                            warnings.append(
                                _supplemental_failure_warning(
                                    exc,
                                    canonical_url=collection.canonical_url,
                                )
                            )
                            persisted_collection = next(
                                (
                                    source
                                    for source in await self._collection_service.list_sources(
                                        run.subject_id
                                    )
                                    if source.id == collection.id
                                ),
                                None,
                            )
                            failure_fields = _supplemental_failure_fields(
                                exc,
                                canonical_url=collection.canonical_url,
                                collection_state=str(collection_state),
                                retry_attempted=retry_attempted,
                            )
                            failure_fields.update(
                                _durable_collection_fields(
                                    persisted_collection, state_before_attempt=collection_state
                                )
                            )
                            supplemental_failures.append(failure_fields)
                            diagnostics = getattr(self, "_diagnostics", None)
                            if diagnostics is not None:
                                diagnostics.record(
                                    event="q1.supplemental_collection_failed",
                                    run_id=run.id,
                                    subject_id=run.subject_id,
                                    stage="references",
                                    pipeline_generation=run.pipeline_generation,
                                    correlation_id=getattr(self, "_correlation_id", None),
                                    **failure_fields,
                                )
            except JobCancelledError:
                raise
            except Exception as exc:
                warnings.append(_supplemental_failure_warning(exc))
                failure_fields = _supplemental_failure_fields(exc)
                supplemental_failures.append(failure_fields)
                diagnostics = getattr(self, "_diagnostics", None)
                if diagnostics is not None:
                    diagnostics.record(
                        event="q1.supplemental_collection_failed",
                        run_id=run.id,
                        subject_id=run.subject_id,
                        stage="references",
                        pipeline_generation=run.pipeline_generation,
                        correlation_id=getattr(self, "_correlation_id", None),
                        **failure_fields,
                    )

        return _ReferenceCollectionOutcome(
            new_sources=new_sources,
            warnings=tuple(warnings),
            failures=tuple(supplemental_failures),
        )

    def _log_parse(self, run: ProductionRun, stage: str, result: ParseResult[Any]) -> None:
        self._diagnostics.record_parse(
            run_id=run.id,
            subject_id=run.subject_id,
            stage=stage,
            correlation_id=self._correlation_id,
            usable=result.usable,
            warnings=result.warnings,
            errors=result.errors,
            repair_actions=result.repair_actions,
            dropped_blocks=result.dropped_blocks,
        )

    async def _subject_context(
        self,
        uow: UnitOfWork,
        subject_id: UUID,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> tuple[str, str]:
        """Canonical subject title and discovery context from the frozen snapshot."""
        if snapshot is None:
            raise ValueError("production_input_snapshot_missing")
        if snapshot.subject_id != subject_id:
            raise ValueError("production_input_snapshot_subject_mismatch")
        return snapshot.subject_title, snapshot.discovery_summary

    async def _execute_sources_stage(
        self,
        run: ProductionRun,
        context: JobExecutionContext | None = None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> dict[str, Any]:
        """No LLM. Pulls publications retained at discovery, dedupes by canonical
        URL, downloads and archives them into the subject workspace."""
        if self._collection_service is None:
            return {
                "stage": "sources",
                "status": "error",
                "error": "SubjectCollectionService not configured",
            }
        if context is None:
            return {
                "stage": "sources",
                "status": "error",
                "error": "Job context required for source collection",
            }

        await self._check_cancellation(run.id, context)
        try:
            await self._collection_service.collect_subject(
                run.subject_id,
                context.job_id,
                context,
                snapshot=snapshot,
            )
            sources = await self._collection_service.list_sources(run.subject_id)
            if snapshot is not None:
                snapshot_urls = {source.canonical_url for source in snapshot.core_sources}
                sources = [source for source in sources if source.canonical_url in snapshot_urls]
        except JobCancelledError:
            raise
        except Exception as e:
            details = getattr(e, "details", None)
            # Le job dispatcher n'accorde ses trois tentatives qu'à un
            # `transient_error`. Un échec de collecte dont au moins une source
            # est elle-même retryable doit rester retryable, sinon le sujet
            # meurt sur un aléa réseau.
            retryable = bool(
                isinstance(details, dict) and int(details.get("failed_retryable", 0) or 0) > 0
            )
            return {
                "stage": "sources",
                "status": "transient_error" if retryable else "error",
                "error_code": str(getattr(e, "code", "") or "sources_error"),
                "error": str(e),
                "details": details,
            }

        archived = sum(1 for source in sources if source.state in _ARCHIVED_STATES)
        await self._check_cancellation(run.id, context)
        if archived == 0:
            return {
                "stage": "sources",
                "status": "error",
                "error": "No source could be archived for this subject",
            }

        return {
            "stage": "sources",
            "status": "success",
            "sources_count": len(sources),
            "archived": archived,
        }

    async def _execute_references_stage(
        self,
        run: ProductionRun,
        context: JobExecutionContext | None = None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> dict[str, Any]:
        """Q1: one stateless web-research call, then an additive corpus.

        The corpus is the canonical REFERENCES state: every snapshot core plus
        the supplementary publications the model proposed, each with its exact
        collection observation. A rebuild of the same run re-materializes from
        the RAW already held, so a manual archive never calls the model again.
        """
        await self._check_cancellation(run.id, context)
        if snapshot is None:
            return {
                "stage": "references",
                "status": "error",
                "error": "production_input_snapshot_missing",
            }
        async with self._uow_factory() as uow:
            research_date = run.research_date or datetime.now(UTC).date()
            ctx = await build_subject_production_context(
                uow,
                run.subject_id,
                snapshot=snapshot,
                relevant_source_urls=None,
            )
            subject_title = ctx.subject_title

            input_hash = _references_input_hash(snapshot=snapshot, research_date=research_date)
            current = await uow.production_artifacts.get_current(run.id, "references")

        # A rebuild of this run re-materializes the corpus from the RAW it
        # already holds and the collection state observed right now.  This is
        # what lets an analyst archive a proposed source by hand and get a new
        # corpus version without a second model call.
        if (
            current is not None
            and current.status is ProductionArtifactStatus.VERIFIED
            and current.input_hash == input_hash
        ):
            rebuilt = await self._rematerialize_references_artifact(
                run=run, snapshot=snapshot, current=current
            )
            if rebuilt is not None:
                return rebuilt

        # Cross-run reuse happens before any submission: an identical
        # functional identity must never cost another web research.
        reused = await self._reuse_artifact(run, "references", input_hash)
        if reused is not None:
            return reused

        if self._model_gateway is None:
            return {
                "stage": "references",
                "status": "error",
                "error": "ModelGateway not configured",
            }

        # The diffusion policy, not a hardcoded flag, decides whether this
        # subject may be sent to an external model.
        if not ctx.external_llm_allowed:
            return {
                "stage": "references",
                "status": "needs_review",
                "error_code": "external_llm_blocked",
                "error": "Diffusion policy forbids sending this subject to an external model",
            }

        prompt = ProductionPromptTemplates.get_references_prompt(
            subject_title=subject_title,
            subject_description=ctx.subject_description,
            actor_info=ctx.actor_info,
            technical_summary=ctx.technical_summary,
            research_date=research_date.isoformat(),
            period_start=ctx.period_start,
            period_end=ctx.period_end,
            core_sources_text=ctx.core_sources_text,
            supporting_sources_text=ctx.supporting_sources_text,
        )
        # Stateless research: no conversation, exact retry identity.  The
        # gateway owns provider selection, background resume, reconciliation
        # and the refusal to replay an unsafe submission.
        model_run_id = production_references_model_run_id(run.id, input_hash)
        request = ModelRequest(
            text=prompt,
            prompt_template_id=REFERENCES_PROMPT_TEMPLATE_ID,
            prompt_template_version=REFERENCES_PROMPT_VERSION,
            evidence_pack_hash=hashlib.sha256(prompt.encode()).hexdigest(),
            external_llm_allowed=ctx.external_llm_allowed,
            routing_hint=ModelRoutingHint.WEB_RESEARCH,
            sensitivity=ctx.effective_tlp.value,
            web_search=True,
            conversation=None,
            run_id=model_run_id,
            metadata={
                "subject_id": str(run.subject_id),
                "references_input_hash": input_hash,
                "production_input_snapshot_hash": snapshot.input_hash,
                "research_date": research_date.isoformat(),
                "parser_version": PRODUCTION_REFERENCE_PARSER_VERSION,
                "corpus_schema_version": PRODUCTION_REFERENCE_CORPUS_SCHEMA_VERSION,
                "routing_policy_version": REFERENCES_ROUTING_POLICY_VERSION,
            },
            parameters={
                "references_input_hash": input_hash,
                "prompt_version": REFERENCES_PROMPT_VERSION,
                "parser_version": PRODUCTION_REFERENCE_PARSER_VERSION,
                "corpus_schema_version": PRODUCTION_REFERENCE_CORPUS_SCHEMA_VERSION,
                "routing_policy_version": REFERENCES_ROUTING_POLICY_VERSION,
            },
        )
        try:
            execution = await self._model_gateway.research(request)
        except JobCancelledError:
            raise
        except Exception as e:
            await self._check_cancellation(run.id, context)
            return self._handle_stage_exception(run, "references", e)

        raw = execution.output_text or ""
        research_model_run_id = getattr(execution.run, "id", None)
        if not raw:
            return {
                "stage": "references",
                "status": "needs_review",
                "error_code": "no_model_response",
                "error": "No response from model",
            }

        # The canonical parser reads SOURCE blocks only; the legacy
        # editorial-title/EVENT/UNCERTAINTIES sections of the RAW are ignored
        # here and re-projected later for the stages that still need them.
        parsed = parse_production_reference_proposals(raw, research_date)
        self._log_parse(run, "references", parsed)
        if parsed.errors:
            return {
                "stage": "references",
                "status": "needs_review",
                "error_code": parsed.errors[0],
                "error": "Reference reply is uninterpretable and has no usable source blocks.",
            }
        await self._check_cancellation(run.id, context)
        collection = await self._collect_reference_proposals(
            run, parsed.value or (), context, snapshot
        )
        corpus = await self._build_reference_corpus(
            run=run,
            snapshot=snapshot,
            research_date=research_date,
            proposals=parsed.value or (),
            warnings=[*parsed.warnings, *collection.warnings],
        )

        await self._check_cancellation(run.id, context)
        artifact, created = await self._references.store_references_result(
            run_id=run.id,
            subject_id=run.subject_id,
            input_hash=input_hash,
            raw_result=raw,
            corpus=corpus,
            model_run_id=research_model_run_id,
        )
        return _reference_corpus_result(
            corpus=corpus,
            artifact=artifact,
            warnings=corpus.warnings,
            new_sources=collection.new_sources,
            research_model_run_id=research_model_run_id,
            rebuilt=not created,
        )

    async def _rematerialize_references_artifact(
        self,
        *,
        run: ProductionRun,
        snapshot: ProductionInputSnapshot,
        current: ProductionArtifact,
    ) -> dict[str, Any] | None:
        """Rebuild this run's corpus from its RAW and the live collection state.

        Returns ``None`` when the stored canonical payload is not an AW-010
        corpus (a V4 import or another legacy artifact), so the caller falls
        back to the ordinary reuse path instead of upgrading it.
        """
        store = self._artifact_store
        if store is None or current.raw_blob_id is None or current.canonical_blob_id is None:
            return None
        try:
            payload = await store.read_json(current.canonical_blob_id)
        except ProductionReuseStorageUnavailableError:
            raise
        except (OSError, UnicodeError, ValueError):
            return None
        try:
            stored_corpus = production_reference_corpus_from_json(payload)
        except ValueError:
            # TODO AW-012/AW-013: a legacy imported artifact is reused as-is.
            return None

        raw = await store.read_text(current.raw_blob_id)
        parsed = parse_production_reference_proposals(raw, stored_corpus.research_date)
        self._log_parse(run, "references-rebuild", parsed)
        # No collection, no model call: the rebuild only observes what the
        # subject holds right now. Parser and collection warnings are those
        # of the previous corpus, so an unchanged corpus stays byte-identical.
        corpus = await self._build_reference_corpus(
            run=run,
            snapshot=snapshot,
            research_date=stored_corpus.research_date,
            proposals=parsed.value or (),
            warnings=stored_corpus.warnings,
            previous=stored_corpus,
        )
        artifact, created = await self._references.store_references_result(
            run_id=run.id,
            subject_id=run.subject_id,
            input_hash=current.input_hash,
            raw_result=raw,
            corpus=corpus,
            model_run_id=current.model_run_id,
        )
        if not created:
            # Same functional corpus: no artificial V+1.
            return {
                "stage": "references",
                "status": "cached",
                "artifact_id": str(artifact.id),
                "reused": False,
                "reused_from_artifact_id": None,
            }
        return _reference_corpus_result(
            corpus=corpus,
            artifact=artifact,
            warnings=corpus.warnings,
            new_sources=0,
            research_model_run_id=current.model_run_id,
            rebuilt=True,
        )

    async def _build_reference_corpus(
        self,
        *,
        run: ProductionRun,
        snapshot: ProductionInputSnapshot,
        research_date: date,
        proposals: Sequence[ProductionReferenceProposal],
        warnings: Sequence[str],
        previous: ProductionReferenceCorpusV1 | None = None,
    ) -> ProductionReferenceCorpusV1:
        """Assemble the canonical corpus: core sources then additive proposals."""
        urls = [source.canonical_url for source in snapshot.core_sources]
        urls.extend(proposal.canonical_url for proposal in proposals)
        if previous is not None:
            urls.extend(source.canonical_url for source in previous.sources)
        async with self._uow_factory() as uow:
            observations = await observe_reference_collections(uow, run.subject_id, urls)
        return build_production_reference_corpus(
            subject_id=run.subject_id,
            research_date=research_date,
            production_input_hash=snapshot.input_hash,
            core_sources=snapshot.core_sources,
            proposals=proposals,
            observations=observations,
            warnings=warnings,
            previous=previous,
        )

    async def _execute_extraction_stage(
        self,
        run: ProductionRun,
        context: JobExecutionContext | None = None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> dict[str, Any]:
        """Run the canonical, archive-backed EXTRACTION stage (AW-011).

        The stage consumes the frozen ``ProductionReferenceCorpusV1`` of
        REFERENCES, resolves every eligible source by its exact archived
        document, and never opens the network: acquiring and archiving sources
        belongs to SOURCES/REFERENCES.
        """

        await self._check_cancellation(run.id, context)
        service = self._canonical_extraction
        if service is None or self._artifact_store is None:
            return {
                "stage": "extraction",
                "status": "terminal_error",
                "error_code": "extraction_service_unavailable",
                "error": "Canonical extraction requires a ModelGateway and an artifact store",
            }

        try:
            plan = await service.plan(run=run, snapshot=snapshot)
        except ProductionExtractionControlError as control:
            # A control invariant failed: no silent recovery through the legacy
            # REFERENCES RAW, and no model call.
            return {
                "stage": "extraction",
                "status": "needs_review",
                "error_code": control.code,
                "error": str(control),
                "details": dict(control.details),
            }

        reused = await self._reuse_artifact(run, "extraction", plan.input_hash)
        if reused is not None:
            return reused

        stage_started_at = datetime.now(UTC)
        progress = _canonical_extraction_progress(plan)
        progress.update(
            {
                "stage_started_at": stage_started_at.isoformat(),
                "current_model_run_id": None,
                "current_model_call_started_at": None,
                "current_source_id": None,
                "current_chunk_index": None,
                "last_call_at": None,
                "last_call_duration_ms": None,
            }
        )
        progress_by_id = {source["source_id"]: source for source in progress["sources"]}
        last_persisted_at = time.monotonic()

        async def persist_best_effort(snapshot: dict[str, Any] | None = None) -> None:
            nonlocal last_persisted_at
            try:
                await self._persist_extraction_progress(run.id, snapshot or progress)
                last_persisted_at = time.monotonic()
            except Exception:
                # Progress is observability only and must not change the stage
                # result, cancellation fence, or retry classification.
                _LOGGER.exception("Could not persist extraction progress for run %s", run.id)

        def refresh_counts() -> None:
            completed = [
                source
                for source in progress["sources"]
                if source.get("status") in {*EXTRACTION_PROGRESS_COMPLETED_STATUSES, "reused"}
            ]
            progress["completed_sources"] = len(completed)
            progress["full_completed"] = sum(
                source.get("profile") == ExtractionProfile.FULL.value for source in completed
            )
            progress["ioc_rules_completed"] = sum(
                source.get("profile") == ExtractionProfile.IOC_RULES.value for source in completed
            )
            progress["cache_hits"] = sum(
                source.get("status") in {"cached", "reused"} for source in progress["sources"]
            )
            progress["skipped_sources"] = sum(
                source.get("status") in {"omitted", "failed"} for source in progress["sources"]
            )

        async def on_progress(event: ExtractionProgressEvent) -> None:
            for source_id in event.source_ids:
                source = progress_by_id.get(str(source_id))
                if source is None:
                    continue
                if event.status is not None:
                    source["status"] = event.status
                source["chunks_done"] = event.chunks_done
                source["chunks_total"] = event.chunks_total
                source["chunks_total_is_estimate"] = event.chunks_total_is_estimate
            progress["model_calls"] = event.model_calls
            progress["last_call_at"] = (
                event.last_call_at.isoformat() if event.last_call_at is not None else None
            )
            progress["last_call_duration_ms"] = event.last_call_duration_ms
            if event.event == "call_started":
                progress["current_model_run_id"] = (
                    str(event.current_model_run_id)
                    if event.current_model_run_id is not None
                    else None
                )
                progress["current_model_call_started_at"] = (
                    event.current_model_call_started_at.isoformat()
                    if event.current_model_call_started_at is not None
                    else None
                )
                progress["current_source_id"] = (
                    str(event.source_ids[0]) if event.source_ids else None
                )
                progress["current_chunk_index"] = event.current_chunk_index
            elif event.event == "call_finished":
                progress["current_model_run_id"] = None
                progress["current_model_call_started_at"] = None
                progress["current_source_id"] = None
                progress["current_chunk_index"] = None
            refresh_counts()
            if _should_persist_live_extraction_progress(
                event, elapsed_seconds=time.monotonic() - last_persisted_at
            ):
                await persist_best_effort()

        await persist_best_effort()

        calls = 0

        async def before_model_call() -> None:
            nonlocal calls
            await self._check_cancellation(run.id, context)
            if calls:
                await asyncio.sleep(self._pacing.model_delay_seconds())
            calls += 1

        try:
            execution = await service.execute(
                run=run,
                snapshot=snapshot,
                plan=plan,
                before_model_call=before_model_call,
                on_progress=on_progress,
            )
        except ModelGatewayError as exc:
            # Only a proven pre-submission failure is retryable; the retry
            # reuses the same deterministic ModelRun identities.
            progress["current_model_run_id"] = None
            progress["current_model_call_started_at"] = None
            progress["current_source_id"] = None
            progress["current_chunk_index"] = None
            await persist_best_effort()
            return self._handle_stage_exception(run, "extraction", exc)
        extraction = execution.extraction
        if not execution.succeeded or extraction is None:
            failed_source_id = execution.details.get("source_document_id")
            final_progress = _canonical_extraction_progress(
                plan,
                model_calls=execution.model_calls,
                failed_source_id=(failed_source_id if isinstance(failed_source_id, str) else None),
                failure_code=execution.error_code,
            )
            source_loss_diagnostics = [
                entry
                for entry in final_progress["sources"]
                if isinstance(entry, dict)
                and entry.get("status") == "failed"
                and entry.get("source_criticality") is not None
            ]
            final_progress["source_loss_diagnostics"] = source_loss_diagnostics
            _merge_live_extraction_progress(final_progress, progress)
            await persist_best_effort(final_progress)
            return {
                "stage": "extraction",
                "status": "needs_review",
                "error_code": execution.error_code,
                "error": execution.error,
                "details": dict(execution.details),
                "source_loss_diagnostics": source_loss_diagnostics,
            }

        await self._check_cancellation(run.id, context)
        repair_entries, rejection_diagnostics = _repair_evidence(run, execution.rejections)
        source_loss_diagnostics = _source_loss_diagnostics(plan, extraction)
        rejected_rules = [
            entry for entry in rejection_diagnostics if entry["proposal_kind"] == "rule"
        ]
        repair_evidence_blob_id = await self._artifact_store.put_repair_evidence(
            build_repair_evidence_pack(repair_entries)
        )
        artifact = await self._extraction.store_extraction_result(
            run_id=run.id,
            subject_id=run.subject_id,
            input_hash=plan.input_hash,
            extraction=extraction,
            warnings=list(extraction.warnings),
            verification_diagnostics={
                "extraction_service_version": PRODUCTION_EXTRACTION_SERVICE_VERSION,
                "source_text_contract_version": source_text_contract_version(),
                "references_corpus_hash": extraction.references_corpus_hash,
                "model_calls": execution.model_calls,
                "q2_source_evidence_rejections": rejection_diagnostics[:200],
                "q2_rejected_rules": rejected_rules,
                "q2_rejected_rule_count": len(rejected_rules),
                "q2_rejected_artifact_count": len(rejection_diagnostics) - len(rejected_rules),
                "q2_rejected_ioc_count": sum(
                    is_publication_ioc_artifact_type(entry.get("artifact_type"))
                    for entry in rejection_diagnostics
                    if entry["proposal_kind"] == "artifact"
                ),
                "source_loss_diagnostic_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
                "source_loss_diagnostics": source_loss_diagnostics,
            },
            repair_evidence_blob_id=repair_evidence_blob_id,
            repair_evidence_entry_count=len(repair_entries),
            repair_evidence_index=[
                {key: value for key, value in entry.items() if key != "value"}
                | {"preview": str(entry["value"])[:512]}
                for entry in repair_entries
            ],
        )
        # The extraction is durable before the Repair Desk overlay is replayed
        # over it: a repair projection is a derivative of this exact artifact.
        effective_artifact_id: str | None = None
        async with self._uow_factory() as replay_uow:
            effective_decisions = [
                decision
                for decision in await replay_uow.production_repair_decisions.effective_decisions(
                    run.edition_id, run.subject_id
                )
                if decision.issue_kind
                in {
                    ProductionRepairIssueKind.REJECTED_INDICATOR,
                    ProductionRepairIssueKind.REJECTED_RULE,
                }
            ]
            if effective_decisions:
                replay_run = await replay_uow.production_runs.get(run.id) or run
                effective_artifact = await reconcile_effective_repairs_in_uow(
                    replay_uow,
                    run=replay_run,
                    base_extraction_artifact=artifact,
                    artifact_store=self._artifact_store,
                    payload_resolver=self._repair_payloads,
                )
                if effective_artifact is not None:
                    effective_artifact_id = str(effective_artifact.id)
                await replay_uow.commit()

        final_progress = _canonical_extraction_progress(
            plan, extraction=extraction, model_calls=execution.model_calls
        )
        _merge_live_extraction_progress(final_progress, progress)
        await persist_best_effort(final_progress)
        return {
            "stage": "extraction",
            "status": "success",
            "artifact_id": str(artifact.id),
            "effective_artifact_id": effective_artifact_id,
            **production_extraction_metadata(extraction),
            "source_loss_diagnostics": source_loss_diagnostics,
            "model_calls": execution.model_calls,
            "references_corpus_hash": extraction.references_corpus_hash,
        }

    async def _execute_synthesis_stage(
        self,
        run: ProductionRun,
        context: JobExecutionContext | None = None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> dict[str, Any]:
        """Canonical SYNTHESIS: frozen snapshot plus current EXTRACTION artifact.

        AW-012 removed REFERENCES, the reference report, the legacy technical
        extraction and the conversational transport from this stage.
        ``ProductionSynthesisService`` owns the deterministic evidence pack, the
        single stateless ``ModelGateway.draft`` submission, the grounding
        validation, the reuse and the revision; this boundary only loads the
        current canonical EXTRACTION artifact and maps the bounded execution
        outcome onto the durable job state transitions.
        """
        await self._check_cancellation(run.id, context)
        if snapshot is None:
            return {
                "stage": "synthesis",
                "status": "terminal_error",
                "error_code": "synthesis_inputs_missing",
                "error": "Production input snapshot is not readable",
            }
        service = self._canonical_synthesis
        if service is None:
            return {
                "stage": "synthesis",
                "status": "error",
                "error": "Canonical synthesis service is not configured",
            }
        async with self._uow_factory() as uow:
            # Synthesis consumes only the current EXTRACTION and its one
            # subject-scoped relevance projection. REFERENCES is not reloaded.
            extraction_artifact = await uow.production_artifacts.get_current(run.id, "extraction")
            projection_artifact = await uow.production_artifacts.get_current(
                run.id, ProductionArtifactStage.RELEVANCE_PROJECTION.value
            )
        if extraction_artifact is not None and self._has_source_loss_diagnostics(
            extraction_artifact
        ):
            # Source repair keys bind to the exact REFERENCES artifact. Their
            # disposition was resolved when the route was adopted; synthesis
            # verifies that persisted route instead of recomputing it here.
            decision = await self._routing_decision(run)
            if decision is None:
                return {
                    "stage": "synthesis",
                    "status": "needs_review",
                    "error_code": (
                        "publication_routing_decision_missing"
                        if run.routing_decision_id is None
                        else PRODUCTION_ROUTING_DECISION_STALE_CODE
                    ),
                    "error": "La décision de format de publication est indisponible.",
                }
            route_is_stale = (
                decision.decision_id != run.routing_decision_id
                or decision.production_run_id != run.id
                or decision.pipeline_generation > run.pipeline_generation
                or decision.policy_version != ROUTING_POLICY_VERSION
            )
            if not route_is_stale:
                if decision.pipeline_generation == run.pipeline_generation:
                    async with self._uow_factory() as route_uow:
                        route_is_stale = not await source_loss_route_matches_current_inputs(
                            uow=route_uow,
                            artifact_store=self._artifact_store,
                            run=run,
                            decision=decision,
                            extraction_artifact=extraction_artifact,
                            relevance_artifact=projection_artifact,
                        )
                else:
                    rebound = await re_adopt_source_loss_route_for_generation(
                        uow_factory=cast(Any, self._uow_factory),
                        artifact_store=cast(ProductionArtifactStore, self._artifact_store),
                        run=run,
                        decision=decision,
                    )
                    route_is_stale = rebound is None
                    if rebound is not None:
                        decision = rebound
            if route_is_stale:
                return {
                    "stage": "synthesis",
                    "status": "needs_review",
                    "error_code": PRODUCTION_ROUTING_DECISION_STALE_CODE,
                    "error": "The persisted publication route is stale.",
                    "details": {
                        "routing_decision_id": str(decision.decision_id),
                        "routing_decision_hash": decision.decision_hash,
                    },
                }
        else:
            # With no source-loss dispositions to consume, a policy refresh can
            # be computed from EXTRACTION and its RELEVANCE_PROJECTION alone.
            decision = await self._ensure_current_routing_decision(run)
            if decision is None:
                return {
                    "stage": "synthesis",
                    "status": "needs_review",
                    "error_code": "publication_routing_decision_missing",
                    "error": "La décision de format de publication est indisponible.",
                }
        if decision.status is RoutingStatus.NEEDS_REVIEW:
            return await self._mark_route_review(decision, stage=ProductionStage.SYNTHESIS)
        if (
            extraction_artifact is None
            or extraction_artifact.status is not ProductionArtifactStatus.VERIFIED
            or extraction_artifact.canonical_blob_id is None
        ):
            return {
                "stage": "synthesis",
                "status": "terminal_error",
                "error_code": "synthesis_inputs_missing",
                "error": "Verified extraction artifact not found",
            }
        if projection_artifact is None:
            return {
                "stage": "synthesis",
                "status": "terminal_error",
                "error_code": "synthesis_inputs_missing",
                "error": "Relevance projection artifact not found",
            }
        try:
            execution = await service.execute(
                run,
                snapshot,
                extraction_artifact,
                projection_artifact,
                routing_decision=decision,
            )
        except JobCancelledError:
            raise
        except Exception as exc:
            await self._check_cancellation(run.id, context)
            return self._handle_stage_exception(run, "synthesis", exc)
        await self._check_cancellation(run.id, context)
        return self._synthesis_execution_result(execution)

    async def _execute_relevance_projection_stage(
        self,
        run: ProductionRun,
        context: JobExecutionContext | None = None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> dict[str, Any]:
        await self._check_cancellation(run.id, context)
        service = self._relevance_projection
        if snapshot is None or service is None:
            return {
                "stage": ProductionStage.RELEVANCE_PROJECTION.value,
                "status": "terminal_error",
                "error_code": "relevance_projection_inputs_missing",
            }
        async with self._uow_factory() as uow:
            extraction_artifact = await uow.production_artifacts.get_current(
                run.id, ProductionArtifactStage.EXTRACTION.value
            )
        if extraction_artifact is None:
            return {
                "stage": ProductionStage.RELEVANCE_PROJECTION.value,
                "status": "terminal_error",
                "error_code": "relevance_projection_inputs_missing",
            }
        try:
            execution = await service.execute(run, snapshot, extraction_artifact)
        except JobCancelledError:
            raise
        except Exception as exc:
            await self._check_cancellation(run.id, context)
            return self._handle_stage_exception(
                run, ProductionStage.RELEVANCE_PROJECTION.value, exc
            )
        await self._check_cancellation(run.id, context)
        result = self._relevance_projection_execution_result(execution)
        if result["status"] in {"success", "reused"}:
            decision = await self._ensure_current_routing_decision(run)
            if decision is None:
                return {
                    "stage": ProductionStage.RELEVANCE_PROJECTION.value,
                    "status": "needs_review",
                    "error_code": (
                        PRODUCTION_ROUTING_DECISION_STALE_CODE
                        if run.routing_decision_id is not None
                        else "publication_routing_decision_missing"
                    ),
                    "error": (
                        "The persisted publication route is stale."
                        if run.routing_decision_id is not None
                        else "La décision de format de publication est indisponible."
                    ),
                }
            if decision.status is RoutingStatus.NEEDS_REVIEW:
                return await self._mark_route_review(decision)
            assert decision.publication_kind is not None
            result.update(
                {
                    "publication_kind": decision.publication_kind.value,
                    "routing_decision_id": str(decision.decision_id),
                    "routing_decision_hash": decision.decision_hash,
                    "routing_policy_version": decision.policy_version,
                }
            )
        return result

    @staticmethod
    def _relevance_projection_execution_result(
        execution: RelevanceProjectionExecution,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "stage": ProductionStage.RELEVANCE_PROJECTION.value,
            "model_calls": execution.model_calls,
        }
        if execution.model_run_id is not None:
            result["model_run_id"] = str(execution.model_run_id)
        result.update(
            {
                "status": (
                    "reused"
                    if execution.status is RelevanceProjectionExecutionStatus.REUSED
                    else (
                        "needs_review"
                        if execution.status is RelevanceProjectionExecutionStatus.NEEDS_REVIEW
                        else "success"
                    )
                ),
                "input_hash": execution.projection.input_hash,
                "projection_hash": execution.projection.projection_hash,
                "classification_count": len(execution.projection.classifications),
            }
        )
        if execution.artifact is not None:
            result["artifact_id"] = str(execution.artifact.id)
        if execution.invocation_hash is not None:
            result["invocation_hash"] = execution.invocation_hash
        if execution.parse_identity is not None:
            result["parse_identity"] = execution.parse_identity
        if execution.error_code is not None:
            result["error_code"] = execution.error_code
        if execution.error is not None:
            result["error"] = execution.error
        if execution.details:
            result["details"] = dict(execution.details)
        return result

    @staticmethod
    def _synthesis_execution_result(
        execution: ProductionSynthesisExecution,
    ) -> dict[str, Any]:
        """Map the canonical execution onto the durable stage-result contract."""
        details = dict(execution.details)
        result: dict[str, Any] = {
            "stage": "synthesis",
            "mode": execution.mode.value,
            "input_hash": execution.input_hash,
            "extraction_hash": execution.extraction_hash,
            "model_calls": execution.model_calls,
        }
        if execution.model_run_id is not None:
            result["model_run_id"] = str(execution.model_run_id)
        artifact_id = str(execution.artifact_id) if execution.artifact_id is not None else None
        if execution.status is SynthesisExecutionStatus.SUCCEEDED:
            result.update(
                {
                    "status": "success",
                    "artifact_id": artifact_id,
                    "reused": False,
                    "reused_from_artifact_id": None,
                    **details,
                }
            )
            return result
        if execution.status is SynthesisExecutionStatus.REUSED:
            reused = bool(details.get("reused"))
            result.update(
                {
                    "status": "reused" if reused else "cached",
                    "artifact_id": artifact_id,
                    "reused": reused,
                    "reused_from_artifact_id": details.get("reused_from_artifact_id"),
                }
            )
            return result
        if execution.status is SynthesisExecutionStatus.NEEDS_REVIEW:
            result.update(
                {
                    "status": "needs_review",
                    "error_code": execution.error_code or "synthesis_validation_failed",
                    "error": execution.error or "Synthesis requires review",
                    "details": details,
                }
            )
            return result
        # BLOCKED: a canonical input is absent or inconsistent and drafting
        # never started, so the run fails instead of pretending a draft exists.
        result.update(
            {
                "status": "terminal_error",
                "error_code": execution.error_code or "synthesis_inputs_missing",
                "error": execution.error or "Canonical synthesis inputs are missing",
                "details": details,
            }
        )
        return result

    async def _execute_editorial_enrichment_stage(
        self,
        run: ProductionRun,
        context: JobExecutionContext | None = None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> dict[str, Any]:
        await self._check_cancellation(run.id, context)
        service = self._canonical_editorial_enrichment
        if snapshot is None:
            return {
                "stage": "editorial_enrichment",
                "status": "terminal_error",
                "error_code": "editorial_enrichment_inputs_missing",
            }
        if service is None:
            return {
                "stage": "editorial_enrichment",
                "status": "terminal_error",
                "error_code": "editorial_enrichment_service_unavailable",
            }
        async with self._uow_factory() as uow:
            extraction_artifact = await uow.production_artifacts.get_current(
                run.id, ProductionArtifactStage.EXTRACTION.value
            )
            projection_artifact = await uow.production_artifacts.get_current(
                run.id, ProductionArtifactStage.RELEVANCE_PROJECTION.value
            )
            synthesis_artifact = await uow.production_artifacts.get_current(
                run.id, ProductionArtifactStage.SYNTHESIS.value
            )
        if extraction_artifact is None or projection_artifact is None or synthesis_artifact is None:
            return {
                "stage": "editorial_enrichment",
                "status": "terminal_error",
                "error_code": "editorial_enrichment_inputs_missing",
            }
        # A stage retry bumps the pipeline generation; re-adopt the deterministic
        # route (as SYNTHESIS and ASSEMBLY do) before the route-dependent service
        # reads it, then execute against the refreshed run.
        decision = await self._ensure_current_routing_decision(run)
        if decision is None:
            return {
                "stage": "editorial_enrichment",
                "status": "needs_review",
                "error_code": (
                    PRODUCTION_ROUTING_DECISION_STALE_CODE
                    if run.routing_decision_id is not None
                    else "publication_routing_decision_missing"
                ),
                "error": (
                    "The persisted publication route is stale."
                    if run.routing_decision_id is not None
                    else "La décision de format de publication est indisponible."
                ),
            }
        if decision.status is RoutingStatus.NEEDS_REVIEW:
            return await self._mark_route_review(
                decision, stage=ProductionStage.EDITORIAL_ENRICHMENT
            )
        if run.routing_decision_id != decision.decision_id:
            run = replace(run, routing_decision_id=decision.decision_id)
        try:
            execution = await service.execute(
                run,
                snapshot,
                extraction_artifact,
                synthesis_artifact,
                projection_artifact,
                cancellation_check=lambda: self._check_cancellation(run.id, context),
            )
        except JobCancelledError:
            raise
        except Exception as exc:
            await self._check_cancellation(run.id, context)
            return self._handle_stage_exception(run, "editorial_enrichment", exc)
        await self._check_cancellation(run.id, context)
        return self._editorial_enrichment_execution_result(execution)

    @staticmethod
    def _editorial_enrichment_execution_result(
        execution: ProductionEditorialEnrichmentExecution,
    ) -> dict[str, Any]:
        """Map the bounded canonical execution onto durable stage status."""
        result: dict[str, Any] = {
            "stage": "editorial_enrichment",
            "input_hash": execution.input_hash,
            "tables": execution.table_count,
            "diagrams": execution.diagram_count,
            "charts": execution.chart_count,
            "source_figures": execution.source_figure_count,
            "model_calls": execution.model_calls,
        }
        if execution.model_run_id is not None:
            result["model_run_id"] = str(execution.model_run_id)
        artifact = execution.artifact
        if execution.status is EditorialEnrichmentExecutionStatus.SUCCEEDED and artifact:
            result.update({"status": "success", "artifact_id": str(artifact.id), "reused": False})
            if execution.warnings:
                result["warnings"] = list(execution.warnings)
            if execution.details:
                result["details"] = dict(execution.details)
        elif execution.status is EditorialEnrichmentExecutionStatus.REUSED and artifact:
            reused_from = artifact.reused_from_artifact_id
            result.update(
                {
                    "status": "success",
                    "artifact_id": str(artifact.id),
                    # A same-run current artifact is served as-is (not cloned).
                    "reused": bool((execution.details or {}).get("reused")),
                    "reused_from_artifact_id": str(reused_from) if reused_from else None,
                }
            )
        else:
            result.update(
                {
                    "status": (
                        "needs_review"
                        if execution.status is EditorialEnrichmentExecutionStatus.NEEDS_REVIEW
                        else "terminal_error"
                    ),
                    "error_code": execution.error_code,
                    "error": execution.error_message,
                    "details": dict(execution.details or {}),
                }
            )
        return result

    async def _execute_assembly_stage(
        self,
        run: ProductionRun,
        context: JobExecutionContext | None = None,
        snapshot: ProductionInputSnapshot | None = None,
    ) -> dict[str, Any]:
        """Deterministic: pure rendering from artifacts, no LLM call."""
        started = time.perf_counter()
        await self._check_cancellation(run.id, context)
        routing_decision = await self._ensure_current_routing_decision(run)
        if routing_decision is None:
            return {
                "stage": "assembly",
                "status": "needs_review",
                "error_code": (
                    PRODUCTION_ROUTING_DECISION_STALE_CODE
                    if run.routing_decision_id is not None
                    else "publication_routing_decision_missing"
                ),
                "error": (
                    "The persisted publication route is stale."
                    if run.routing_decision_id is not None
                    else "La décision de format de publication est indisponible."
                ),
            }
        if routing_decision.status is RoutingStatus.NEEDS_REVIEW:
            return await self._mark_route_review(routing_decision, stage=ProductionStage.ASSEMBLY)
        publication_kind = routing_decision.publication_kind
        assert publication_kind is not None
        async with self._uow_factory() as uow:
            references = await uow.production_artifacts.get_current(run.id, "references")
            extraction = await uow.production_artifacts.get_current(run.id, "extraction")
            relevance_projection = await uow.production_artifacts.get_current(
                run.id, ProductionArtifactStage.RELEVANCE_PROJECTION.value
            )
            synthesis = await uow.production_artifacts.get_current(run.id, "synthesis")
            enrichment = await uow.production_artifacts.get_current(
                run.id, ProductionArtifactStage.EDITORIAL_ENRICHMENT.value
            )

            if (
                references is None
                or extraction is None
                or relevance_projection is None
                or synthesis is None
                or (publication_kind is PublicationKind.ARTICLE and enrichment is None)
            ):
                return {
                    "stage": "assembly",
                    "status": "error",
                    "error": "assembly_inputs_missing",
                }

            repair_marker = None
            for candidate in (synthesis, extraction):
                candidate_marker = (
                    candidate.metadata.get("repair_materialization")
                    if isinstance(candidate.metadata, dict)
                    else None
                )
                if isinstance(candidate_marker, dict):
                    repair_marker = dict(candidate_marker)
                    break

            if snapshot is None or self._artifact_store is None:
                return {"stage": "assembly", "status": "error", "error": "assembly_inputs_missing"}
            if any(
                artifact.canonical_blob_id is None
                for artifact in (
                    references,
                    extraction,
                    relevance_projection,
                    synthesis,
                    *([enrichment] if enrichment is not None else []),
                )
            ):
                return {"stage": "assembly", "status": "error", "error": "assembly_inputs_missing"}
            try:
                canonical_references = production_reference_corpus_from_json(
                    await self._artifact_store.read_json(cast(UUID, references.canonical_blob_id))
                )
                canonical_extraction = production_extraction_from_json(
                    await self._artifact_store.read_json(cast(UUID, extraction.canonical_blob_id))
                )
                canonical_relevance_projection = relevance_projection_from_json(
                    await self._artifact_store.read_json(
                        cast(UUID, relevance_projection.canonical_blob_id)
                    )
                )
                mismatched = [
                    name
                    for name, matches in (
                        (
                            "projection_input_hash",
                            relevance_projection.input_hash
                            == canonical_relevance_projection.input_hash,
                        ),
                        (
                            "synthesis",
                            synthesis.metadata.get("relevance_projection_hash")
                            == canonical_relevance_projection.projection_hash,
                        ),
                        *(
                            (
                                (
                                    "editorial_enrichment",
                                    enrichment.metadata.get("relevance_projection_hash")
                                    == canonical_relevance_projection.projection_hash,
                                ),
                            )
                            if enrichment is not None
                            else ()
                        ),
                    )
                    if not matches
                ]
                if mismatched:
                    raise ValueError(
                        "assembly_relevance_projection_lineage_mismatch:" + ",".join(mismatched)
                    )
                canonical_synthesis = production_synthesis_from_json(
                    await self._artifact_store.read_json(cast(UUID, synthesis.canonical_blob_id))
                )
                canonical_enrichment = (
                    editorial_enrichment_from_json(
                        await self._artifact_store.read_json(
                            cast(UUID, enrichment.canonical_blob_id)
                        )
                    )
                    if enrichment is not None
                    else None
                )
                if canonical_enrichment is not None:
                    validate_editorial_enrichment(
                        canonical_enrichment,
                        extraction=canonical_extraction,
                        synthesis=canonical_synthesis,
                    )
                from cti_app.application.editorial_workspace.service import (
                    EditorialWorkspaceService,
                )

                workspace_snapshot_record = await EditorialWorkspaceService(
                    uow_factory=self._uow_factory,
                    artifact_store=self._artifact_store,
                ).snapshot_record_in_uow(uow, snapshot.subject_id)
                assembly = await PublicationAssemblyService(
                    self._artifact_store,
                    uow.production_artifacts,
                    media_asset_store=self._media_asset_store,
                    diagram_compiler=self._diagram_compiler,
                ).assemble_publication(
                    run=run,
                    snapshot=snapshot,
                    references=canonical_references,
                    extraction=canonical_extraction,
                    relevance_projection=canonical_relevance_projection,
                    synthesis=canonical_synthesis,
                    editorial_enrichment=canonical_enrichment,
                    publication_kind=publication_kind,
                    editorial_enrichment_artifact_id=(enrichment.id if enrichment else None),
                    editorial_enrichment_artifact_input_hash=(
                        enrichment.input_hash if enrichment else None
                    ),
                    workspace_snapshot_record=workspace_snapshot_record,
                    routing_decision_hash=routing_decision.decision_hash,
                    routing_policy_version=routing_decision.policy_version,
                    metadata_extra={
                        "input_artifacts": {
                            "references_artifact_id": str(references.id),
                            "extraction_artifact_id": str(extraction.id),
                            "relevance_projection_artifact_id": str(relevance_projection.id),
                            "synthesis_artifact_id": str(synthesis.id),
                            **(
                                {"editorial_enrichment_artifact_id": str(enrichment.id)}
                                if enrichment is not None
                                else {}
                            ),
                        },
                        "diagnostics": {
                            stage_name: artifact.metadata.get("diagnostics", {})
                            for stage_name, artifact in (
                                ("references", references),
                                ("extraction", extraction),
                                ("relevance_projection", relevance_projection),
                                ("synthesis", synthesis),
                                *(
                                    (("editorial_enrichment", enrichment),)
                                    if enrichment is not None
                                    else ()
                                ),
                            )
                        },
                        **(
                            {"repair_materialization": repair_marker}
                            if repair_marker is not None
                            else {}
                        ),
                    },
                )
                publication = assembly.artifact
                if publication.canonical_blob_id is None:
                    raise ValueError("Publication canonical body is missing")
                document = parse_publication_document(
                    await self._artifact_store.read_json(publication.canonical_blob_id)
                )
                qa_result = await ProductionQAService().run_qa(
                    snapshot=snapshot,
                    references=canonical_references,
                    extraction=canonical_extraction,
                    relevance_projection=canonical_relevance_projection,
                    synthesis=canonical_synthesis,
                    editorial_enrichment=assembly.editorial_enrichment,
                    publication=document,
                )
            except PublicationAssemblyValidationError as exc:
                return {
                    "stage": "assembly",
                    "status": "error",
                    "error": exc.code.value,
                    "details": {"message": str(exc)},
                }
            except (KeyError, TypeError, ValueError) as exc:
                return {
                    "stage": "assembly",
                    "status": "error",
                    "error": "assembly_validation_failed",
                    "details": {"message": str(exc)},
                }

            if repair_marker is not None:
                decision_ids = repair_marker.get("decision_ids", ())
                affected_outputs = repair_marker.get("affected_outputs", ())
                self._diagnostics.record(
                    event="production.repair.publication_reassembled",
                    run_id=run.id,
                    subject_id=run.subject_id,
                    stage="assembly",
                    impact_kind=repair_marker.get("impact_kind", "unknown"),
                    decision_count=len(decision_ids) if isinstance(decision_ids, list) else 0,
                    affected_outputs=(
                        sorted(str(output) for output in affected_outputs)
                        if isinstance(affected_outputs, list)
                        else []
                    ),
                    model_call_required=bool(repair_marker.get("model_call_required", False)),
                    reused_synthesis=bool(repair_marker.get("reused_synthesis_artifact_id")),
                    duration_ms=max(0, round((time.perf_counter() - started) * 1000)),
                )

            await self._check_cancellation(run.id, context)
            return await _complete_assembly_after_qa(
                uow,
                run_id=run.id,
                captured_route=routing_decision,
                qa_result=qa_result,
            )


async def _complete_assembly_after_qa(
    uow: Any,
    *,
    run_id: UUID,
    captured_route: ProductionRoutingDecisionV1,
    qa_result: dict[str, Any],
) -> dict[str, Any]:
    """Finalize QA only while the run still adopts the route QA examined."""
    ending = await uow.production_runs.get_for_update(run_id)
    if ending is None or ending.status is ProductionRunStatus.CANCELLED:
        return {"stage": "assembly", "status": "cancelled"}

    routes = getattr(uow, "production_routing_decisions", None)
    adopted_route = (
        await routes.get(ending.routing_decision_id)
        if routes is not None and ending.routing_decision_id is not None
        else None
    )
    if (
        ending.routing_decision_id != captured_route.decision_id
        or adopted_route is None
        or adopted_route.decision_hash != captured_route.decision_hash
        or adopted_route.production_run_id != run_id
        or adopted_route.pipeline_generation != ending.pipeline_generation
    ):
        return {
            "stage": "assembly",
            "status": "needs_review",
            "error_code": PRODUCTION_ROUTING_DECISION_STALE_CODE,
            "error": "The publication route changed while QA was in progress.",
            "details": {
                "captured_routing_decision_id": str(captured_route.decision_id),
                "current_routing_decision_id": (
                    str(ending.routing_decision_id)
                    if ending.routing_decision_id is not None
                    else None
                ),
            },
        }

    if qa_result["passed"]:
        ending.mark_ready(now=datetime.now(UTC))
        await uow.production_runs.save(ending)
        await uow.commit()
        return {
            "stage": "assembly",
            "status": "success",
            "run_status": ProductionRunStatus.READY.value,
            "qa": qa_result,
        }

    ending.mark_needs_review(
        code="publication_qa_failed",
        message="; ".join(qa_result["errors"]),
        details=qa_result,
        now=datetime.now(UTC),
    )
    await uow.production_runs.save(ending)
    await uow.commit()
    return {
        "stage": "assembly",
        "status": "needs_review",
        "run_status": ProductionRunStatus.NEEDS_REVIEW.value,
        "qa": qa_result,
    }


def _references_input_hash(
    *,
    snapshot: ProductionInputSnapshot,
    research_date: Any,
) -> str:
    """Functional Q1 identity: snapshot, research date and contract versions.

    Execution identities (run id, job id, model run id, provider, response or
    conversation id, pipeline generation) and technical timestamps are
    deliberately absent, so two runs of the same Subject compute one corpus and
    reuse it across runs.
    """
    return compute_input_hash(
        {
            "production_input_snapshot_hash": snapshot.input_hash,
            "research_date": str(research_date),
            "prompt_version": REFERENCES_PROMPT_VERSION,
            "parser_version": PRODUCTION_REFERENCE_PARSER_VERSION,
            "corpus_schema_version": PRODUCTION_REFERENCE_CORPUS_SCHEMA_VERSION,
            "routing_policy_version": REFERENCES_ROUTING_POLICY_VERSION,
            "stage": "references",
        }
    )


def production_references_model_run_id(
    production_run_id: UUID,
    references_input_hash: str,
) -> UUID:
    """Stable execution identity for one run's REFERENCES research submission.

    ``ModelRun`` is an execution identity, so the production run belongs here;
    it stays out of the functional corpus.
    """
    return uuid5(
        NAMESPACE_URL,
        f"production-references-model:{production_run_id}:{references_input_hash}",
    )
