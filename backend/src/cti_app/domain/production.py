"""Domain models for subject production workflows."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from cti_app.domain.classification import TLP
from cti_app.domain.discovery import SourceCandidate, SourceRole
from cti_app.domain.investigation import InvestigationExecutionMode
from cti_app.domain.model_runs import ModelSubmissionState
from cti_app.domain.production_references import (
    ProductionSourceCriticality,
    ProductionSourceCriticalityReason,
)
from cti_app.domain.publication_kind import PublicationKind


class ProductionRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    READY = "ready"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProductionStage(StrEnum):
    SOURCES = "sources"
    REFERENCES = "references"
    EXTRACTION = "extraction"
    RELEVANCE_PROJECTION = "relevance_projection"
    SYNTHESIS = "synthesis"
    EDITORIAL_ENRICHMENT = "editorial_enrichment"
    ASSEMBLY = "assembly"


class ProductionRepairIssueKind(StrEnum):
    """Kinds of production issues that can be arbitrated by a human."""

    REJECTED_INDICATOR = "rejected_indicator"
    REJECTED_RULE = "rejected_rule"
    SUPPLEMENTAL_SOURCE_UNARCHIVED = "supplemental_source_unarchived"
    SOURCE_EXTRACTION_FAILED = "source_extraction_failed"


class RepairApplicationStage(StrEnum):
    """Where a repair application stopped.

    The analyst needs to know which step failed to know what to do next: a
    decision the desk can revise, a payload that must be recovered, an
    assembly to retry, or an edition state to change.  Free-form messages
    could not carry that, so the stage is a control value like every other.
    """

    FENCE = "fence"
    PAYLOAD = "payload"
    PROJECTION = "projection"
    ASSEMBLY = "assembly"
    QA = "qa"
    REFERENCES = "references"


class RepairRemediation(StrEnum):
    """The one action that unblocks a failed repair application.

    A control value, not a sentence: the desk owns the wording, the backend
    owns which action is correct. An analyst who is told "the review could not
    be updated" has nothing to do; one who is told the payload must be
    recovered or the value excluded has exactly one next step.
    """

    RELOAD_REPAIR_QUEUE = "reload_repair_queue"
    REAUTHENTICATE = "reauthenticate"
    WAIT_FOR_RUN = "wait_for_run"
    REOPEN_EDITION = "reopen_edition"
    RERUN_EXTRACTION = "rerun_extraction"
    RESUBMIT_CORRECTION = "resubmit_correction"
    RERUN_ASSEMBLY = "rerun_assembly"
    RERUN_REFERENCES = "rerun_references"
    OPEN_QA_REPORT = "open_qa_report"
    RECONCILE_SUBMISSION = "reconcile_submission"
    CONTACT_OPERATIONS = "contact_operations"


class ProductionRepairImpactKind(StrEnum):
    """Semantic impact of a repair on the derived production outputs."""

    NO_DELIVERABLE_CHANGE = "no_deliverable_change"
    RULE_BUNDLE_ONLY = "rule_bundle_only"
    PUBLICATION_ONLY = "publication_only"
    NARRATIVE = "narrative"
    SOURCE_CORPUS = "source_corpus"


class ProductionDerivedOutput(StrEnum):
    """Derived products which may be invalidated by a production repair."""

    REFERENCES = "references"
    EXTRACTION = "extraction"
    SYNTHESIS = "synthesis"
    EDITORIAL_ENRICHMENT = "editorial_enrichment"
    PUBLICATION = "publication"
    RULE_BUNDLE = "rule_bundle"
    CHECKPOINT = "checkpoint"


@dataclass(frozen=True, slots=True)
class RepairExecutionPlan:
    """Backend-authoritative description of the work a repair entails."""

    impact_kind: ProductionRepairImpactKind
    affected_outputs: frozenset[ProductionDerivedOutput]
    model_call_required: bool
    provider_steps: tuple[str, ...]
    deterministic_steps: tuple[str, ...]
    ready_to_apply: bool
    expected_q2_calls: int = 0
    expected_q2_reuses: int = 0
    reuse_unknown_count: int = 0


#: Impact kinds allowed to invalidate narrative content.  Everything else is a
#: deterministic rebuild: it may never cost a provider call, and it may never
#: stale SYNTHESIS or REFERENCES.  This is the granularity invariant -- it is
#: enforced here, at the only place every planner, read model and
#: materialization result must pass through, so no caller can quietly widen a
#: publication repair into a full narrative rebuild.
NARRATIVE_REPAIR_IMPACT_KINDS = frozenset(
    {
        ProductionRepairImpactKind.NARRATIVE,
        ProductionRepairImpactKind.SOURCE_CORPUS,
    }
)

#: Outputs only a narrative-class impact may invalidate.
_NARRATIVE_ONLY_OUTPUTS = frozenset(
    {
        ProductionDerivedOutput.SYNTHESIS,
        ProductionDerivedOutput.REFERENCES,
    }
)


class RepairImpactInvariantError(ValueError):
    """A repair impact claimed work its own kind forbids."""

    code = "repair_impact_invariant_violated"


@dataclass(frozen=True, slots=True)
class ProductionRepairImpact:
    """Typed, immutable description of a repair's semantic impact."""

    kind: ProductionRepairImpactKind
    affected_outputs: frozenset[ProductionDerivedOutput]
    model_call_required: bool
    reason: str
    provider_steps: tuple[str, ...] = ()
    deterministic_steps: tuple[str, ...] = ()
    ready_to_apply: bool = True
    expected_q2_calls: int = 0
    expected_q2_reuses: int = 0
    reuse_unknown_count: int = 0

    def __post_init__(self) -> None:
        if self.kind in NARRATIVE_REPAIR_IMPACT_KINDS:
            return
        if self.model_call_required:
            raise RepairImpactInvariantError(f"{self.kind.value} must not require a model call")
        if self.provider_steps:
            raise RepairImpactInvariantError(f"{self.kind.value} must not declare provider steps")
        forbidden = self.affected_outputs & _NARRATIVE_ONLY_OUTPUTS
        if forbidden:
            raise RepairImpactInvariantError(
                f"{self.kind.value} must not invalidate "
                + ", ".join(sorted(output.value for output in forbidden))
            )

    @property
    def execution_plan(self) -> RepairExecutionPlan:
        return RepairExecutionPlan(
            impact_kind=self.kind,
            affected_outputs=self.affected_outputs,
            model_call_required=self.model_call_required,
            provider_steps=self.provider_steps,
            deterministic_steps=self.deterministic_steps,
            ready_to_apply=self.ready_to_apply,
            expected_q2_calls=self.expected_q2_calls,
            expected_q2_reuses=self.expected_q2_reuses,
            reuse_unknown_count=self.reuse_unknown_count,
        )


class SupplementalSourceRepairState(StrEnum):
    """Durable state of a Q1 proposal absent from the current REFERENCES.

    The state is derived, never stored: it answers "what is still missing for
    this proposal to be back in the canonical report?".  ``ARCHIVED`` alone is
    not a terminal situation -- the content exists but the deterministic
    reconciliation has not run yet, so the debt must survive a page reload.
    """

    UNARCHIVED = "unarchived"
    COLLECTION_MISSING = "collection_missing"
    ARCHIVED_PENDING_REFERENCES = "archived_pending_references"
    CONTINUED_WITH_DIAGNOSTIC = "continued_with_diagnostic"


class ProductionRepairAction(StrEnum):
    """Append-only actions available for a production repair issue."""

    INCLUDE = "include"
    EXCLUDE = "exclude"
    REPLACE = "replace"
    CONTINUE_WITHOUT_SOURCE = "continue_without_source"


class ProductionRepairVerificationState(StrEnum):
    """How a replacement value was admitted to a repair projection."""

    SOURCE_VERIFIED = "source_verified"
    ANALYST_OVERRIDE = "analyst_override"


class RepairDecisionApplicationState(StrEnum):
    """Whether the effective decision is really materialized downstream.

    Decisions are revisable, so "resolved" no longer implies "applied": an
    INCLUDE later revised to EXCLUDE owes a new projection that removes the
    value, exactly as the first INCLUDE owed one that added it.  This state is
    derived by comparing the effective decision with what the current
    projection marker proves was materialized -- never from the action alone.
    """

    #: The current projection already matches the effective decision.
    ALREADY_EFFECTIVE = "already_effective"
    #: A new projection must be built before the decision is real.
    PROJECTION_REQUIRED = "projection_required"
    #: An honoured INCLUDE the deterministic pipeline cannot rebuild.
    UNBUILDABLE = "unbuildable"
    #: No effective decision yet.
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True)
class RepairIssueExecutionState:
    """The single business truth of one repair issue.

    Sign-off, the rebuild debt, the execution plan and the action the desk
    offers are all read from here, so a read model can never publish one truth
    while the planner computes another.  Two invariants hold by construction
    and are pinned by the planner matrix tests:

    * ``impact.kind is NO_DELIVERABLE_CHANGE`` implies ``not rebuild_required``;
    * ``rebuild_required`` implies the plan is applicable
      (``impact.ready_to_apply``) or ``recommended_stage`` names the typed
      arbitration that unblocks it (``revise_decision``).  A blocking issue
      with neither would be a UX deadlock: nothing to arbitrate and nothing to
      apply.
    """

    application_state: RepairDecisionApplicationState
    impact: ProductionRepairImpact
    resolved: bool
    blocking: bool
    rebuild_required: bool
    recommended_stage: str | None

    @property
    def ready_to_apply(self) -> bool:
        return self.impact.ready_to_apply

    @property
    def execution_plan(self) -> RepairExecutionPlan:
        return self.impact.execution_plan


PRODUCTION_RECONCILIATION_ERROR_CODE = "model_submission_reconciliation_required"
PRODUCTION_ROUTING_REVIEW_ERROR_CODE = "publication_routing_needs_review"

# A repair invalidated an output the run had already delivered. READY means
# "assembly complete and QA passed", so a run whose PUBLICATION was staled and
# not rebuilt in the same transaction is no longer READY -- it owes a rebuild.
# Without this code the run keeps claiming READY while the review read model,
# which only ever sees non-STALE artifacts, reports no document at all: the
# article shows up as "à corriger" with no reason and no working gesture.
PUBLICATION_REBUILD_REQUIRED_ERROR_CODE = "publication_rebuild_required"

# Bridge review reasons that all describe the same situation: the prompt was
# submitted, ChatGPT did not close the turn, and the answer may still be visible
# in the exact target. The ModelRun keeps this real reason as its error code --
# it is the diagnosis -- while the production run speaks the state machine's
# language (PRODUCTION_RECONCILIATION_ERROR_CODE). Both are reconciled by
# explicit human adoption, never by an automatic replay.
BRIDGE_POST_SUBMISSION_REVIEW_CODES = frozenset(
    {
        "active_signal_stalled",
        "external_turn_identity_unavailable",
        "finalization_stalled",
        "no_final_answer",
    }
)


def model_run_awaits_reconciliation(error_code: str | None) -> bool:
    """The single definition of "this ModelRun is the one to reconcile"."""
    return (
        error_code == PRODUCTION_RECONCILIATION_ERROR_CODE
        or error_code in BRIDGE_POST_SUBMISSION_REVIEW_CODES
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductionSubmissionReconciliation:
    """Typed identity of a provider submission which must not be replayed."""

    production_run_id: UUID
    model_run_id: UUID
    stage: ProductionStage
    bridge_response_id: str | None
    bridge_request_id: str | None = None
    submission_state: ModelSubmissionState
    phase: str
    output_sha256: str | None = None
    provenance: str | None = None

    def __post_init__(self) -> None:
        if self.phase.strip() == "":
            raise ValueError("reconciliation phase is required")
        if self.output_sha256 is not None and (
            len(self.output_sha256) != 64
            or any(char not in "0123456789abcdef" for char in self.output_sha256)
        ):
            raise ValueError("output_sha256 must be lowercase SHA-256")


class ProductionReconciliationRequiredError(ValueError):
    """A run whose provider submission is unresolved refuses an ordinary retry.

    The exact ChatGPT answer may already exist on the provider side.  Replaying
    the stage would either duplicate that work or silently discard it, so the
    run owns exactly one recovery use case — adopt the exact answer — until the
    ambiguity is resolved.
    """

    code = "production_reconciliation_required"

    def __init__(self) -> None:
        super().__init__(self.code)


def requires_submission_reconciliation(
    status: ProductionRunStatus,
    error_code: str | None,
    reconciliation: ProductionSubmissionReconciliation | None,
) -> bool:
    """The single definition of "this run waits for a provider reconciliation"."""
    return (
        status is ProductionRunStatus.NEEDS_REVIEW
        and error_code == PRODUCTION_RECONCILIATION_ERROR_CODE
        and reconciliation is not None
    )


class ProductionBatchPhase(StrEnum):
    INITIAL = "initial"
    RECOVERY = "recovery"
    REVIEW = "review"


class ExtractionProfile(StrEnum):
    """The explicit scope of a source-level Q2 extraction."""

    FULL = "full"
    IOC_RULES = "ioc_rules"


class SourceAdditionExtractionIntent(StrEnum):
    """Operator-declared extraction depth for an additive source."""

    INDICATORS_ONLY = "indicators_only"
    DESCRIPTIVE_FACTS = "descriptive_facts"


EXTRACTION_PROFILE_POLICY_VERSION = "production-reference-tier-core-first-v5"
SOURCE_ADDITION_EXTRACTION_PROFILE_POLICY_VERSION = "source-addition-extraction-intent-v1"


class DetectionRuleType(StrEnum):
    YARA = "yara"
    SIGMA = "sigma"
    SURICATA = "suricata"
    SNORT = "snort"


class ProductionEvidenceBasis(StrEnum):
    """Why a production object is eligible for publication."""

    SOURCE_VERIFIED = "source_verified"
    UNVERIFIED_MODEL_OUTPUT = "unverified_model_output"
    ANALYST_OVERRIDE = "analyst_override"


@dataclass(frozen=True)
class DetectionRule:
    """A published detection rule kept as canonical, inert source data."""

    rule_type: DetectionRuleType
    name: str | None
    body: str
    source_ids: tuple[str, ...]
    context: str
    evidence_quote: str
    supported: bool
    model_run_ids: tuple[str, ...]
    sha256: str
    evidence_basis: ProductionEvidenceBasis = ProductionEvidenceBasis.SOURCE_VERIFIED


class SourceExtractionStatus(StrEnum):
    """Lifecycle of a source-level extraction checkpoint."""

    RUNNING = "running"
    VERIFIED = "verified"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"


_SOURCE_ROLE_ORDER = {
    SourceRole.PRIMARY: 0,
    SourceRole.INDEPENDENT: 1,
    SourceRole.RELAY: 2,
    SourceRole.AGGREGATOR: 3,
    SourceRole.SOCIAL: 4,
    SourceRole.UNKNOWN: 9,
}


def source_role_rank(role: SourceRole) -> int:
    """Deterministic editorial precedence of a source role (lower is stronger)."""
    return _SOURCE_ROLE_ORDER.get(role, 9)


def _production_input_source_sort_key(source: ProductionInputSource) -> tuple[object, ...]:
    return (
        source.canonical_url,
        source_role_rank(source.role),
        source.title.casefold(),
        source.publisher.casefold(),
        source.published_at or date.max,
        str(source.discovery_candidate_id),
        str(source.source_candidate_id),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductionInputSource:
    """The source-candidate metadata captured for a production run."""

    discovery_candidate_id: UUID
    source_candidate_id: UUID
    canonical_url: str
    role: SourceRole
    title: str
    publisher: str
    published_at: date | None
    tlp: TLP
    sensitivity: str
    external_llm_allowed: bool
    discovery_batch_id: UUID | None = None

    def __post_init__(self) -> None:
        if not self.canonical_url.strip():
            raise ValueError("A production input source requires a canonical URL")
        if not self.title.strip() or not self.publisher.strip():
            raise ValueError("A production input source requires title and publisher")
        if not self.sensitivity.strip():
            raise ValueError("A production input source requires sensitivity")

    def payload(self) -> dict[str, object]:
        return {
            "discovery_batch_id": (
                str(self.discovery_batch_id) if self.discovery_batch_id is not None else None
            ),
            "discovery_candidate_id": str(self.discovery_candidate_id),
            "source_candidate_id": str(self.source_candidate_id),
            "canonical_url": self.canonical_url,
            "role": self.role.value,
            "title": self.title,
            "publisher": self.publisher,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "tlp": self.tlp.value,
            "sensitivity": self.sensitivity,
            "external_llm_allowed": self.external_llm_allowed,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> ProductionInputSource:
        published_at = payload.get("published_at")
        return cls(
            discovery_batch_id=(
                UUID(str(payload["discovery_batch_id"]))
                if payload.get("discovery_batch_id")
                else None
            ),
            discovery_candidate_id=UUID(str(payload["discovery_candidate_id"])),
            source_candidate_id=UUID(str(payload["source_candidate_id"])),
            canonical_url=str(payload["canonical_url"]),
            role=SourceRole(str(payload["role"])),
            title=str(payload["title"]),
            publisher=str(payload["publisher"]),
            published_at=date.fromisoformat(str(published_at)) if published_at else None,
            tlp=TLP(str(payload["tlp"])),
            sensitivity=str(payload["sensitivity"]),
            external_llm_allowed=bool(payload["external_llm_allowed"]),
        )

    def to_source_candidate(self) -> SourceCandidate:
        """Rehydrate only the fields needed by the collection metadata path."""
        return SourceCandidate(
            id=self.source_candidate_id,
            url=self.canonical_url,
            title=self.title,
            publisher=self.publisher,
            role=self.role,
            published_at=self.published_at,
            tlp=self.tlp,
            sensitivity=self.sensitivity,
            external_llm_allowed=self.external_llm_allowed,
        )

    def functional_payload(self) -> dict[str, object]:
        """Return source data that participates in snapshot identity.

        The discovery batch is retained as frozen provenance for collection,
        but it is deliberately excluded from both snapshot hashes.
        """
        payload = self.payload()
        payload.pop("discovery_batch_id", None)
        return payload


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductionInputSnapshot:
    """Immutable functional input captured exactly once for a production run."""

    production_run_id: UUID
    edition_id: UUID
    subject_id: UUID
    subject_version: int
    subject_title: str
    subject_tlp: TLP
    selection_decision_id: UUID
    origin_discovery_subject_id: UUID
    canonical_discovery_subject_id: UUID
    discovery_snapshot_id: UUID
    discovery_snapshot_version: int
    member_candidate_ids: tuple[UUID, ...]
    discovery_summary: str
    actor_or_campaign: str
    period_start: date
    period_end: date
    publication_language: str
    research_date: date
    core_sources: tuple[ProductionInputSource, ...] = ()
    input_hash: str = ""
    reuse_basis_hash: str = ""
    id: UUID = field(default_factory=uuid4)
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        member_ids = tuple(sorted(self.member_candidate_ids, key=str))
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("member_candidate_ids must not contain duplicates")
        object.__setattr__(self, "member_candidate_ids", member_ids)
        member_id_set = set(member_ids)

        source_keys = [
            (source.discovery_candidate_id, source.source_candidate_id)
            for source in self.core_sources
        ]
        if any(source.discovery_candidate_id not in member_id_set for source in self.core_sources):
            raise ValueError("core_sources must belong to member_candidate_ids")
        if len(source_keys) != len(set(source_keys)):
            raise ValueError("core_sources must not contain duplicate candidate identities")
        source_urls = [source.canonical_url for source in self.core_sources]
        if len(source_urls) != len(set(source_urls)):
            raise ValueError("core_sources must not contain duplicate URLs")
        object.__setattr__(
            self,
            "core_sources",
            tuple(
                sorted(
                    self.core_sources,
                    key=_production_input_source_sort_key,
                )
            ),
        )
        if self.subject_version < 1:
            raise ValueError("subject_version must be >= 1")
        if self.discovery_snapshot_version < 1:
            raise ValueError("discovery_snapshot_version must be >= 1")
        if not isinstance(self.subject_tlp, TLP):
            raise ValueError("subject_tlp must be a valid TLP")
        if self.period_start > self.period_end:
            raise ValueError("Production input period must be ordered")
        if not self.subject_title.strip():
            raise ValueError("A production input snapshot requires a subject title")
        if not self.publication_language.strip():
            raise ValueError("A production input snapshot requires a publication language")
        if self.captured_at.tzinfo is None or self.captured_at.utcoffset() is None:
            raise ValueError("captured_at must be timezone-aware")
        computed_basis = self.compute_reuse_basis_hash()
        if self.reuse_basis_hash and self.reuse_basis_hash != computed_basis:
            raise ValueError("reuse_basis_hash does not match the functional snapshot payload")
        object.__setattr__(self, "reuse_basis_hash", computed_basis)
        computed = self.compute_input_hash()
        if self.input_hash and self.input_hash != computed:
            raise ValueError("input_hash does not match the functional snapshot payload")
        object.__setattr__(self, "input_hash", computed)

    def reuse_basis_payload(self) -> dict[str, object]:
        """Functional inputs whose equality allows reusing a costly stage.

        It is the whole functional snapshot except ``research_date``: two runs
        of the same Subject version, discovery snapshot, members and frozen
        sources may share expensive stage outputs even when started on
        different days.  Technical identities (run, snapshot and job IDs,
        timestamps, conversations) never participate.  Stage-specific reuse
        rules refine this basis in AW-010 to AW-013.
        """
        return {
            "subject_id": str(self.subject_id),
            "edition_id": str(self.edition_id),
            "subject_version": self.subject_version,
            "subject_title": self.subject_title,
            "subject_tlp": self.subject_tlp.value,
            "selection_decision_id": str(self.selection_decision_id),
            "origin_discovery_subject_id": str(self.origin_discovery_subject_id),
            "canonical_discovery_subject_id": str(self.canonical_discovery_subject_id),
            "discovery_snapshot_id": str(self.discovery_snapshot_id),
            "discovery_snapshot_version": self.discovery_snapshot_version,
            "member_candidate_ids": [
                str(candidate_id) for candidate_id in self.member_candidate_ids
            ],
            "discovery_summary": self.discovery_summary,
            "actor_or_campaign": self.actor_or_campaign,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "publication_language": self.publication_language,
            "core_sources": [source.functional_payload() for source in self.core_sources],
        }

    def functional_payload(self) -> dict[str, object]:
        """Complete deterministic identity of the run input (``input_hash``)."""
        payload = self.reuse_basis_payload()
        payload["research_date"] = self.research_date.isoformat()
        return payload

    @property
    def subject_description(self) -> str:
        """Expose the prompt-facing name for the frozen discovery summary."""
        return self.discovery_summary

    def compute_reuse_basis_hash(self) -> str:
        encoded = json.dumps(
            self.reuse_basis_payload(),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def compute_input_hash(self) -> str:
        encoded = json.dumps(
            self.functional_payload(),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


class ProductionArtifactStage(StrEnum):
    REFERENCES = "references"
    EXTRACTION = "extraction"
    RELEVANCE_PROJECTION = "relevance_projection"
    SYNTHESIS = "synthesis"
    EDITORIAL_ENRICHMENT = "editorial_enrichment"
    PUBLICATION = "publication"


class ProductionArtifactStatus(StrEnum):
    VERIFIED = "verified"
    STALE = "stale"
    NEEDS_REVIEW = "needs_review"


class SynthesisMode(StrEnum):
    """How Q4 obtained the current synthesis artifact."""

    REUSE_EXACT = "reuse_exact"
    REVISE_PREVIOUS = "revise_previous"
    FRESH = "fresh"


@dataclass(slots=True, kw_only=True)
class SourceExtraction:
    """Subject-independent, content-addressed Q2 extraction checkpoint."""

    canonical_url: str
    source_content_sha256: str
    profile: ExtractionProfile
    contract_version: str
    prompt_version: str
    parser_version: str
    verifier_version: str
    source_text_contract_version: str
    model_policy_version: str
    routing_policy_version: str
    profile_policy_version: str = EXTRACTION_PROFILE_POLICY_VERSION
    status: SourceExtractionStatus = SourceExtractionStatus.RUNNING
    canonical_blob_id: UUID | None = None
    raw_blob_id: UUID | None = None
    model_run_id: UUID | None = None
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if not self.canonical_url.strip():
            raise ValueError("A source extraction requires a canonical URL")
        if not re.fullmatch(r"[0-9a-f]{64}", self.source_content_sha256):
            raise ValueError("source_content_sha256 must be a lowercase SHA-256")
        for name, value in (
            ("contract_version", self.contract_version),
            ("prompt_version", self.prompt_version),
            ("parser_version", self.parser_version),
            ("verifier_version", self.verifier_version),
            ("source_text_contract_version", self.source_text_contract_version),
            ("model_policy_version", self.model_policy_version),
            ("routing_policy_version", self.routing_policy_version),
            ("profile_policy_version", self.profile_policy_version),
        ):
            if not value.strip():
                raise ValueError(f"{name} is required")


class AnalystInvestigationStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_REVIEW = "awaiting_review"
    COMPLETED = "completed"
    EXHAUSTED = "exhausted"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AnalystInvestigationStage(StrEnum):
    SEEDS = "seeds"
    FEATURES = "features"
    TOOLING = "tooling"
    INVARIANTS = "invariants"
    PIVOTS = "pivots"
    CORPUS = "corpus"
    DETECTION = "detection"
    NOTE = "note"


class LoopBudgetCategory(StrEnum):
    PIVOT_RUNS = "pivot_runs"
    HITS_ACQUIRED = "hits_acquired"
    NEW_SAMPLES = "new_samples"
    VT_READ_UNITS = "vt_read_units"


@dataclass(slots=True, kw_only=True)
class LoopBudget:
    max_cycles: int = 3
    max_pivot_runs: int = 0
    max_hits_acquired: int = 0
    max_new_samples: int = 0
    max_vt_read_units: int = 0
    consumed_pivot_runs: int = 0
    consumed_hits_acquired: int = 0
    consumed_new_samples: int = 0
    consumed_vt_read_units: int = 0

    def __post_init__(self) -> None:
        values = (
            self.max_cycles,
            self.max_pivot_runs,
            self.max_hits_acquired,
            self.max_new_samples,
            self.max_vt_read_units,
            self.consumed_pivot_runs,
            self.consumed_hits_acquired,
            self.consumed_new_samples,
            self.consumed_vt_read_units,
        )
        if any(value < 0 for value in values) or self.max_cycles < 1:
            raise ValueError("Budget limits must be non-negative and max_cycles must be >= 1")

    def consume(self, category: LoopBudgetCategory, units: int = 1) -> None:
        fields = {
            LoopBudgetCategory.PIVOT_RUNS: ("max_pivot_runs", "consumed_pivot_runs"),
            LoopBudgetCategory.HITS_ACQUIRED: ("max_hits_acquired", "consumed_hits_acquired"),
            LoopBudgetCategory.NEW_SAMPLES: ("max_new_samples", "consumed_new_samples"),
            LoopBudgetCategory.VT_READ_UNITS: ("max_vt_read_units", "consumed_vt_read_units"),
        }
        if units < 1:
            raise ValueError("Budget consumption must be positive")
        try:
            maximum_name, consumed_name = fields[category]
        except KeyError as exc:
            raise ValueError(f"Unknown budget category: {category}") from exc
        if getattr(self, consumed_name) + units > getattr(self, maximum_name):
            raise ValueError(f"Budget exceeded for {category}")
        setattr(self, consumed_name, getattr(self, consumed_name) + units)


@dataclass(slots=True, kw_only=True)
class ProductionRun:
    subject_id: UUID
    edition_id: UUID
    status: ProductionRunStatus = ProductionRunStatus.QUEUED
    current_stage: ProductionStage = ProductionStage.SOURCES
    run_number: int = 1
    # A manual retry is a new pipeline generation, distinct from a worker's
    # technical attempts.  It scopes every side effect identity in the chain.
    pipeline_generation: int = 0
    routing_decision_id: UUID | None = None
    # Frozen when the run starts: a retry after midnight must not shift the
    # boundary used to reject impossible publication dates.
    research_date: date | None = None
    # A deliberate user retry bypasses cross-run reuse for this stage and all
    # downstream costly stages.  Technical retries of the same job keep using
    # the persisted artifact of the same run.
    force_recompute_from_stage: ProductionStage | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_details: dict[str, Any] | None = None
    reconciliation: ProductionSubmissionReconciliation | None = None
    extraction_progress: dict[str, Any] | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.status, ProductionRunStatus):
            raise ValueError("status must be a ProductionRunStatus")
        if not isinstance(self.current_stage, ProductionStage):
            raise ValueError("current_stage must be a ProductionStage")
        if self.run_number < 1 or self.version < 1:
            raise ValueError("run_number and version must be >= 1")
        if self.pipeline_generation < 0:
            raise ValueError("pipeline_generation must be >= 0")
        for field_name, timestamp in (
            ("created_at", self.created_at),
            ("updated_at", self.updated_at),
            ("started_at", self.started_at),
            ("finished_at", self.finished_at),
        ):
            if timestamp is not None and (
                timestamp.tzinfo is None or timestamp.utcoffset() is None
            ):
                raise ValueError(f"{field_name} must be timezone-aware")
        if self.research_date is None:
            # The boundary is frozen at run creation.  In particular, a queued
            # run must not choose a different date when a worker starts it.
            self.research_date = self.created_at.date()

    @staticmethod
    def _timestamp(value: datetime | None, field_name: str) -> datetime:
        timestamp = value or datetime.now(UTC)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware")
        return timestamp

    def start_running(self, *, now: datetime | None = None) -> None:
        if self.status is not ProductionRunStatus.QUEUED:
            raise ValueError("Can only start from QUEUED status")
        self.status = ProductionRunStatus.RUNNING
        self.started_at = self._timestamp(now, "started_at")
        if self.research_date is None:
            raise ValueError("research_date must be frozen before a run starts")
        self.updated_at = self.started_at
        self.version += 1

    def advance_stage(
        self,
        *,
        publication_kind: PublicationKind | None = None,
        now: datetime | None = None,
    ) -> None:
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        # Keep stage transitions owned by the canonical pipeline graph.
        # This local import avoids a cycle: the graph imports enums from here.
        from cti_app.domain.production_pipeline import next_stage

        successor = next_stage(self.current_stage, publication_kind=publication_kind)
        if successor is not None:
            self.current_stage = successor
        self.updated_at = self._timestamp(now, "updated_at")
        self.version += 1

    def set_extraction_progress(
        self,
        progress: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> None:
        """Persist the current compact Q2 source-progress snapshot."""
        self.extraction_progress = progress
        self.updated_at = self._timestamp(now, "updated_at")
        self.version += 1

    def mark_ready(self, *, now: datetime | None = None) -> None:
        """READY implies assembly complete and QA passed."""
        if self.status is ProductionRunStatus.READY:
            return
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        self.status = ProductionRunStatus.READY
        self.finished_at = self._timestamp(now, "finished_at")
        self.updated_at = self.finished_at
        self.version += 1

    def mark_needs_review(
        self,
        *,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        reconciliation: ProductionSubmissionReconciliation | None = None,
        now: datetime | None = None,
    ) -> None:
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        self.status = ProductionRunStatus.NEEDS_REVIEW
        self.error_code = code[:64]
        self.error_message = " ".join(message.replace("\x00", "").split())[:500]
        self.error_details = details
        if code == PRODUCTION_RECONCILIATION_ERROR_CODE:
            self.reconciliation = reconciliation
        else:
            self.reconciliation = None
        self.finished_at = self._timestamp(now, "finished_at")
        self.updated_at = self.finished_at
        self.version += 1

    def mark_failed(
        self,
        *,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        self.status = ProductionRunStatus.FAILED
        self.error_code = code[:64]
        self.error_message = " ".join(message.replace("\x00", "").split())[:500]
        self.error_details = details
        self.finished_at = self._timestamp(now, "finished_at")
        self.updated_at = self.finished_at
        self.version += 1

    def mark_cancelled(self, *, now: datetime | None = None) -> None:
        if self.status is ProductionRunStatus.CANCELLED:
            return
        if self.status not in {
            ProductionRunStatus.QUEUED,
            ProductionRunStatus.RUNNING,
        }:
            raise ValueError("production_run_not_cancellable")
        self.status = ProductionRunStatus.CANCELLED
        self.finished_at = self._timestamp(now, "finished_at")
        self.updated_at = self.finished_at
        self.version += 1

    @property
    def requires_reconciliation(self) -> bool:
        """This run waits for the exact provider answer to be adopted."""
        return requires_submission_reconciliation(self.status, self.error_code, self.reconciliation)

    def retry_from_stage(
        self,
        stage: ProductionStage,
        *,
        now: datetime | None = None,
        force_recompute: bool = True,
    ) -> None:
        """Start a deliberate new pipeline generation at ``stage``.

        Unlike a worker retry, this invalidates the selected stage and its
        downstream outputs.  Callers must validate prerequisites first.
        """
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        # The last fence under the run lock: no retry — of this stage or of an
        # earlier one — may open a new generation while the provider
        # submission of this generation is still unresolved.
        if self.requires_reconciliation:
            raise ProductionReconciliationRequiredError
        if self.status in (ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING):
            raise ValueError("Cannot retry a queued or running production")
        self.status = ProductionRunStatus.RUNNING
        self.current_stage = stage
        self.pipeline_generation += 1
        self.routing_decision_id = None
        if force_recompute:
            self.force_recompute_from_stage = {
                ProductionStage.SOURCES: ProductionStage.REFERENCES,
                ProductionStage.REFERENCES: ProductionStage.REFERENCES,
                ProductionStage.EXTRACTION: ProductionStage.EXTRACTION,
                ProductionStage.RELEVANCE_PROJECTION: ProductionStage.RELEVANCE_PROJECTION,
                ProductionStage.SYNTHESIS: ProductionStage.SYNTHESIS,
                ProductionStage.EDITORIAL_ENRICHMENT: ProductionStage.EDITORIAL_ENRICHMENT,
                ProductionStage.ASSEMBLY: None,
            }[stage]
        else:
            self.force_recompute_from_stage = None
        self.error_code = None
        self.error_message = None
        self.error_details = None
        self.reconciliation = None
        self.finished_at = None
        self.updated_at = self._timestamp(now, "updated_at")
        self.version += 1

    def resume_after_cancellation(
        self,
        stage: ProductionStage,
        *,
        now: datetime | None = None,
    ) -> None:
        """Continue a cancelled run at its first incomplete stage.

        Cancellation only stops the pipeline: it deletes no artifact, no
        archived source and no checkpoint.  Resuming is therefore not a retry —
        nothing is invalidated, ``force_recompute_from_stage`` stays unset, and
        every already produced artifact keeps evidencing its stage.  The
        pipeline generation still advances: the stage jobs of the cancelled
        generation were cancelled with the run, and a resumed stage must not
        collide with their idempotency keys.

        Callers pick ``stage`` from the artifacts that really exist; the domain
        only guarantees the transition itself.
        """
        if self.status is not ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_not_resumable")
        # An unresolved submission must be reconciled before anything resumes,
        # or the resume could duplicate a provider request. A run cancelled
        # while RUNNING after its answer was adopted still carries that
        # identity; the exact ModelRun is archived as succeeded, so the identity
        # is spent and the resumed stage reuses it instead of resubmitting.
        if self.reconciliation is not None:
            if self.reconciliation.output_sha256 is None:
                raise ProductionReconciliationRequiredError
            self.reconciliation = None
        self.status = ProductionRunStatus.RUNNING
        self.current_stage = stage
        self.pipeline_generation += 1
        self.routing_decision_id = None
        self.force_recompute_from_stage = None
        self.error_code = None
        self.error_message = None
        self.error_details = None
        self.finished_at = None
        self.updated_at = self._timestamp(now, "updated_at")
        self.version += 1

    def adopt_reconciliation_output(
        self,
        *,
        output_sha256: str,
        provenance: str,
        bridge_response_id: str | None = None,
    ) -> None:
        """Record the exact adopted bytes without changing pipeline generation."""
        if self.reconciliation is None:
            raise ValueError("production_reconciliation_missing")
        self.reconciliation = ProductionSubmissionReconciliation(
            production_run_id=self.reconciliation.production_run_id,
            model_run_id=self.reconciliation.model_run_id,
            stage=self.reconciliation.stage,
            bridge_response_id=bridge_response_id or self.reconciliation.bridge_response_id,
            bridge_request_id=self.reconciliation.bridge_request_id,
            submission_state=self.reconciliation.submission_state,
            phase=self.reconciliation.phase,
            output_sha256=output_sha256,
            provenance=provenance,
        )

    def resume_reconciled(self, *, expected_stage: ProductionStage) -> None:
        """Resume this exact generation after its archived ModelRun was adopted."""
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        if self.current_stage is not expected_stage:
            raise ValueError("production_reconciliation_stage_changed")
        if self.reconciliation is None or self.reconciliation.stage is not expected_stage:
            raise ValueError("production_reconciliation_identity_mismatch")
        if self.reconciliation.output_sha256 is None:
            raise ValueError("production_reconciliation_output_missing")
        if self.status is ProductionRunStatus.RUNNING and self.error_code is None:
            return
        if self.status is not ProductionRunStatus.NEEDS_REVIEW:
            raise ValueError("production_reconciliation_run_not_reviewable")
        if self.error_code != PRODUCTION_RECONCILIATION_ERROR_CODE:
            raise ValueError("production_reconciliation_error_changed")
        self.status = ProductionRunStatus.RUNNING
        self.error_code = None
        self.error_message = None
        self.error_details = None
        self.finished_at = None
        self.updated_at = datetime.now(UTC)
        self.version += 1

    def resume_after_routing_decision(self, *, expected_decision_id: UUID) -> None:
        """Resume the stopped relevance stage in the same generation after routing clears."""
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        if self.status is ProductionRunStatus.RUNNING and self.error_code is None:
            if self.routing_decision_id != expected_decision_id:
                raise ValueError("production_routing_decision_changed")
            # Claim a fenced dispatch-recovery attempt. If the process dies
            # after this commit, a caller can reload the new version and try
            # again; concurrent calls with the old version cannot both enqueue.
            self.updated_at = datetime.now(UTC)
            self.version += 1
            return
        if self.status is not ProductionRunStatus.NEEDS_REVIEW:
            raise ValueError("production_routing_run_not_reviewable")
        if self.error_code != PRODUCTION_ROUTING_REVIEW_ERROR_CODE:
            raise ValueError("production_routing_review_reason_changed")
        if self.current_stage is not ProductionStage.RELEVANCE_PROJECTION:
            raise ValueError("production_routing_resume_stage_changed")
        if self.routing_decision_id != expected_decision_id:
            raise ValueError("production_routing_decision_changed")
        self.status = ProductionRunStatus.RUNNING
        self.error_code = None
        self.error_message = None
        self.error_details = None
        self.finished_at = None
        self.updated_at = datetime.now(UTC)
        self.version += 1

    def release_reconciliation(
        self,
        *,
        expected_stage: ProductionStage,
        reason: str = "bridge_run_unavailable",
        message: str = "Le bridge n'a produit aucune réponse récupérable.",
        now: datetime | None = None,
    ) -> None:
        """Close an unavailable provider submission before opening a retry.

        This is deliberately distinct from ``retry_from_stage``: the retry
        fence remains intact until the bridge has made a terminal, negative
        decision.  Callers must invoke this transition first, then use the
        ordinary retry path to allocate the next pipeline generation.
        """
        if self.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        if self.current_stage is not expected_stage:
            raise ValueError("production_reconciliation_stage_changed")
        if not self.requires_reconciliation:
            return
        self.status = ProductionRunStatus.NEEDS_REVIEW
        self.error_code = reason[:64]
        self.error_message = " ".join(message.replace("\x00", "").split())[:500]
        self.error_details = None
        self.reconciliation = None
        self.finished_at = self._timestamp(now, "finished_at")
        self.updated_at = self.finished_at
        self.version += 1


@dataclass(slots=True, kw_only=True)
class ProductionArtifact:
    """Immutable artifact produced during a production stage."""

    production_run_id: UUID
    subject_id: UUID
    stage: ProductionArtifactStage
    version: int
    input_hash: str  # SHA-256
    status: ProductionArtifactStatus = ProductionArtifactStatus.VERIFIED
    raw_blob_id: UUID | None = None
    canonical_blob_id: UUID | None = None
    rendered_blob_id: UUID | None = None
    model_run_id: UUID | None = None
    conversation_turn_id: UUID | None = None
    reused_from_artifact_id: UUID | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if self.version < 1:
            raise ValueError("version must be >= 1")
        if len(self.input_hash) != 64 or any(c not in "0123456789abcdef" for c in self.input_hash):
            raise ValueError("input_hash must be lowercase SHA-256")
        if self.stage is ProductionArtifactStage.PUBLICATION and self.rendered_blob_id is not None:
            raise ValueError("PUBLICATION artifacts carry no rendered blob")


_PRODUCTION_REPAIR_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_PRODUCTION_REPAIR_REASON_LENGTH = 500


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductionRepairCorrection:
    """Immutable replacement payload attached to one REPLACE decision.

    The value itself lives in the content-addressed blob store.  The row only
    carries its immutable identity and the provenance needed to re-project it;
    in particular, no preview or truncated copy is part of this entity.
    """

    edition_id: UUID
    subject_id: UUID
    production_run_id: UUID
    original_repair_key: str
    artifact_type: str
    source_id: str
    source_url: str
    replacement_value_sha256: str
    replacement_payload_blob_id: UUID
    actor_id: str
    verification_state: ProductionRepairVerificationState
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: UUID = field(default_factory=uuid4)

    def __post_init__(self) -> None:
        if not _PRODUCTION_REPAIR_KEY_RE.fullmatch(self.original_repair_key):
            raise ValueError("original_repair_key must be a lowercase SHA-256")
        if not self.artifact_type.strip():
            raise ValueError("artifact_type must not be empty")
        if not self.source_id.strip() or not self.source_url.strip():
            raise ValueError("A production repair correction requires source identity")
        if not _PRODUCTION_REPAIR_KEY_RE.fullmatch(self.replacement_value_sha256):
            raise ValueError("replacement_value_sha256 must be a lowercase SHA-256")
        if not self.actor_id.strip():
            raise ValueError("actor_id must not be empty")
        try:
            state = ProductionRepairVerificationState(self.verification_state)
        except ValueError as exc:
            raise ValueError("Unknown production repair verification state") from exc
        object.__setattr__(self, "verification_state", state)
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductionRepairDecision:
    """One immutable human decision attached to a stable repair identity."""

    edition_id: UUID
    subject_id: UUID
    production_run_id: UUID
    observed_artifact_id: UUID
    observed_pipeline_generation: int
    repair_key: str
    issue_kind: ProductionRepairIssueKind
    action: ProductionRepairAction
    actor_id: str
    reason: str | None = None
    source_criticality: ProductionSourceCriticality | None = None
    criticality_reason: ProductionSourceCriticalityReason | None = None
    failure_code: str | None = None
    criticality_policy_version: str | None = None
    correction_id: UUID | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: UUID = field(default_factory=uuid4)

    def __post_init__(self) -> None:
        try:
            issue_kind = ProductionRepairIssueKind(self.issue_kind)
            action = ProductionRepairAction(self.action)
        except ValueError as exc:
            raise ValueError("Unknown production repair issue kind or action") from exc
        object.__setattr__(self, "issue_kind", issue_kind)
        object.__setattr__(self, "action", action)
        if self.source_criticality is not None:
            object.__setattr__(
                self, "source_criticality", ProductionSourceCriticality(self.source_criticality)
            )
        if self.criticality_reason is not None:
            object.__setattr__(
                self,
                "criticality_reason",
                ProductionSourceCriticalityReason(self.criticality_reason),
            )
        for field_name in ("failure_code", "criticality_policy_version"):
            value = getattr(self, field_name)
            if value is not None:
                normalized = value.strip()
                if not normalized:
                    raise ValueError(f"{field_name} must not be empty")
                object.__setattr__(self, field_name, normalized)

        if (self.source_criticality is None) != (self.criticality_reason is None):
            raise ValueError("source criticality and its reason must be recorded together")
        if self.source_criticality is not None and self.criticality_policy_version is None:
            raise ValueError("source criticality requires its policy version")

        if self.observed_pipeline_generation < 0:
            raise ValueError("observed_pipeline_generation must be >= 0")
        if not _PRODUCTION_REPAIR_KEY_RE.fullmatch(self.repair_key):
            raise ValueError("repair_key must be a lowercase SHA-256")
        actor_id = self.actor_id.strip()
        if not actor_id:
            raise ValueError("actor_id must not be empty")
        object.__setattr__(self, "actor_id", actor_id)

        normalized_reason = self.reason.strip() if self.reason is not None else None
        if normalized_reason == "":
            normalized_reason = None
        if normalized_reason is not None and len(normalized_reason) > (
            MAX_PRODUCTION_REPAIR_REASON_LENGTH
        ):
            raise ValueError("reason is too long")
        object.__setattr__(self, "reason", normalized_reason)

        if (
            issue_kind is ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED
            and action is (ProductionRepairAction.CONTINUE_WITHOUT_SOURCE)
            and (
                normalized_reason is None
                or self.source_criticality is None
                or self.criticality_reason is None
                or self.failure_code is None
                or self.criticality_policy_version is None
            )
        ):
            raise ValueError(
                "Source extraction failure decisions require an analyst reason and diagnostic"
            )

        compatible = (
            (
                issue_kind
                in {
                    ProductionRepairIssueKind.REJECTED_INDICATOR,
                    ProductionRepairIssueKind.REJECTED_RULE,
                }
                and action
                in {
                    ProductionRepairAction.INCLUDE,
                    ProductionRepairAction.EXCLUDE,
                    ProductionRepairAction.REPLACE,
                }
            )
            or (
                issue_kind is ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED
                and action is ProductionRepairAction.CONTINUE_WITHOUT_SOURCE
            )
            or (
                issue_kind is ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED
                and action is ProductionRepairAction.CONTINUE_WITHOUT_SOURCE
            )
        )
        if not compatible:
            raise ValueError("Production repair action is incompatible with issue kind")
        if (action is ProductionRepairAction.REPLACE) != (self.correction_id is not None):
            raise ValueError("REPLACE decisions require exactly one immutable correction")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductionReuseInvalidation:
    """Append-only operator request that limits future cross-run reuse."""

    edition_id: UUID
    subject_id: UUID
    from_stage: ProductionStage
    actor_id: str
    correlation_id: str
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: UUID = field(default_factory=uuid4)

    def __post_init__(self) -> None:
        if self.from_stage not in {
            ProductionStage.REFERENCES,
            ProductionStage.EXTRACTION,
            ProductionStage.RELEVANCE_PROJECTION,
            ProductionStage.SYNTHESIS,
            ProductionStage.EDITORIAL_ENRICHMENT,
        }:
            raise ValueError("Production reuse invalidation must start at a costly stage")
        if not self.actor_id.strip():
            raise ValueError("Production reuse invalidation requires an actor")
        if not self.correlation_id.strip():
            raise ValueError("Production reuse invalidation requires a correlation id")
        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")


class ProseAuthority(StrEnum):
    """Immutable authority over publishable prose (ADR-0011 D4).

    ``legacy`` preserves the deprecated pre-M24 behaviour for investigations
    that already existed.  ``bridge_only`` requires verified Bridge provenance
    for every publishable writer and is fixed when the investigation row is
    inserted; it is never a request-time downgrade target.
    """

    LEGACY = "legacy"
    BRIDGE_ONLY = "bridge_only"


class ProseAuthorityModeError(ValueError):
    """Typed refusal for the forbidden ``bridge_only`` + ``BRIDGE_LED`` pair."""

    code = "bridge_only_requires_operator_led"


def require_prose_authority_mode(
    prose_authority: ProseAuthority, execution_mode: InvestigationExecutionMode
) -> None:
    """Refuse a Bridge-led loop on an investigation whose prose is Bridge-only."""
    if not isinstance(prose_authority, ProseAuthority):
        raise TypeError("prose_authority must use ProseAuthority")
    if not isinstance(execution_mode, InvestigationExecutionMode):
        raise TypeError("execution_mode must use InvestigationExecutionMode")
    if (
        prose_authority is ProseAuthority.BRIDGE_ONLY
        and execution_mode is not InvestigationExecutionMode.OPERATOR_LED
    ):
        raise ProseAuthorityModeError("A bridge_only investigation requires operator_led execution")


@dataclass(slots=True, kw_only=True)
class AnalystInvestigation:
    production_run_id: UUID
    subject_id: UUID
    synthesis_artifact_id: UUID
    budget: LoopBudget
    status: AnalystInvestigationStatus = AnalystInvestigationStatus.QUEUED
    current_stage: AnalystInvestigationStage = AnalystInvestigationStage.SEEDS
    cycle_number: int = 1
    input_pack_blob_id: UUID | None = None
    input_sha256: str | None = None
    pivot_conversation_id: UUID | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    prose_authority: ProseAuthority = ProseAuthority.LEGACY
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.prose_authority, ProseAuthority):
            raise TypeError("prose_authority must use ProseAuthority")
        if self.version < 1 or self.cycle_number < 1:
            raise ValueError("version and cycle_number must be >= 1")
        if (self.input_pack_blob_id is None) != (self.input_sha256 is None):
            raise ValueError("input pack blob and SHA-256 must be supplied together")
        if self.input_sha256 and (
            len(self.input_sha256) != 64
            or any(char not in "0123456789abcdef" for char in self.input_sha256)
        ):
            raise ValueError("input_sha256 must be lowercase SHA-256")

    @classmethod
    def from_verified_synthesis(
        cls, *, synthesis: ProductionArtifact, budget: LoopBudget, **kwargs: Any
    ) -> AnalystInvestigation:
        if (
            synthesis.stage is not ProductionArtifactStage.SYNTHESIS
            or synthesis.status is not ProductionArtifactStatus.VERIFIED
        ):
            raise ValueError("Analyst investigation requires a verified SYNTHESIS artifact")
        if (
            kwargs.get("production_run_id", synthesis.production_run_id)
            != synthesis.production_run_id
        ):
            raise ValueError("Synthesis artifact must belong to the production run")
        if kwargs.get("subject_id", synthesis.subject_id) != synthesis.subject_id:
            raise ValueError("Synthesis artifact must belong to the subject")
        return cls(
            production_run_id=synthesis.production_run_id,
            subject_id=synthesis.subject_id,
            synthesis_artifact_id=synthesis.id,
            budget=budget,
            **kwargs,
        )

    def start(self, *, now: datetime | None = None) -> None:
        if self.status is not AnalystInvestigationStatus.QUEUED:
            raise ValueError("Can only start a queued investigation")
        self.status = AnalystInvestigationStatus.RUNNING
        self.started_at = now or datetime.now(UTC)
        self._bump(self.started_at)

    def advance_stage(self, *, now: datetime | None = None) -> None:
        stages = tuple(AnalystInvestigationStage)
        index = stages.index(self.current_stage)
        if index + 1 < len(stages):
            self.current_stage = stages[index + 1]
        self._bump(now)

    def consume_budget(
        self,
        category: LoopBudgetCategory,
        units: int = 1,
        *,
        now: datetime | None = None,
    ) -> None:
        self.budget.consume(category, units)
        self._bump(now)

    def record_turn(self, *, progress: bool, now: datetime | None = None) -> bool:
        """Record one Bridge turn and report whether its configured turn budget is spent.

        `progress` describes any verified gain (including infection-chain,
        network, or claim-verification evidence); it is intentionally not
        coupled to sample qualification or a stage transition.  The separate
        working state owns the no-progress streak and stop reason.
        """
        if self.status is not AnalystInvestigationStatus.RUNNING:
            raise ValueError("Only a running investigation can record a turn")
        if not isinstance(progress, bool):
            raise TypeError("progress must be a boolean")
        if self.cycle_number < self.budget.max_cycles:
            self.cycle_number += 1
        self._bump(now)
        return self.cycle_number >= self.budget.max_cycles

    def finish_cycle(self, *, validated_new_members: int, now: datetime | None = None) -> None:
        """Compatibility wrapper; lack of a new corpus member never exhausts work."""
        if validated_new_members < 0:
            raise ValueError("validated_new_members must be non-negative")
        self.record_turn(progress=validated_new_members > 0, now=now)

    def conclude(self, reason: Any, *, now: datetime | None = None) -> None:
        """Project the typed agent stop decision onto the persisted legacy status."""
        from cti_app.domain.investigation_state import StopReason

        if not isinstance(reason, StopReason):
            raise TypeError("reason must use StopReason")
        if (
            reason is StopReason.AGENT_FINISHED
            and self.status is AnalystInvestigationStatus.COMPLETED
        ):
            return
        if (
            reason is StopReason.USER_INTERRUPT
            and self.status is AnalystInvestigationStatus.CANCELLED
        ):
            return
        if (
            reason in {StopReason.PERMISSION_REQUIRED, StopReason.SUBMISSION_NEEDS_REVIEW}
            and self.status is AnalystInvestigationStatus.AWAITING_REVIEW
        ):
            return
        non_exhaustion_reasons = {
            StopReason.AGENT_FINISHED,
            StopReason.USER_INTERRUPT,
            StopReason.PERMISSION_REQUIRED,
            StopReason.SUBMISSION_NEEDS_REVIEW,
        }
        if (
            reason not in non_exhaustion_reasons
            and self.status is AnalystInvestigationStatus.EXHAUSTED
        ):
            return
        if reason is StopReason.AGENT_FINISHED:
            self.complete(now=now)
        elif reason is StopReason.USER_INTERRUPT:
            self.cancel(now=now)
        elif reason in {StopReason.PERMISSION_REQUIRED, StopReason.SUBMISSION_NEEDS_REVIEW}:
            self.await_review(now=now)
        else:
            if self.status not in (
                AnalystInvestigationStatus.RUNNING,
                AnalystInvestigationStatus.AWAITING_REVIEW,
            ):
                raise ValueError("Only an active investigation can conclude")
            self.status = AnalystInvestigationStatus.EXHAUSTED
            self.finished_at = now or datetime.now(UTC)
            self._bump(self.finished_at)

    def await_review(self, *, now: datetime | None = None) -> None:
        if self.status is not AnalystInvestigationStatus.RUNNING:
            raise ValueError("Only a running investigation can await review")
        self.status = AnalystInvestigationStatus.AWAITING_REVIEW
        self._bump(now)

    def complete(self, *, now: datetime | None = None) -> None:
        if self.status not in (
            AnalystInvestigationStatus.RUNNING,
            AnalystInvestigationStatus.AWAITING_REVIEW,
        ):
            raise ValueError("Only an active investigation can complete")
        self.status = AnalystInvestigationStatus.COMPLETED
        self.finished_at = now or datetime.now(UTC)
        self._bump(self.finished_at)

    def fail_technical(self, *, now: datetime | None = None) -> None:
        if self.status not in (
            AnalystInvestigationStatus.RUNNING,
            AnalystInvestigationStatus.AWAITING_REVIEW,
        ):
            raise ValueError("Only an active investigation can fail")
        self.status = AnalystInvestigationStatus.FAILED
        self.finished_at = now or datetime.now(UTC)
        self._bump(self.finished_at)

    def cancel(self, *, now: datetime | None = None) -> None:
        self.status = AnalystInvestigationStatus.CANCELLED
        self.finished_at = now or datetime.now(UTC)
        self._bump(self.finished_at)

    def _bump(self, now: datetime | None = None) -> None:
        self.updated_at = now or datetime.now(UTC)
        self.version += 1


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalystInputPack:
    investigation_id: UUID
    blob_id: UUID
    sha256: str
    schema_version: str
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if len(self.sha256) != 64 or any(c not in "0123456789abcdef" for c in self.sha256):
            raise ValueError("sha256 must be lowercase SHA-256")


class SampleAcquisitionReason(StrEnum):
    """Why bytes were pulled from VirusTotal for the investigation.

    `HIT_REVIEW` is reachable from the domain/service today, but the API
    only exposes it starting at a later batch; nothing here anticipates
    that endpoint.
    """

    SEED = "seed"
    HIT_REVIEW = "hit_review"


class SampleAcquisitionOutcome(StrEnum):
    SUCCESS = "success"
    ERROR = "error"


class SampleAcquisitionDispatchState(StrEnum):
    PREPARED = "PREPARED"
    SUBMISSION_IN_PROGRESS = "SUBMISSION_IN_PROGRESS"
    COMPLETED = "COMPLETED"
    DEFINITIVELY_NOT_SUBMITTED = "DEFINITIVELY_NOT_SUBMITTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True, slots=True, kw_only=True)
class SampleAcquisitionDispatchAttempt:
    """Durable pre-send identity for one hash-acquisition workflow."""

    investigation_id: UUID
    association_id: UUID
    operation_key: str
    requested_hash: str
    hash_family: str
    reason: SampleAcquisitionReason
    invocation_id: UUID | None = None
    state: SampleAcquisitionDispatchState = SampleAcquisitionDispatchState.PREPARED
    version: int = 1
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if not _ACQUISITION_HASH_RE.fullmatch(self.requested_hash):
            raise ValueError("requested_hash must be a lowercase MD5, SHA-1, or SHA-256")
        if self.hash_family not in ("md5", "sha1", "sha256"):
            raise ValueError("hash_family must be md5, sha1, or sha256")
        if not self.operation_key.strip() or len(self.operation_key) > 255:
            raise ValueError("operation_key must be non-empty and bounded")
        if self.version < 1:
            raise ValueError("version must be positive")
        if self.created_at.tzinfo is None or self.updated_at.tzinfo is None:
            raise ValueError("dispatch timestamps must be timezone-aware")


_ACQUISITION_HASH_RE = re.compile(r"^(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})$")


@dataclass(frozen=True, slots=True, kw_only=True)
class SampleAcquisitionAttempt:
    """Append-only, investigation-scoped ledger entry for one VT byte pull.

    A prior `SUCCESS` row for the same `(investigation_id, requested_hash)`
    pair is the canonical replay marker: finding one means no budget is
    consumed and no network call is made.  The DB enforces at most one such
    row per pair (see the 0005 migration); this dataclass only enforces the
    shape of a single row.
    """

    investigation_id: UUID
    requested_hash: str
    hash_family: str
    reason: SampleAcquisitionReason
    outcome: SampleAcquisitionOutcome
    sample_id: UUID | None = None
    error_code: str | None = None
    dispatch_attempt_id: UUID | None = None
    id: UUID = field(default_factory=uuid4)
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if not _ACQUISITION_HASH_RE.fullmatch(self.requested_hash):
            raise ValueError("requested_hash must be a lowercase MD5, SHA-1, or SHA-256")
        if self.hash_family not in ("md5", "sha1", "sha256"):
            raise ValueError("hash_family must be md5, sha1, or sha256")
        if self.outcome is SampleAcquisitionOutcome.SUCCESS and self.sample_id is None:
            raise ValueError("a successful acquisition must reference a sample")
        if self.outcome is SampleAcquisitionOutcome.ERROR and not self.error_code:
            raise ValueError("a failed acquisition must record an error_code")
        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")


class ProductionBatchStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    COMPLETED_WITH_ISSUES = "completed_with_issues"
    CANCELLED = "cancelled"


class ProductionBatchCancellationConflictError(ValueError):
    """Raised when a terminal production batch cannot be cancelled."""

    code = "production_batch_not_cancellable"

    def __init__(self, status: ProductionBatchStatus) -> None:
        self.status = status
        super().__init__(f"Production batch in {status.value} status cannot be cancelled")


class ProductionBatchRecoveryConflictError(ValueError):
    """Raised when a batch cannot be reopened for a Review-time recovery."""

    code = "production_batch_not_recoverable"

    def __init__(self, status: ProductionBatchStatus) -> None:
        self.status = status
        super().__init__(f"Production batch in {status.value} status cannot be reopened")


class ProductionBatchPauseConflictError(ValueError):
    """Raised when a terminal batch cannot be paused or resumed."""

    def __init__(self, code: str, status: ProductionBatchStatus) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


def production_batch_request_fingerprint(
    edition_id: UUID, ordered_subject_ids: Sequence[UUID]
) -> str:
    """Fingerprint the exact ordered batch request payload."""
    material = f"{edition_id.hex}|" + "|".join(subject_id.hex for subject_id in ordered_subject_ids)
    return hashlib.sha256(material.encode("ascii")).hexdigest()


_PRODUCTION_BATCH_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(slots=True, kw_only=True)
class EditionProductionBatch:
    edition_id: UUID
    status: ProductionBatchStatus
    idempotency_key: str = "legacy"
    request_fingerprint: str = "0" * 64
    actor_id: str = "system"
    correlation_id: str = "-"
    phase: ProductionBatchPhase = ProductionBatchPhase.INITIAL
    next_dispatch_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    finished_at: datetime | None = None
    paused_at: datetime | None = None
    paused_by: str | None = None
    id: UUID = field(default_factory=uuid4)
    version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.status, ProductionBatchStatus):
            self.status = ProductionBatchStatus(str(self.status))
        if not isinstance(self.phase, ProductionBatchPhase):
            self.phase = ProductionBatchPhase(str(self.phase))
        if not self.idempotency_key.strip() or len(self.idempotency_key) > 255:
            raise ValueError("idempotency_key must be non-empty and at most 255 characters")
        if not _PRODUCTION_BATCH_FINGERPRINT_RE.fullmatch(self.request_fingerprint):
            raise ValueError("request_fingerprint must be 64 lowercase hexadecimal characters")
        if not self.actor_id.strip() or len(self.actor_id) > 255:
            raise ValueError("actor_id must be non-empty and at most 255 characters")
        if not self.correlation_id.strip() or len(self.correlation_id) > 128:
            raise ValueError("correlation_id must be non-empty and at most 128 characters")
        if self.paused_by is not None and (not self.paused_by.strip() or len(self.paused_by) > 255):
            raise ValueError("paused_by must be non-empty and at most 255 characters")
        if (self.paused_at is None) != (self.paused_by is None):
            raise ValueError("paused_at and paused_by must be supplied together")

    def start(self, *, now: datetime | None = None) -> None:
        if self.status is not ProductionBatchStatus.QUEUED:
            raise ValueError("Can only start from queued status")
        self.status = ProductionBatchStatus.RUNNING
        self.started_at = now or datetime.now(UTC)
        self.version += 1

    def finish(self, *, completed_with_issues: bool = False, now: datetime | None = None) -> None:
        if self.status is not ProductionBatchStatus.RUNNING:
            raise ValueError("Can only finish from running status")
        self.status = (
            ProductionBatchStatus.COMPLETED_WITH_ISSUES
            if completed_with_issues
            else ProductionBatchStatus.COMPLETED
        )
        self.finished_at = now or datetime.now(UTC)
        self.version += 1

    def pause(self, *, actor_id: str, now: datetime | None = None) -> bool:
        if self.status is ProductionBatchStatus.PAUSED:
            return False
        if self.status not in {ProductionBatchStatus.QUEUED, ProductionBatchStatus.RUNNING}:
            raise ProductionBatchPauseConflictError("production_batch_not_pausable", self.status)
        if not actor_id.strip() or len(actor_id) > 255:
            raise ValueError("paused_by must be non-empty and at most 255 characters")
        self.status = ProductionBatchStatus.PAUSED
        self.paused_at = now or datetime.now(UTC)
        self.paused_by = actor_id
        self.version += 1
        return True

    def resume(self, *, now: datetime | None = None) -> bool:
        if self.status in {ProductionBatchStatus.QUEUED, ProductionBatchStatus.RUNNING}:
            return False
        if self.status is not ProductionBatchStatus.PAUSED:
            raise ProductionBatchPauseConflictError("production_batch_not_resumable", self.status)
        # A batch paused before its initial dispatch must remain queued so its
        # first run follows the same start transition as a newly-created batch.
        self.status = (
            ProductionBatchStatus.RUNNING
            if self.started_at is not None
            else ProductionBatchStatus.QUEUED
        )
        self.version += 1
        return True

    def cancel(self, *, now: datetime | None = None) -> bool:
        if self.status is ProductionBatchStatus.CANCELLED:
            return False
        if self.status in {
            ProductionBatchStatus.COMPLETED,
            ProductionBatchStatus.COMPLETED_WITH_ISSUES,
        }:
            raise ProductionBatchCancellationConflictError(self.status)
        if self.status not in {
            ProductionBatchStatus.QUEUED,
            ProductionBatchStatus.RUNNING,
            ProductionBatchStatus.PAUSED,
        }:
            raise ProductionBatchCancellationConflictError(self.status)
        self.status = ProductionBatchStatus.CANCELLED
        self.next_dispatch_at = None
        self.finished_at = now or datetime.now(UTC)
        self.version += 1
        return True

    def schedule_next_dispatch(self, dispatch_at: datetime) -> None:
        if dispatch_at.tzinfo is None or dispatch_at.utcoffset() is None:
            raise ValueError("dispatch_at must be timezone-aware")
        self.next_dispatch_at = dispatch_at
        self.version += 1

    def clear_next_dispatch(self) -> None:
        if self.next_dispatch_at is not None:
            self.next_dispatch_at = None
            self.version += 1

    def enter_recovery(self) -> None:
        if self.status is not ProductionBatchStatus.RUNNING:
            raise ValueError("Can only enter recovery from a running batch")
        self.phase = ProductionBatchPhase.RECOVERY
        self.version += 1

    def enter_review(self) -> None:
        self.phase = ProductionBatchPhase.REVIEW
        self.next_dispatch_at = None
        self.version += 1

    def open_review_recovery(self, *, now: datetime | None = None) -> bool:
        """Reopen a finished batch so one reviewed article can run again.

        A production batch is the serialization point for dispatch: every
        fence only lets a QUEUED or RUNNING batch move a subject forward.  An
        operator correcting one article from Review therefore needs the batch
        to be dispatchable again, without reopening the whole edition in
        production.  This is that explicit transition, and it is the only way
        back out of a finished batch.

        ``CANCELLED`` stays an absolute barrier: a compensated batch is never
        reopened.  A batch that is already dispatchable is left untouched, so
        an ordinary retry during initial production keeps its own phase.

        Returns whether the batch actually changed.
        """
        if self.status is ProductionBatchStatus.CANCELLED:
            raise ProductionBatchRecoveryConflictError(self.status)
        if self.status is ProductionBatchStatus.PAUSED:
            raise ProductionBatchRecoveryConflictError(self.status)
        if self.status in {ProductionBatchStatus.QUEUED, ProductionBatchStatus.RUNNING}:
            return False
        self.status = ProductionBatchStatus.RUNNING
        self.phase = ProductionBatchPhase.REVIEW
        self.next_dispatch_at = None
        self.finished_at = None
        self.started_at = self.started_at or now or datetime.now(UTC)
        self.version += 1
        return True


@dataclass(slots=True, kw_only=True)
class EditionProductionBatchItem:
    batch_id: UUID
    subject_id: UUID
    production_run_id: UUID
    position: int
    auto_recovery_count: int = 0
    verified_reemission_count: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    id: UUID = field(default_factory=uuid4)

    def __post_init__(self) -> None:
        if self.position < 1:
            raise ValueError("position must be >= 1")
        if self.auto_recovery_count not in (0, 1):
            raise ValueError("auto_recovery_count must be between 0 and 1")
        if self.verified_reemission_count not in (0, 1, 2):
            raise ValueError("verified_reemission_count must be between 0 and 2")
