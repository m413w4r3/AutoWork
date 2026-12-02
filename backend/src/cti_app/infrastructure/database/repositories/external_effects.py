"""PostgreSQL claim store for serialized external-effect consumption."""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import unquote
from uuid import UUID, uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from cti_app.application.blob_storage import BlobStore
from cti_app.application.external_effects import (
    VIRUSTOTAL_OBSERVATION_SOURCE,
    VT_PASSIVE_READ_ARCHIVE_FAILURE_OUTCOME_CODES,
    VT_PASSIVE_READ_FAMILIES,
    ConsumeCommitted,
    ConsumePolicyContext,
    ConsumeRefused,
    ConsumeResult,
    ExistingClaim,
    ExternalEffectClaim,
    ExternalEffectPolicyGuard,
    ExternalObservationHashPolicy,
    NoSubmissionProofKind,
    ReuseDecision,
    _CoordinatorNoHandoffProof,
    _NoHandoffProofVerifier,
    advisor_disclosure_policy,
    bridge_may_cite_provider_report_hash_without_sample,
    bridge_provider_report_requires_blob,
    bridge_provider_report_samples_conflict,
    bridge_refusal_action_for_object_type,
    external_effect_may_resolve_bridge_vt_report,
    external_effect_source_do_not_submit_blocks,
    external_effect_source_restriction_reason,
    external_effect_vt_file_hash_read,
    external_observation_hash_policy,
    matching_bridge_provider_report_hashes,
    osint_vt_search_may_cite_unassociated_observation_hash,
    resolve_bridge_vt_file_report_hashes,
    sample_disclosure_restriction_sources,
    validate_external_observation_hash,
)
from cti_app.application.investigation_advisor_tools import ADVISOR_SCHEMA_VERSION
from cti_app.application.investigation_consultations import (
    ADVISOR_RESPONSE_OBJECT_TYPE,
    ADVISOR_RESPONSE_SOURCE,
)
from cti_app.application.virustotal_evidence import (
    MAX_VT_CANONICAL_EVIDENCE_BYTES,
    VT_RELATIONSHIP_HASH_GROUNDING_FAMILIES,
    requested_vt_file_hash,
    vt_observation_anchors_hash,
)
from cti_app.domain.blobs import BlobDescriptor
from cti_app.domain.external_effects import (
    ADVISOR_CONSULTATION_CLAIM_FAMILIES,
    EffectClaimState,
    EvidenceReference,
    ExternalEffectAuthority,
    ExternalEffectAuthorityKind,
    ExternalEffectUseKind,
    PreparedExternalRequest,
    canonical_json_bytes,
    invocation_arguments_digest,
    normalize_credential_parameter_name,
    occurrence_sha256,
    validate_persistable_reference,
    validate_prepared_request,
)
from cti_app.domain.external_effects import (
    effect_key as compute_effect_key,
)
from cti_app.domain.investigation import BudgetReservationStatus, EvidenceKind
from cti_app.domain.model_runs import ModelBackend, ModelRunStatus, ModelSubmissionState
from cti_app.domain.production import SampleAcquisitionDispatchState
from cti_app.infrastructure.database.models.core import (
    BlobRow,
    SampleRow,
    SourceDocumentRow,
    SubjectRow,
)
from cti_app.infrastructure.database.models.external_effects import (
    ExternalEffectAcquisitionDispatchRow,
    ExternalEffectClaimRow,
    ExternalEffectUseRow,
)
from cti_app.infrastructure.database.models.investigation import (
    EvidenceObservationRow,
    InvestigationBudgetReservationAmountRow,
    InvestigationBudgetReservationRow,
    InvestigationEnvelopeRow,
    InvestigationWorkingStateRow,
    SampleAssociationRow,
    ToolInvocationRow,
)
from cti_app.infrastructure.database.models.model_execution import (
    ModelConversationRow,
    ModelConversationTurnRow,
    ModelRunRow,
)
from cti_app.infrastructure.database.models.production import (
    AnalystInvestigationRow,
    SampleAcquisitionAttemptRow,
    SampleAcquisitionDispatchAttemptRow,
)
from cti_app.infrastructure.database.models.retrohunt import RetrohuntReservationRow
from cti_app.infrastructure.database.repositories.investigation import (
    _budget_from_payload,
    _budget_to_payload,
)


class _ConsumeDenied(Exception):
    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _observation_refusal_detail(observation: EvidenceObservationRow) -> str:
    """Return a bounded, hash-content-free Bridge refusal detail code."""
    observation_id = observation.id.hex if isinstance(observation.id, UUID) else "unknown"
    object_type = observation.object_type
    source = observation.source
    object_id = observation.object_id
    safe_type = (
        re.sub(r"[^A-Za-z0-9_.-]", "_", object_type)[:16]
        if isinstance(object_type, str) and object_type
        else "unknown"
    )
    safe_source = (
        re.sub(r"[^A-Za-z0-9_.-]", "_", source)[:11]
        if isinstance(source, str) and source
        else "unknown"
    )
    object_id_length = len(object_id) if isinstance(object_id, str) else 0
    safe_length = str(object_id_length) if object_id_length <= 999 else "large"
    action = bridge_refusal_action_for_object_type(object_type)
    # The id field names the failing evidence_observation. UUID.hex and compact
    # metadata keep the combined code within Bridge's 128-character refusal limit.
    return f"id={observation_id}:t={safe_type}:s={safe_source}:h={safe_length}:a={action}"


SourceReferenceResolver = Callable[[Mapping[str, Any]], tuple[EvidenceReference, ...]]
BRIDGE_RESOLVER_FAMILY_KEY = "_bridge_external_effect_family"
BRIDGE_RESOLVER_RUN_HASH_KEY = "_bridge_external_effect_run_input_hash"
BRIDGE_RESOLVER_TURN_HASH_KEY = "_bridge_external_effect_turn_input_hash"


def _vt_file_hash_from_request(prepared: PreparedExternalRequest) -> str | None:
    return requested_vt_file_hash(prepared.family, prepared.canonical_request)


def _vt_pcap_sandbox_from_request(prepared: PreparedExternalRequest) -> str | None:
    path = prepared.canonical_request.get("path")
    if not isinstance(path, str):
        return None
    path_parts = path.strip("/").split("/")
    for index, part in enumerate(path_parts):
        if (
            part == "file_behaviours"
            and index + 2 == len(path_parts) - 1
            and path_parts[index + 2] == "pcap"
        ):
            candidate = path_parts[index + 1]
            try:
                decoded_candidate = unquote(candidate, errors="strict")
            except UnicodeDecodeError:
                return None
            return (
                decoded_candidate
                if re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", decoded_candidate)
                else None
            )
    return None


@dataclass(frozen=True, slots=True)
class ExternalEffectFamilyBinding:
    """Server-owned provider, model, and source contract for one external family.

    A source resolver derives the expected evidence references from persisted,
    normalized invocation or model-run provenance; callers cannot use empty
    references to bypass a source restriction.
    """

    provider: str
    provider_scopes: frozenset[str]
    normalizer_versions: frozenset[str]
    invocation_tool_binding: tuple[str, str] | None
    model_submission: bool = False
    requires_model_lineage: bool = False
    model_run_provider: str | None = None
    requires_source_refs: bool = False
    source_reference_resolver: SourceReferenceResolver | None = None
    credential_parameter_names: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if any(not isinstance(name, str) for name in self.credential_parameter_names):
            raise ValueError("family credential parameter declarations must be strings")
        try:
            credential_parameter_names = frozenset(
                normalize_credential_parameter_name(name)
                for name in self.credential_parameter_names
            )
        except ValueError as exc:
            raise ValueError("invalid family credential parameter declaration") from exc
        object.__setattr__(self, "credential_parameter_names", credential_parameter_names)
        if self.requires_source_refs and self.source_reference_resolver is None:
            raise ValueError("source-dependent families require a trusted source resolver")
        if self.requires_model_lineage and self.model_run_provider is None:
            raise ValueError("model-lineage families require a persisted model provider binding")


def _is_model_submission(
    prepared: PreparedExternalRequest, family_binding: ExternalEffectFamilyBinding
) -> bool:
    return (
        prepared.provider.casefold() in _MODEL_SUBMISSION_PROVIDERS
        or family_binding.model_submission
        or prepared.family.startswith(_MODEL_LINEAGE_PREFIXES)
    )


def _requires_model_lineage(family: str, family_binding: ExternalEffectFamilyBinding) -> bool:
    return family_binding.requires_model_lineage or family.startswith(_MODEL_LINEAGE_PREFIXES)


def _family_credentials_match(
    prepared: PreparedExternalRequest, family_binding: ExternalEffectFamilyBinding
) -> bool:
    return (
        frozenset(prepared.credential_parameter_names) == family_binding.credential_parameter_names
    )


def _retrohunt_request_matches(
    attempt: RetrohuntReservationRow,
    prepared: PreparedExternalRequest,
    authority: ExternalEffectAuthority,
) -> bool:
    if authority.operation_key.strip() == "":
        return False
    expected_request = {
        "schema": "vt-retrohunt-operation.v1",
        "rule_source_sha256": attempt.rule_source_sha256,
        "corpus_id": attempt.corpus_id,
        "corpus_sha256": attempt.corpus_sha256,
        "parameters": attempt.parameters,
    }
    request = dict(prepared.canonical_request)
    if request.get("version_id") != str(attempt.rule_version_id):
        return False
    request.pop("version_id", None)
    if request != expected_request:
        return False
    expected_operation_key = _sha256(canonical_json_bytes(expected_request))
    return attempt.operation_key == authority.operation_key == expected_operation_key


_MODEL_SUBMISSION_PROVIDERS = frozenset(
    {
        "openai",
        "gemini",
        "qwen",
        "bridge",
        "chatgpt_bridge",
        "openai_chatgpt_bridge",
    }
)
_MODEL_LINEAGE_PREFIXES = ("bridge.", "advisor.")
_RETROHUNT_PREFIXES = ("retrohunt.",)
_ACQUISITION_PREFIXES = ("acquisition.", "vt.download")


class SqlAlchemyAdvisorVisibleRecoveryClaimRepository:
    """Settle a reviewed Bridge claim after a canonical visible recovery.

    This repository shares the ModelRun UOW transaction: the recovered ModelRun,
    invocation, budget reservation, observations, claim and use ledger commit
    together. It grants no send capability and never calls a provider.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def resolve_visible_recovery(
        self,
        *,
        claim_id: UUID,
        investigation_id: UUID,
        invocation_id: UUID,
        model_run_id: UUID,
        bridge_turn_id: UUID,
        response_observation_id: UUID,
        response_observation_sha256: str,
        response_sha256: str,
    ) -> bool:
        if not re.fullmatch(r"[0-9a-f]{64}", response_sha256) or not re.fullmatch(
            r"[0-9a-f]{64}", response_observation_sha256
        ):
            return False
        response_reference = EvidenceReference(
            kind="evidence_observation",
            id=str(response_observation_id),
            version=ADVISOR_SCHEMA_VERSION,
            sha256=response_observation_sha256,
        )
        result_ref = f"visible-recovery-response:{response_observation_id}:{response_sha256}"
        row = await self._session.scalar(
            select(ExternalEffectClaimRow)
            .where(ExternalEffectClaimRow.id == claim_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            row is None
            or row.investigation_id != investigation_id
            or row.invocation_id != invocation_id
            or row.model_run_id != model_run_id
            or row.bridge_turn_id != bridge_turn_id
            or row.provider != "bridge"
            or row.family not in ADVISOR_CONSULTATION_CLAIM_FAMILIES
            or row.handoff_permit_nonce is None
        ):
            return False

        observation = await self._session.scalar(
            select(EvidenceObservationRow).where(
                EvidenceObservationRow.id == response_observation_id,
                EvidenceObservationRow.investigation_id == investigation_id,
                EvidenceObservationRow.invocation_ref == invocation_id,
                EvidenceObservationRow.kind == EvidenceKind.OTHER.value,
                EvidenceObservationRow.source == ADVISOR_RESPONSE_SOURCE,
                EvidenceObservationRow.source_version == ADVISOR_SCHEMA_VERSION,
                EvidenceObservationRow.object_type == ADVISOR_RESPONSE_OBJECT_TYPE,
                EvidenceObservationRow.object_id == row.operation_key,
                EvidenceObservationRow.sha256 == response_observation_sha256,
            )
        )
        if observation is None:
            return False
        blob = await self._session.get(BlobRow, observation.blob_id)
        if blob is None or blob.sha256 != response_observation_sha256:
            return False
        model_run = await self._session.get(ModelRunRow, model_run_id)
        if (
            model_run is None
            or model_run.backend != ModelBackend.CHATGPT_BRIDGE.value
            or model_run.status != ModelRunStatus.SUCCEEDED.value
            or model_run.submission_state != ModelSubmissionState.RESULT_OBTAINED.value
            or model_run.raw_output_sha256 != response_sha256
        ):
            return False

        evidence_refs = list(row.evidence_refs or [])
        expected_reference = response_reference.to_json()
        already_linked = expected_reference in evidence_refs
        persisted_result_refs = {
            item.get("reference")
            for item in evidence_refs
            if isinstance(item, dict) and item.get("kind") == "result_ref"
        }
        already_result = any(
            isinstance(item, dict)
            and item.get("kind") == "result_ref"
            and item.get("reference") == result_ref
            for item in evidence_refs
        )
        if persisted_result_refs - {result_ref}:
            return False
        if row.state == EffectClaimState.COMPLETED.value:
            if (
                row.last_error_code != "visible_recovery_adopted"
                or not already_linked
                or not already_result
            ):
                return False
            await self._record_visible_recovery_use(
                claim_id=claim_id,
                invocation_id=invocation_id,
                response_reference=response_reference,
                result_ref=result_ref,
            )
            return True
        eligible_claim_states = {
            EffectClaimState.NEEDS_REVIEW.value,
            EffectClaimState.CONSUMED.value,
        }
        if row.state not in eligible_claim_states:
            return False

        now = datetime.now(UTC)
        persisted_refs = list(evidence_refs)
        if not already_linked:
            persisted_refs.append(expected_reference)
        if not already_result:
            persisted_refs.append({"kind": "result_ref", "reference": result_ref})
        changed_id = await self._session.scalar(
            update(ExternalEffectClaimRow)
            .where(
                ExternalEffectClaimRow.id == claim_id,
                ExternalEffectClaimRow.investigation_id == investigation_id,
                ExternalEffectClaimRow.invocation_id == invocation_id,
                ExternalEffectClaimRow.model_run_id == model_run_id,
                ExternalEffectClaimRow.bridge_turn_id == bridge_turn_id,
                ExternalEffectClaimRow.provider == "bridge",
                ExternalEffectClaimRow.family.in_(ADVISOR_CONSULTATION_CLAIM_FAMILIES),
                ExternalEffectClaimRow.state == row.state,
                ExternalEffectClaimRow.state.in_(eligible_claim_states),
                ExternalEffectClaimRow.version == row.version,
                ExternalEffectClaimRow.handoff_permit_nonce.is_not(None),
            )
            .values(
                state=EffectClaimState.COMPLETED.value,
                version=row.version + 1,
                evidence_refs=persisted_refs,
                updated_at=now,
                completed_at=now,
                last_error_code="visible_recovery_adopted",
            )
            .returning(ExternalEffectClaimRow.id)
        )
        if changed_id is None:
            return False
        await self._record_visible_recovery_use(
            claim_id=claim_id,
            invocation_id=invocation_id,
            response_reference=response_reference,
            result_ref=result_ref,
        )
        return True

    async def _record_visible_recovery_use(
        self,
        *,
        claim_id: UUID,
        invocation_id: UUID,
        response_reference: EvidenceReference,
        result_ref: str,
    ) -> None:
        await self._session.execute(
            insert(ExternalEffectUseRow)
            .values(
                id=uuid4(),
                claim_id=claim_id,
                invocation_id=invocation_id,
                use_kind=ExternalEffectUseKind.SENT.value,
                observation_refs=[
                    response_reference.to_json(),
                    {"kind": "result_ref", "reference": result_ref},
                ],
                budget_delta={},
                created_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    ExternalEffectUseRow.claim_id,
                    ExternalEffectUseRow.invocation_id,
                ]
            )
        )


class SqlAlchemyExternalEffectClaimStore:
    """Owns each consume/CAS transaction and returns only after commit.

    Normalizer and invocation bindings are server-owned composition data. An
    absent binding fails closed. ``sample_acquisition_attempts`` is currently
    a terminal ledger, so acquisition requests are refused until the later
    adapter lot adds its pre-send dispatch-attempt lineage.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        policy_guard: ExternalEffectPolicyGuard | None = None,
        family_bindings: Mapping[str, ExternalEffectFamilyBinding] | None = None,
        blob_store: BlobStore | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._policy_guard = policy_guard
        self._family_bindings = dict(family_bindings or {})
        self._blob_store = blob_store
        self._no_handoff_proof_verifier: _NoHandoffProofVerifier | None = None

    async def _read_bridge_vt_report_blobs(
        self, prepared: PreparedExternalRequest, investigation_id: UUID
    ) -> dict[UUID, bytes]:
        """Read candidate report blobs before the source-policy transaction takes locks."""
        if not external_effect_may_resolve_bridge_vt_report(prepared.family):
            return {}
        references: dict[UUID, EvidenceReference] = {}
        for reference in prepared.evidence_refs:
            if reference.kind != "evidence_observation":
                continue
            try:
                observation_id = UUID(reference.id)
            except ValueError:
                continue
            references[observation_id] = reference
        if not references or self._blob_store is None:
            return {}

        async with self._session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(EvidenceObservationRow, BlobRow)
                        .join(BlobRow, BlobRow.id == EvidenceObservationRow.blob_id)
                        .where(
                            EvidenceObservationRow.investigation_id == investigation_id,
                            EvidenceObservationRow.id.in_(sorted(references, key=str)),
                        )
                    )
                ).all()
            )

        contents: dict[UUID, bytes] = {}
        for observation, blob in rows:
            if not bridge_provider_report_requires_blob(
                family=prepared.family,
                source=observation.source,
                object_type=observation.object_type,
                object_id=observation.object_id,
                observation_kind=observation.kind,
            ):
                continue
            reference = references[observation.id]
            if (
                reference.sha256 != observation.sha256
                or reference.version != observation.source_version
                or blob.sha256 != observation.sha256
            ):
                continue
            try:
                descriptor = BlobDescriptor(
                    sha256=blob.sha256,
                    size=blob.size,
                    mime_type=blob.mime_type,
                    logical_bucket=blob.logical_bucket,
                )
                content = await self._blob_store.read(descriptor, max_bytes=descriptor.size)
            except Exception:
                # An unavailable report is unresolved evidence; the application
                # policy gate refuses it with the observation reference.
                continue
            if (
                isinstance(content, bytes)
                and len(content) == descriptor.size
                and hashlib.sha256(content).hexdigest() == descriptor.sha256
            ):
                # The recorder is the source of truth for VT blob provenance and currently
                # leaves invocation_ref unset. Bind the content to the investigation's exact
                # observation and verify both the attached and content-addressed digests.
                contents[observation.id] = content
        return contents

    async def _read_vt_observation_payloads(
        self, prepared: PreparedExternalRequest, investigation_id: UUID
    ) -> dict[UUID, bytes | None]:
        """Load bounded VT relationship payloads before the consume transaction."""
        if (
            prepared.family not in VT_RELATIONSHIP_HASH_GROUNDING_FAMILIES
            or self._blob_store is None
        ):
            return {}
        requested_hash = requested_vt_file_hash(prepared.family, prepared.canonical_request)
        if requested_hash is None or len(requested_hash) != 64:
            return {}
        references: dict[UUID, EvidenceReference] = {}
        for reference in prepared.evidence_refs:
            if reference.kind != "evidence_observation":
                continue
            try:
                references[UUID(reference.id)] = reference
            except ValueError:
                continue
        if not references:
            return {}
        try:
            async with self._session_factory() as session:
                rows = list(
                    (
                        await session.execute(
                            select(EvidenceObservationRow, BlobRow)
                            .join(BlobRow, BlobRow.id == EvidenceObservationRow.blob_id)
                            .where(
                                EvidenceObservationRow.investigation_id == investigation_id,
                                EvidenceObservationRow.id.in_(sorted(references, key=str)),
                            )
                        )
                    ).all()
                )
        except Exception:
            failed_reads: dict[UUID, bytes | None] = {}
            for observation_id in references:
                failed_reads[observation_id] = None
            return failed_reads
        contents: dict[UUID, bytes | None] = {}
        for observation, blob in rows:
            if (
                observation.kind.casefold() != "vt_relationship"
                or observation.source.casefold() != "virustotal"
                or observation.object_type.casefold() != "file"
            ):
                continue
            if vt_observation_anchors_hash(
                observation_kind=observation.kind,
                observation_source=observation.source,
                object_type=observation.object_type,
                object_id=observation.object_id,
                requested_hash=requested_hash,
            ):
                continue
            reference = references[observation.id]
            contents[observation.id] = None
            if (
                reference.sha256 != observation.sha256
                or reference.version != observation.source_version
                or blob.sha256 != observation.sha256
                or blob.size < 0
                or blob.size > MAX_VT_CANONICAL_EVIDENCE_BYTES
            ):
                continue
            try:
                descriptor = BlobDescriptor(
                    sha256=blob.sha256,
                    size=blob.size,
                    mime_type=blob.mime_type,
                    logical_bucket=blob.logical_bucket,
                )
                raw = await self._blob_store.read(
                    descriptor, max_bytes=MAX_VT_CANONICAL_EVIDENCE_BYTES
                )
            except Exception:
                continue
            if (
                isinstance(raw, bytes)
                and len(raw) == descriptor.size
                and hashlib.sha256(raw).hexdigest() == descriptor.sha256
            ):
                contents[observation.id] = raw
        return contents

    def _bind_no_handoff_proof_verifier(self, verifier: _NoHandoffProofVerifier) -> None:
        if type(verifier) is not _NoHandoffProofVerifier:
            raise TypeError("claim store requires a coordinator-bound no-handoff verifier")
        if self._no_handoff_proof_verifier is not None:
            raise ValueError("claim store already has a no-handoff proof verifier")
        verifier.bind_store(self)
        self._no_handoff_proof_verifier = verifier

    def _consume_no_handoff_proof(
        self, proof: _CoordinatorNoHandoffProof, claim_id: UUID
    ) -> NoSubmissionProofKind | None:
        verifier = self._no_handoff_proof_verifier
        return verifier.consume(self, proof, claim_id) if verifier is not None else None

    async def latest_advisor_claim_for_invocation(
        self, investigation_id: UUID, invocation_id: UUID
    ) -> ExternalEffectClaim | None:
        async with self._session_factory() as session:
            row = await session.scalar(
                select(ExternalEffectClaimRow)
                .where(
                    ExternalEffectClaimRow.investigation_id == investigation_id,
                    ExternalEffectClaimRow.invocation_id == invocation_id,
                    ExternalEffectClaimRow.family.in_(ADVISOR_CONSULTATION_CLAIM_FAMILIES),
                    ExternalEffectClaimRow.provider == "bridge",
                )
                .order_by(
                    ExternalEffectClaimRow.created_at.desc(),
                    ExternalEffectClaimRow.id.desc(),
                )
                .limit(1)
                .execution_options(populate_existing=True)
            )
        return _claim_to_domain(row) if row is not None else None

    async def advisor_claims_for_invocation(
        self, investigation_id: UUID, invocation_id: UUID
    ) -> tuple[ExternalEffectClaim, ...]:
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(ExternalEffectClaimRow)
                .where(
                    ExternalEffectClaimRow.investigation_id == investigation_id,
                    ExternalEffectClaimRow.invocation_id == invocation_id,
                    ExternalEffectClaimRow.family.in_(ADVISOR_CONSULTATION_CLAIM_FAMILIES),
                    ExternalEffectClaimRow.provider == "bridge",
                )
                .order_by(
                    ExternalEffectClaimRow.created_at.desc(),
                    ExternalEffectClaimRow.id.desc(),
                )
                .execution_options(populate_existing=True)
            )
        return tuple(_claim_to_domain(row) for row in rows)

    async def latest_claim_for_invocation(
        self, investigation_id: UUID, invocation_id: UUID
    ) -> ExternalEffectClaim | None:
        async with self._session_factory() as session:
            row = await session.scalar(
                select(ExternalEffectClaimRow)
                .where(
                    ExternalEffectClaimRow.investigation_id == investigation_id,
                    ExternalEffectClaimRow.invocation_id == invocation_id,
                )
                .order_by(
                    ExternalEffectClaimRow.created_at.desc(),
                    ExternalEffectClaimRow.id.desc(),
                )
                .limit(1)
                .execution_options(populate_existing=True)
            )
        return _claim_to_domain(row) if row is not None else None

    async def claims_for_invocation(
        self, investigation_id: UUID, invocation_id: UUID
    ) -> tuple[ExternalEffectClaim, ...]:
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(ExternalEffectClaimRow)
                .where(
                    ExternalEffectClaimRow.investigation_id == investigation_id,
                    ExternalEffectClaimRow.invocation_id == invocation_id,
                )
                .order_by(
                    ExternalEffectClaimRow.created_at.desc(),
                    ExternalEffectClaimRow.id.desc(),
                )
                .execution_options(populate_existing=True)
            )
        return tuple(_claim_to_domain(row) for row in rows)

    async def consume(
        self,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
        *,
        effect_key: str,
        occurrence_digest: str,
    ) -> ConsumeResult:
        if (
            authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY
            and self._policy_guard is None
        ):
            return ConsumeRefused("osint_policy_guard_unavailable")
        if prepared.identity_version != "effect-key.v1":
            return ConsumeRefused("unsupported_identity_version")
        try:
            validate_prepared_request(prepared)
            if compute_effect_key(authority.investigation_id, prepared) != effect_key:
                return ConsumeRefused("effect_key_mismatch")
            if occurrence_sha256(prepared.occurrence_id) != occurrence_digest:
                return ConsumeRefused("occurrence_digest_mismatch")
        except (TypeError, ValueError):
            return ConsumeRefused("invalid_prepared_effect")
        family_binding = self._family_bindings.get(prepared.family)
        if family_binding is None:
            return ConsumeRefused("family_not_registered")
        if (
            family_binding.provider != prepared.provider
            or prepared.provider_scope not in family_binding.provider_scopes
        ):
            return ConsumeRefused("provider_scope_not_registered")
        if not _family_credentials_match(prepared, family_binding):
            return ConsumeRefused("family_credential_declaration_mismatch")
        if prepared.normalizer_version not in family_binding.normalizer_versions:
            return ConsumeRefused("unsupported_normalizer_version")
        report_blob_contents = await self._read_bridge_vt_report_blobs(
            prepared, authority.investigation_id
        )
        vt_observation_payloads = await self._read_vt_observation_payloads(
            prepared, authority.investigation_id
        )
        try:
            async with self._session_factory() as session:
                async with session.begin():
                    if authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY:
                        assert self._policy_guard is not None
                        try:
                            policy_locked = await self._policy_guard.lock_for_consume(
                                session, authority
                            )
                        except Exception as exc:
                            raise _ConsumeDenied("osint_policy_lock_failed") from exc
                        if not policy_locked:
                            raise _ConsumeDenied("osint_policy_denied")
                    (
                        investigation,
                        envelope,
                        invocation,
                        reservation,
                        _amount_rows,
                    ) = await self._lock_authority(
                        session, authority, prepared, effect_key, allow_any_reservation_state=True
                    )
                    existing = await session.scalar(
                        select(ExternalEffectClaimRow)
                        .where(
                            ExternalEffectClaimRow.investigation_id == authority.investigation_id,
                            ExternalEffectClaimRow.effect_key == effect_key,
                        )
                        .with_for_update()
                    )
                    await self._check_authority(
                        session,
                        authority,
                        prepared,
                        effect_key,
                        investigation,
                        envelope,
                        invocation,
                        family_binding,
                        allow_nonrunning_invocation=existing is not None,
                        vt_observation_payloads=vt_observation_payloads,
                    )
                    await self._validate_external_source_refs(
                        session, authority, family_binding, invocation, prepared
                    )
                    if existing is not None:
                        if (
                            reservation.status == "released"
                            and existing.state != EffectClaimState.COMPLETED.value
                        ):
                            raise _ConsumeDenied("reservation_already_released")
                        result: ConsumeResult = ExistingClaim(_claim_to_domain(existing))
                    else:
                        if reservation.status != "reserved":
                            raise _ConsumeDenied("reservation_not_reserved")
                        now = datetime.now(UTC)
                        row_id = uuid4()
                        statement = (
                            insert(ExternalEffectClaimRow)
                            .values(
                                id=row_id,
                                investigation_id=authority.investigation_id,
                                invocation_id=authority.invocation_id,
                                bridge_turn_id=authority.bridge_turn_id,
                                model_run_id=authority.model_run_id,
                                acquisition_attempt_id=authority.acquisition_attempt_id,
                                retrohunt_reservation_id=authority.retrohunt_reservation_id,
                                provider=prepared.provider,
                                provider_scope=prepared.provider_scope,
                                family=prepared.family,
                                identity_version=prepared.identity_version,
                                normalizer_version=prepared.normalizer_version,
                                effect_key=effect_key,
                                canonical_request_sha256=prepared.canonical_request_sha256,
                                application_request_sha256=prepared.application_request_sha256,
                                occurrence_sha256=occurrence_digest,
                                occurrence_id=prepared.occurrence_id,
                                request_ref=prepared.request_ref,
                                canonical_request=_thaw_json(prepared.canonical_request),
                                evidence_refs=[ref.to_json() for ref in prepared.evidence_refs],
                                operation_key=authority.operation_key,
                                reservation_amounts=dict(authority.reservation_amounts),
                                envelope_version=authority.expected_envelope_version,
                                approval_decision_id=authority.approval_decision_id,
                                invocation_arguments_sha256=authority.invocation_arguments_sha256,
                                state=EffectClaimState.CONSUMED.value,
                                version=1,
                                created_at=now,
                                consumed_at=now,
                                updated_at=now,
                            )
                            .on_conflict_do_nothing(
                                index_elements=[
                                    ExternalEffectClaimRow.investigation_id,
                                    ExternalEffectClaimRow.effect_key,
                                ]
                            )
                            .returning(ExternalEffectClaimRow.id)
                        )
                        inserted_id = (await session.execute(statement)).scalar_one_or_none()
                        if inserted_id is None:
                            existing = await session.scalar(
                                select(ExternalEffectClaimRow)
                                .where(
                                    ExternalEffectClaimRow.investigation_id
                                    == authority.investigation_id,
                                    ExternalEffectClaimRow.effect_key == effect_key,
                                )
                                .with_for_update()
                            )
                            if existing is None:
                                raise RuntimeError(
                                    "unique effect claim conflict row was not visible"
                                )
                            result = ExistingClaim(_claim_to_domain(existing))
                        else:
                            await self._lock_and_consume_family_attempt(
                                session, authority, prepared, investigation, family_binding
                            )
                            if authority.acquisition_dispatch_attempt_id is not None:
                                session.add(
                                    ExternalEffectAcquisitionDispatchRow(
                                        claim_id=row_id,
                                        dispatch_attempt_id=(
                                            authority.acquisition_dispatch_attempt_id
                                        ),
                                    )
                                )
                                await session.flush()
                            await self._check_source_restrictions(
                                session,
                                authority,
                                prepared,
                                investigation.subject_id,
                                family_binding,
                                approved_tlp_supplier=lambda: envelope.disclosure_tlp,
                                report_blob_contents=report_blob_contents,
                                vt_observation_payloads=vt_observation_payloads,
                            )
                            await self._lock_and_start_model_attempt(
                                session,
                                authority,
                                prepared,
                                investigation.subject_id,
                                family_binding,
                            )
                            result = ConsumeCommitted(row_id)
            return result
        except _ConsumeDenied as denied:
            return ConsumeRefused(denied.reason, detail=denied.detail)

    async def enter_handoff(
        self,
        claim_id: UUID,
        *,
        permit_nonce: UUID,
        request_digest: str,
        expires_at_monotonic: float,
    ) -> bool:
        if (
            not isinstance(permit_nonce, UUID)
            or not re.fullmatch(r"[0-9a-f]{64}", request_digest)
            or not math.isfinite(expires_at_monotonic)
        ):
            return False
        async with self._session_factory() as session:
            async with session.begin():
                row = await session.scalar(
                    select(ExternalEffectClaimRow)
                    .where(ExternalEffectClaimRow.id == claim_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if (
                    row is None
                    or row.state != EffectClaimState.CONSUMED.value
                    or row.handoff_permit_nonce is not None
                    or row.application_request_sha256 != request_digest
                    or time.monotonic() >= expires_at_monotonic
                ):
                    return False
                row.handoff_permit_nonce = permit_nonce
                row.version += 1
                row.updated_at = datetime.now(UTC)
                return True

    async def complete(
        self,
        claim_id: UUID,
        *,
        result_ref: str | None,
        evidence_refs: tuple[EvidenceReference, ...],
        outcome_code: str | None = None,
    ) -> bool:
        if outcome_code is not None and (
            not isinstance(outcome_code, str)
            or outcome_code
            not in {
                "bridge_rate_limited",
                "bridge_rejected",
                "vt_download_not_found",
                *VT_PASSIVE_READ_ARCHIVE_FAILURE_OUTCOME_CODES,
            }
        ):
            return False
        async with self._session_factory() as session:
            async with session.begin():
                row = await self._claim_for_transition(session, claim_id)
                if row is None:
                    return False
                if outcome_code == "vt_download_not_found" and (
                    row.provider != "vt" or row.family != "vt.download_sample"
                ):
                    return False
                if outcome_code in VT_PASSIVE_READ_ARCHIVE_FAILURE_OUTCOME_CODES and (
                    row.provider != "vt" or row.family not in VT_PASSIVE_READ_FAMILIES
                ):
                    return False
                await self._lock_transition_parents(session, row)
                now = datetime.now(UTC)
                persisted_refs = list(row.evidence_refs or [])
                persisted_refs.extend(ref.to_json() for ref in evidence_refs)
                if result_ref is not None:
                    validate_persistable_reference(result_ref, "result_ref")
                    persisted_refs.append({"kind": "result_ref", "reference": result_ref})
                changed_id = await session.scalar(
                    update(ExternalEffectClaimRow)
                    .where(
                        ExternalEffectClaimRow.id == claim_id,
                        ExternalEffectClaimRow.state == EffectClaimState.CONSUMED.value,
                        ExternalEffectClaimRow.handoff_permit_nonce.is_not(None),
                        ExternalEffectClaimRow.version == row.version,
                    )
                    .values(
                        state=EffectClaimState.COMPLETED.value,
                        version=row.version + 1,
                        evidence_refs=persisted_refs,
                        updated_at=now,
                        completed_at=now,
                        last_error_code=outcome_code,
                    )
                    .returning(ExternalEffectClaimRow.id)
                )
                if changed_id is None:
                    return False
                if row.invocation_id is not None:
                    observation_refs = list(ref.to_json() for ref in evidence_refs)
                    if result_ref is not None:
                        observation_refs.append({"kind": "result_ref", "reference": result_ref})
                    await session.execute(
                        insert(ExternalEffectUseRow)
                        .values(
                            id=uuid4(),
                            claim_id=claim_id,
                            invocation_id=row.invocation_id,
                            use_kind=ExternalEffectUseKind.SENT.value,
                            observation_refs=observation_refs,
                            budget_delta={},
                            created_at=now,
                        )
                        .on_conflict_do_nothing(
                            index_elements=[
                                ExternalEffectUseRow.claim_id,
                                ExternalEffectUseRow.invocation_id,
                            ]
                        )
                    )
                if row.model_run_id is not None:
                    await session.execute(
                        update(ModelRunRow)
                        .where(
                            ModelRunRow.id == row.model_run_id,
                            ModelRunRow.submission_state == "submission_in_progress",
                        )
                        .values(submission_state="result_obtained", updated_at=now)
                    )
                return True

    async def definitely_not_submitted(
        self,
        claim_id: UUID,
        *,
        proof: _CoordinatorNoHandoffProof,
        reason_code: str,
    ) -> bool:
        proof_kind = self._consume_no_handoff_proof(proof, claim_id)
        if proof_kind is not NoSubmissionProofKind.BEFORE_HANDOFF:
            return False
        reason = _safe_code(reason_code)
        async with self._session_factory() as session:
            async with session.begin():
                row = await self._claim_for_transition(session, claim_id)
                if row is None:
                    return False
                await self._lock_transition_parents(session, row)
                now = datetime.now(UTC)
                changed_id = await session.scalar(
                    update(ExternalEffectClaimRow)
                    .where(
                        ExternalEffectClaimRow.id == claim_id,
                        ExternalEffectClaimRow.state == EffectClaimState.CONSUMED.value,
                        ExternalEffectClaimRow.handoff_permit_nonce.is_(None),
                        ExternalEffectClaimRow.version == row.version,
                    )
                    .values(
                        state=EffectClaimState.DEFINITIVELY_NOT_SUBMITTED.value,
                        version=row.version + 1,
                        updated_at=now,
                        last_error_code=reason,
                    )
                    .returning(ExternalEffectClaimRow.id)
                )
                if changed_id is None:
                    return False
                if row.invocation_id is not None:
                    await session.execute(
                        update(ToolInvocationRow)
                        .where(
                            ToolInvocationRow.id == row.invocation_id,
                            ToolInvocationRow.status == "running",
                        )
                        .values(
                            status="failed", version=ToolInvocationRow.version + 1, updated_at=now
                        )
                    )
                return True

    async def needs_review(
        self,
        claim_id: UUID,
        *,
        reason_code: str,
        mark_invocation: bool = True,
    ) -> bool:
        reason = _safe_code(reason_code)
        async with self._session_factory() as session:
            async with session.begin():
                row = await self._claim_for_transition(session, claim_id)
                if row is None:
                    return False
                await self._lock_transition_parents(session, row)
                now = datetime.now(UTC)
                changed_id = await session.scalar(
                    update(ExternalEffectClaimRow)
                    .where(
                        ExternalEffectClaimRow.id == claim_id,
                        ExternalEffectClaimRow.state == EffectClaimState.CONSUMED.value,
                        ExternalEffectClaimRow.version == row.version,
                    )
                    .values(
                        state=EffectClaimState.NEEDS_REVIEW.value,
                        version=row.version + 1,
                        updated_at=now,
                        last_error_code=reason,
                    )
                    .returning(ExternalEffectClaimRow.id)
                )
                if changed_id is None:
                    return False
                await self._set_dispatch_needs_review(session, claim_id, now)
                if mark_invocation and row.invocation_id is not None:
                    await session.execute(
                        update(ToolInvocationRow)
                        .where(
                            ToolInvocationRow.id == row.invocation_id,
                            ToolInvocationRow.status == "running",
                        )
                        .values(
                            status="needs_review",
                            version=ToolInvocationRow.version + 1,
                            updated_at=now,
                        )
                    )
                if row.retrohunt_reservation_id is not None:
                    await session.execute(
                        update(RetrohuntReservationRow)
                        .where(
                            RetrohuntReservationRow.id == row.retrohunt_reservation_id,
                            RetrohuntReservationRow.state == "submitting",
                        )
                        .values(
                            state="reconciliation_required",
                            version=RetrohuntReservationRow.version + 1,
                            updated_at=now,
                        )
                    )
                if row.bridge_turn_id is not None and row.model_run_id is not None:
                    await session.execute(
                        update(ModelConversationTurnRow)
                        .where(
                            ModelConversationTurnRow.id == row.bridge_turn_id,
                            ModelConversationTurnRow.status == "running",
                        )
                        .values(status="needs_review", finished_at=now, error_code=reason)
                    )
                    await session.execute(
                        update(ModelRunRow)
                        .where(ModelRunRow.id == row.model_run_id)
                        .values(
                            status="needs_review",
                            submission_state="external_state_unknown",
                            error_code=reason,
                            updated_at=now,
                        )
                    )
                return True

    async def record_reuse(
        self,
        claim: ExternalEffectClaim,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
        decision: ReuseDecision,
    ) -> UUID | None:
        if (
            authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY
            and self._policy_guard is None
        ):
            return None
        if authority.invocation_id is None:
            return None
        family_binding = self._family_bindings.get(prepared.family)
        if (
            family_binding is None
            or family_binding.provider != prepared.provider
            or prepared.provider_scope not in family_binding.provider_scopes
            or prepared.normalizer_version not in family_binding.normalizer_versions
            or not _family_credentials_match(prepared, family_binding)
            or _requires_model_lineage(prepared.family, family_binding)
        ):
            return None
        if (
            authority.acquisition_attempt_id is not None
            or authority.acquisition_dispatch_attempt_id is not None
            or authority.retrohunt_reservation_id is not None
        ):
            return None
        if any(not isinstance(ref, EvidenceReference) for ref in decision.observation_refs):
            return None
        if claim.invocation_id is not None and decision.source_invocation_id != claim.invocation_id:
            return None
        report_blob_contents = await self._read_bridge_vt_report_blobs(
            prepared, authority.investigation_id
        )
        vt_observation_payloads = await self._read_vt_observation_payloads(
            prepared, authority.investigation_id
        )
        try:
            async with self._session_factory() as session:
                async with session.begin():
                    if authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY:
                        assert self._policy_guard is not None
                        if not await self._policy_guard.lock_for_consume(session, authority):
                            return None
                    (
                        investigation,
                        envelope,
                        invocation,
                        reservation,
                        _amount_rows,
                    ) = await self._lock_authority(
                        session,
                        authority,
                        prepared,
                        claim.effect_key,
                        allow_any_reservation_state=True,
                    )
                    await self._check_authority(
                        session,
                        authority,
                        prepared,
                        claim.effect_key,
                        investigation,
                        envelope,
                        invocation,
                        family_binding,
                        vt_observation_payloads=vt_observation_payloads,
                    )
                    await self._validate_external_source_refs(
                        session, authority, family_binding, invocation, prepared
                    )
                    current = await session.scalar(
                        select(ExternalEffectClaimRow)
                        .where(ExternalEffectClaimRow.id == claim.id)
                        .with_for_update()
                    )
                    if current is None or current.state != EffectClaimState.COMPLETED.value:
                        return None
                    if (
                        current.effect_key != claim.effect_key
                        or current.application_request_sha256 != prepared.application_request_sha256
                        or current.canonical_request_sha256 != prepared.canonical_request_sha256
                    ):
                        return None
                    await self._check_source_restrictions(
                        session,
                        authority,
                        prepared,
                        investigation.subject_id,
                        family_binding,
                        approved_tlp_supplier=lambda: envelope.disclosure_tlp,
                        report_blob_contents=report_blob_contents,
                        vt_observation_payloads=vt_observation_payloads,
                    )
                    if reservation.status == "released":
                        existing_use = await session.scalar(
                            select(ExternalEffectUseRow).where(
                                ExternalEffectUseRow.claim_id == claim.id,
                                ExternalEffectUseRow.invocation_id == authority.invocation_id,
                                ExternalEffectUseRow.use_kind == ExternalEffectUseKind.REUSED.value,
                            )
                        )
                        return existing_use.id if existing_use is not None else None
                    if reservation.status != "reserved":
                        return None
                    now = datetime.now(UTC)
                    use_id = uuid4()
                    budget_delta = {dimension: 0 for dimension in authority.reservation_amounts}
                    inserted = await session.scalar(
                        insert(ExternalEffectUseRow)
                        .values(
                            id=use_id,
                            claim_id=claim.id,
                            invocation_id=authority.invocation_id,
                            use_kind=ExternalEffectUseKind.REUSED.value,
                            observation_refs=[ref.to_json() for ref in decision.observation_refs],
                            budget_delta=budget_delta,
                            created_at=now,
                        )
                        .on_conflict_do_nothing(
                            index_elements=[
                                ExternalEffectUseRow.claim_id,
                                ExternalEffectUseRow.invocation_id,
                            ]
                        )
                        .returning(ExternalEffectUseRow.id)
                    )
                    if inserted is None:
                        existing_use = await session.scalar(
                            select(ExternalEffectUseRow).where(
                                ExternalEffectUseRow.claim_id == claim.id,
                                ExternalEffectUseRow.invocation_id == authority.invocation_id,
                            )
                        )
                        if (
                            existing_use is None
                            or existing_use.use_kind != ExternalEffectUseKind.REUSED.value
                        ):
                            return None
                        use_id = existing_use.id
                    reservation.status = "released"
                    return use_id
        except _ConsumeDenied:
            return None

    async def release_refused_reuse_reservation(
        self,
        claim: ExternalEffectClaim,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
    ) -> bool:
        """Release only a different invocation's still-reserved replay budget."""

        if (
            claim.state is not EffectClaimState.COMPLETED
            or claim.investigation_id != authority.investigation_id
            or authority.invocation_id is None
            or authority.invocation_id == claim.invocation_id
        ):
            return False
        if (
            authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY
            and self._policy_guard is None
        ):
            return False
        family_binding = self._family_bindings.get(prepared.family)
        if (
            family_binding is None
            or family_binding.provider != prepared.provider
            or prepared.provider_scope not in family_binding.provider_scopes
            or prepared.normalizer_version not in family_binding.normalizer_versions
            or not _family_credentials_match(prepared, family_binding)
        ):
            return False
        try:
            async with self._session_factory() as session:
                async with session.begin():
                    if authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY:
                        assert self._policy_guard is not None
                        try:
                            policy_locked = await self._policy_guard.lock_for_consume(
                                session, authority
                            )
                        except Exception as exc:
                            raise _ConsumeDenied("osint_policy_lock_failed") from exc
                        if not policy_locked:
                            raise _ConsumeDenied("osint_policy_denied")
                    (
                        investigation,
                        envelope,
                        invocation,
                        reservation,
                        _amount_rows,
                    ) = await self._lock_authority(
                        session,
                        authority,
                        prepared,
                        claim.effect_key,
                        allow_any_reservation_state=True,
                    )
                    await self._check_authority(
                        session,
                        authority,
                        prepared,
                        claim.effect_key,
                        investigation,
                        envelope,
                        invocation,
                        family_binding,
                        allow_nonrunning_invocation=True,
                    )
                    await self._validate_external_source_refs(
                        session, authority, family_binding, invocation, prepared
                    )
                    existing = await session.scalar(
                        select(ExternalEffectClaimRow)
                        .where(
                            ExternalEffectClaimRow.investigation_id == authority.investigation_id,
                            ExternalEffectClaimRow.effect_key == claim.effect_key,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if (
                        existing is None
                        or existing.id != claim.id
                        or existing.state != EffectClaimState.COMPLETED.value
                        or existing.invocation_id != claim.invocation_id
                        or existing.application_request_sha256
                        != prepared.application_request_sha256
                        or existing.canonical_request_sha256 != prepared.canonical_request_sha256
                        or reservation.status != "reserved"
                    ):
                        return False
                    try:
                        budget = _budget_from_payload(envelope.budget_snapshot)
                    except (KeyError, TypeError, ValueError):
                        return False
                    budget_reservation = next(
                        (
                            item
                            for item in budget.reservations
                            if item.operation_key == authority.operation_key
                        ),
                        None,
                    )
                    if (
                        budget_reservation is None
                        or budget_reservation.status is not BudgetReservationStatus.RESERVED
                    ):
                        return False
                    budget.release(authority.operation_key)
                    envelope.budget_snapshot = _budget_to_payload(budget)
                    envelope.version += 1
                    envelope.updated_at = datetime.now(UTC)
                    reservation.status = "released"
                    return True
        except _ConsumeDenied:
            return False

    async def _lock_authority(
        self,
        session: AsyncSession,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
        key: str,
        *,
        allow_any_reservation_state: bool = False,
    ) -> tuple[
        AnalystInvestigationRow,
        InvestigationEnvelopeRow,
        ToolInvocationRow | None,
        InvestigationBudgetReservationRow,
        list[Any],
    ]:
        # OSINT callers already hold the pinned-policy lock. Revocation writers
        # must take that same policy lock before this envelope lock, then follow
        # the persisted-stop, invocation, reservation, claim, and family order.
        envelope = await session.scalar(
            select(InvestigationEnvelopeRow)
            .where(InvestigationEnvelopeRow.investigation_id == authority.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if envelope is None:
            raise _ConsumeDenied("investigation_envelope_missing")
        investigation = await session.scalar(
            select(AnalystInvestigationRow).where(
                AnalystInvestigationRow.id == authority.investigation_id
            )
        )
        if investigation is None:
            raise _ConsumeDenied("investigation_missing")
        working_state = await session.scalar(
            select(InvestigationWorkingStateRow)
            .where(InvestigationWorkingStateRow.investigation_id == authority.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if working_state is not None and working_state.stop_reason is not None:
            raise _ConsumeDenied("investigation_stopped")
        if investigation.status != "running":
            raise _ConsumeDenied("investigation_not_running")

        invocation: ToolInvocationRow | None = None
        if authority.invocation_id is not None:
            invocation = await session.scalar(
                select(ToolInvocationRow)
                .where(ToolInvocationRow.id == authority.invocation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if invocation is None:
                raise _ConsumeDenied("invocation_missing")

        reservation = await session.scalar(
            select(InvestigationBudgetReservationRow)
            .where(
                InvestigationBudgetReservationRow.investigation_id == authority.investigation_id,
                InvestigationBudgetReservationRow.operation_key == authority.operation_key,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        allowed_reservation_states = (
            {"reserved", "released", "committed"} if allow_any_reservation_state else {"reserved"}
        )
        if reservation is None or reservation.status not in allowed_reservation_states:
            raise _ConsumeDenied("reservation_not_reserved")
        amount_rows = list(
            await session.scalars(
                select(InvestigationBudgetReservationAmountRow)
                .where(
                    InvestigationBudgetReservationAmountRow.investigation_id
                    == authority.investigation_id,
                    InvestigationBudgetReservationAmountRow.operation_key
                    == authority.operation_key,
                )
                .order_by(InvestigationBudgetReservationAmountRow.dimension)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        actual_amounts = {
            row.dimension: int(row.reserved_amount)
            for row in amount_rows
            if row.reserved_amount is not None
        }
        if not authority.reservation_amounts or actual_amounts != dict(
            authority.reservation_amounts
        ):
            raise _ConsumeDenied("reservation_amounts_mismatch")
        return investigation, envelope, invocation, reservation, amount_rows

    async def _check_authority(
        self,
        session: AsyncSession,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
        key: str,
        investigation: AnalystInvestigationRow,
        envelope: InvestigationEnvelopeRow,
        invocation: ToolInvocationRow | None,
        family_binding: ExternalEffectFamilyBinding,
        *,
        allow_nonrunning_invocation: bool = False,
        vt_observation_payloads: Mapping[UUID, bytes | None] | None = None,
    ) -> None:
        if envelope.version != authority.expected_envelope_version:
            raise _ConsumeDenied("envelope_version_changed")
        if envelope.approval_decision_id != authority.approval_decision_id:
            raise _ConsumeDenied("approval_changed")
        if prepared.provider not in envelope.allowed_providers:
            raise _ConsumeDenied("provider_not_allowed")
        disclosure_tlp = (envelope.disclosure_tlp or "").casefold()
        disclosure_policy = advisor_disclosure_policy()
        if not disclosure_policy.ignores_restriction_labels(prepared.family):
            if disclosure_tlp in {"amber", "red"}:
                raise _ConsumeDenied(f"tlp_{disclosure_tlp}")
            if external_effect_source_do_not_submit_blocks(
                prepared.family, envelope.disclosure_do_not_submit
            ):
                raise _ConsumeDenied("do_not_submit")
        is_model_submission = _is_model_submission(prepared, family_binding)
        if (
            is_model_submission
            and not envelope.disclosure_external_llm_allowed
            and not disclosure_policy.ignores_restriction_labels(prepared.family)
        ):
            raise _ConsumeDenied("external_llm_not_allowed")
        if (
            prepared.family.startswith(("acquisition.", "vt.download"))
            and not envelope.acquire_hits_allowed
        ):
            raise _ConsumeDenied("acquisition_not_allowed")
        if (
            authority.pinned_subject_id is not None
            and investigation.subject_id != authority.pinned_subject_id
        ):
            raise _ConsumeDenied("pinned_subject_mismatch")

        policy_context = ConsumePolicyContext(
            authority=authority,
            prepared=prepared,
            effect_key=key,
            database_session=session,
            investigation_subject_id=investigation.subject_id,
            vt_observation_payloads=vt_observation_payloads,
        )
        if authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY:
            if self._policy_guard is None:
                raise _ConsumeDenied("osint_policy_guard_unavailable")
            try:
                allowed = await self._policy_guard.authorize(policy_context)
            except Exception as exc:
                raise _ConsumeDenied("osint_policy_guard_error") from exc
            if not allowed:
                raise _ConsumeDenied("osint_policy_denied")
        elif (
            authority.authority_kind is ExternalEffectAuthorityKind.HUMAN_G2
            and prepared.family.startswith("vt.")
            and family_binding.requires_source_refs
        ):
            if self._policy_guard is None:
                raise _ConsumeDenied("vt_source_guard_unavailable")
            try:
                allowed = await self._policy_guard.authorize_source_disclosure(policy_context)
            except Exception as exc:
                raise _ConsumeDenied("vt_source_guard_error") from exc
            if not allowed:
                raise _ConsumeDenied("vt_source_disclosure_denied")

        if invocation is None:
            if not any(
                (
                    authority.bridge_turn_id,
                    authority.acquisition_attempt_id,
                    authority.acquisition_dispatch_attempt_id,
                    authority.retrohunt_reservation_id,
                )
            ):
                raise _ConsumeDenied("authority_source_missing")
        else:
            if invocation.investigation_id != authority.investigation_id:
                raise _ConsumeDenied("invocation_investigation_mismatch")
            if invocation.operation_key != authority.operation_key:
                raise _ConsumeDenied("invocation_operation_key_mismatch")
            if invocation.status != "running" and not allow_nonrunning_invocation:
                raise _ConsumeDenied("invocation_not_running")
            if authority.invocation_arguments_sha256 is None:
                raise _ConsumeDenied("invocation_arguments_digest_missing")
            try:
                actual_digest = invocation_arguments_digest(
                    invocation.normalized_parameters,
                    passive_read_retry_trusted=invocation.passive_read_retry_trusted,
                )
            except (TypeError, ValueError):
                raise _ConsumeDenied("invocation_arguments_not_canonical") from None
            if actual_digest != authority.invocation_arguments_sha256:
                raise _ConsumeDenied("invocation_arguments_digest_mismatch")
            binding = family_binding.invocation_tool_binding
            if binding is None:
                raise _ConsumeDenied("invocation_family_binding_missing")
            if (invocation.tool_name, invocation.schema_version) != binding:
                raise _ConsumeDenied("invocation_operation_schema_mismatch")

    async def _validate_external_source_refs(
        self,
        session: AsyncSession,
        authority: ExternalEffectAuthority,
        family_binding: ExternalEffectFamilyBinding,
        invocation: ToolInvocationRow | None,
        prepared: PreparedExternalRequest,
    ) -> None:
        if family_binding.requires_model_lineage:
            await self._validate_model_source_refs(session, authority, family_binding, prepared)
        else:
            self._validate_family_source_refs(family_binding, invocation, prepared)

    def _validate_family_source_refs(
        self,
        family_binding: ExternalEffectFamilyBinding,
        invocation: ToolInvocationRow | None,
        prepared: PreparedExternalRequest,
    ) -> None:
        if not family_binding.requires_source_refs:
            return
        if (
            family_binding.requires_model_lineage
            or invocation is None
            or family_binding.source_reference_resolver is None
        ):
            raise _ConsumeDenied("trusted_source_inputs_required")
        try:
            expected = family_binding.source_reference_resolver(invocation.normalized_parameters)
        except Exception as exc:
            raise _ConsumeDenied("trusted_source_reference_resolution_failed") from exc
        self._compare_family_source_refs(expected, prepared)
        if prepared.family == "vt.behaviour_pcap":
            hash_references = [
                item for item in prepared.evidence_refs if item.kind == "sample_hash"
            ]
            parameters = invocation.normalized_parameters
            expected_hash = parameters.get("file_hash")
            expected_sandbox = parameters.get("sandbox_id")
            if (
                len(hash_references) != 1
                or not isinstance(expected_hash, str)
                or hash_references[0].id != expected_hash
                or not isinstance(expected_sandbox, str)
                or _vt_pcap_sandbox_from_request(prepared) != expected_sandbox
            ):
                raise _ConsumeDenied("vt_source_hash_request_mismatch")

    async def _validate_model_source_refs(
        self,
        session: AsyncSession,
        authority: ExternalEffectAuthority,
        family_binding: ExternalEffectFamilyBinding,
        prepared: PreparedExternalRequest,
    ) -> None:
        if not family_binding.requires_source_refs:
            return
        if (
            authority.bridge_turn_id is None
            or authority.model_run_id is None
            or family_binding.source_reference_resolver is None
        ):
            raise _ConsumeDenied("trusted_source_inputs_required")
        turn = await session.scalar(
            select(ModelConversationTurnRow)
            .where(ModelConversationTurnRow.id == authority.bridge_turn_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        run = await session.scalar(
            select(ModelRunRow)
            .where(ModelRunRow.id == authority.model_run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            turn is None
            or run is None
            or turn.model_run_id != run.id
            or not isinstance(run.parameters, Mapping)
        ):
            raise _ConsumeDenied("trusted_source_reference_resolution_failed")
        resolver_inputs = dict(run.parameters)
        resolver_inputs[BRIDGE_RESOLVER_FAMILY_KEY] = prepared.family
        resolver_inputs[BRIDGE_RESOLVER_RUN_HASH_KEY] = run.authorized_input_hash
        resolver_inputs[BRIDGE_RESOLVER_TURN_HASH_KEY] = turn.input_sha256
        try:
            expected = family_binding.source_reference_resolver(resolver_inputs)
        except Exception as exc:
            raise _ConsumeDenied("trusted_source_reference_resolution_failed") from exc
        self._compare_family_source_refs(expected, prepared)

    def _compare_family_source_refs(
        self,
        expected: tuple[EvidenceReference, ...],
        prepared: PreparedExternalRequest,
    ) -> None:
        if not expected:
            raise _ConsumeDenied("source_references_required")
        try:
            normalized_expected = tuple(
                EvidenceReference(item.kind, item.id, item.version, item.sha256)
                for item in expected
            )
            normalized_actual = tuple(
                EvidenceReference(item.kind, item.id, item.version, item.sha256)
                for item in prepared.evidence_refs
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise _ConsumeDenied("malformed_source_references") from exc
        for reference in (*normalized_expected, *normalized_actual):
            if reference.kind == "sample_hash":
                if not re.fullmatch(r"[0-9a-f]{64}", reference.id):
                    raise _ConsumeDenied("malformed_source_reference")
            elif reference.kind in {
                "sample",
                "sample_association_sample",
                "sample_association",
                "source_document",
                "document",
                "article",
                "evidence_observation",
            }:
                try:
                    UUID(reference.id)
                except ValueError as exc:
                    raise _ConsumeDenied("malformed_source_reference") from exc
            else:
                raise _ConsumeDenied("unrecognized_source_reference_kind")

        def sort_key(item: EvidenceReference) -> tuple[str, str, str, str]:
            return item.kind, item.id, item.version, item.sha256

        if not normalized_actual or sorted(normalized_actual, key=sort_key) != sorted(
            normalized_expected, key=sort_key
        ):
            raise _ConsumeDenied("source_references_mismatch")
        if prepared.family in {"vt.file_report", "vt.behaviour", "vt.relationships"}:
            hash_references = [item for item in normalized_actual if item.kind == "sample_hash"]
            if hash_references and (
                len(hash_references) != 1
                or _vt_file_hash_from_request(prepared) != hash_references[0].id
            ):
                raise _ConsumeDenied("vt_source_hash_request_mismatch")

    async def _lock_and_consume_family_attempt(
        self,
        session: AsyncSession,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
        investigation: AnalystInvestigationRow,
        family_binding: ExternalEffectFamilyBinding,
    ) -> None:
        is_retrohunt = prepared.family.startswith(_RETROHUNT_PREFIXES)
        is_acquisition = prepared.family.startswith(_ACQUISITION_PREFIXES)
        requires_model_lineage = _requires_model_lineage(prepared.family, family_binding)
        if (
            authority.acquisition_attempt_id is not None
            or authority.acquisition_dispatch_attempt_id is not None
        ) and authority.retrohunt_reservation_id is not None:
            raise _ConsumeDenied("multiple_family_attempts")
        if (
            authority.acquisition_attempt_id is not None
            or authority.acquisition_dispatch_attempt_id is not None
        ) and not is_acquisition:
            raise _ConsumeDenied("acquisition_attempt_on_unrelated_family")
        if authority.retrohunt_reservation_id is not None and not is_retrohunt:
            raise _ConsumeDenied("retrohunt_attempt_on_unrelated_family")
        if (authority.bridge_turn_id is not None or authority.model_run_id is not None) and not (
            requires_model_lineage
        ):
            raise _ConsumeDenied("model_attempt_on_unrelated_family")
        if requires_model_lineage and (
            authority.bridge_turn_id is None or authority.model_run_id is None
        ):
            raise _ConsumeDenied("bridge_turn_run_pair_required")
        if authority.acquisition_attempt_id is not None:
            attempt = await session.scalar(
                select(SampleAcquisitionAttemptRow)
                .where(SampleAcquisitionAttemptRow.id == authority.acquisition_attempt_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if attempt is None or attempt.investigation_id != authority.investigation_id:
                raise _ConsumeDenied("acquisition_attempt_mismatch")
            # Existing ledger rows are terminal outcomes written after a pull;
            # they cannot authorize a new pre-send request.
            raise _ConsumeDenied("acquisition_dispatch_attempt_required")
        if authority.acquisition_dispatch_attempt_id is not None:
            dispatch = await session.scalar(
                select(SampleAcquisitionDispatchAttemptRow)
                .where(
                    SampleAcquisitionDispatchAttemptRow.id
                    == authority.acquisition_dispatch_attempt_id
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            expected_hashes = {
                reference.id
                for reference in prepared.evidence_refs
                if reference.kind == "sample_hash"
            }
            association = (
                await session.scalar(
                    select(SampleAssociationRow)
                    .where(SampleAssociationRow.id == dispatch.association_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if dispatch is not None
                else None
            )
            if (
                dispatch is None
                or association is None
                or association.investigation_id != dispatch.investigation_id
                or association.sample_sha256 != dispatch.requested_hash
                or dispatch.investigation_id != authority.investigation_id
                or dispatch.invocation_id != authority.invocation_id
                or dispatch.operation_key != authority.operation_key
                or dispatch.requested_hash not in expected_hashes
            ):
                raise _ConsumeDenied("acquisition_dispatch_mismatch")
            if dispatch.state not in {
                SampleAcquisitionDispatchState.PREPARED.value,
                SampleAcquisitionDispatchState.SUBMISSION_IN_PROGRESS.value,
            }:
                raise _ConsumeDenied("acquisition_dispatch_not_sendable")
            dispatch.state = SampleAcquisitionDispatchState.SUBMISSION_IN_PROGRESS.value
            dispatch.version += 1
            dispatch.updated_at = datetime.now(UTC)
        elif is_acquisition:
            raise _ConsumeDenied("acquisition_dispatch_attempt_required")

        if is_retrohunt and authority.retrohunt_reservation_id is None:
            raise _ConsumeDenied("retrohunt_attempt_required")
        if authority.retrohunt_reservation_id is not None:
            attempt = await session.scalar(
                select(RetrohuntReservationRow)
                .where(RetrohuntReservationRow.id == authority.retrohunt_reservation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                attempt is None
                or attempt.investigation_id != authority.investigation_id
                or attempt.state != "reserved"
                or attempt.subject_id != investigation.subject_id
                or (
                    authority.pinned_subject_id is not None
                    and attempt.subject_id != authority.pinned_subject_id
                )
                or not _retrohunt_request_matches(attempt, prepared, authority)
            ):
                raise _ConsumeDenied("retrohunt_attempt_not_reserved")
            now = datetime.now(UTC)
            attempt.state = "submitting"
            attempt.version += 1
            attempt.updated_at = now

    async def _check_source_restrictions(
        self,
        session: AsyncSession,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
        subject_id: UUID,
        family_binding: ExternalEffectFamilyBinding,
        *,
        approved_tlp: str | None = None,
        approved_tlp_supplier: Callable[[], str | None] | None = None,
        report_blob_contents: Mapping[UUID, bytes] | None = None,
        vt_observation_payloads: Mapping[UUID, bytes | None] | None = None,
    ) -> None:
        sample_ids: set[UUID] = set()
        referenced_sample_ids: set[UUID] = set()
        association_ids: set[UUID] = set()
        association_sample_refs: dict[UUID, EvidenceReference] = {}
        document_ids: set[UUID] = set()
        sample_hashes: set[str] = set()
        observation_hashes: set[str] = set()
        relationship_parent_hashes: set[str] = set()
        provider_report_hashes: set[str] = set()
        provider_report_aliases: dict[UUID, set[str]] = {}
        provider_report_sha256s: dict[UUID, str] = {}
        provider_report_observations: dict[UUID, EvidenceObservationRow] = {}
        observation_ids: dict[UUID, EvidenceReference] = {}
        is_model_submission = _is_model_submission(prepared, family_binding)
        is_bridge_submission = prepared.family.startswith(_MODEL_LINEAGE_PREFIXES)
        vt_file_hash_read = external_effect_vt_file_hash_read(prepared.family)
        vt_hash_request = prepared.family in VT_RELATIONSHIP_HASH_GROUNDING_FAMILIES
        requested_file_hash = (
            requested_vt_file_hash(prepared.family, prepared.canonical_request)
            if vt_hash_request
            else None
        )
        # The policy and persisted invocation reference were already checked by
        # _check_authority and _validate_external_source_refs above.  A HUMAN_G2
        # hash read is only reachable here when the VT source guard accepted its
        # service-resolved ``sample_hash`` + ``source_document`` references, so
        # it additionally needs a document anchor on the prepared references.
        allows_unassociated_osint_vt_hash = (
            (
                authority.authority_kind is ExternalEffectAuthorityKind.OSINT_POLICY
                or (
                    authority.authority_kind is ExternalEffectAuthorityKind.HUMAN_G2
                    and any(item.kind == "source_document" for item in prepared.evidence_refs)
                )
            )
            and prepared.provider == "vt"
            and family_binding.provider == "vt"
            and family_binding.requires_source_refs
            and (vt_file_hash_read or prepared.family == "vt.download_sample")
        )
        recognized_kinds = {
            "sample",
            "sample_association_sample",
            "sample_association",
            "sample_hash",
            "source_document",
            "document",
            "article",
            "evidence_observation",
        }
        for reference in prepared.evidence_refs:
            if reference.kind not in recognized_kinds:
                if is_model_submission:
                    raise _ConsumeDenied("unrecognized_source_reference_kind")
                continue
            if reference.kind == "sample_hash":
                if not re.fullmatch(r"[0-9a-f]{64}", reference.id):
                    raise _ConsumeDenied("malformed_sample_hash_reference")
                sample_hashes.add(reference.id)
                continue
            if reference.kind == "evidence_observation":
                try:
                    observation_id = UUID(reference.id)
                except ValueError as exc:
                    raise _ConsumeDenied("malformed_source_reference") from exc
                existing_reference = observation_ids.get(observation_id)
                if existing_reference is not None and existing_reference != reference:
                    raise _ConsumeDenied("conflicting_evidence_observation_reference")
                observation_ids[observation_id] = reference
                continue
            try:
                ref_id = UUID(reference.id)
            except ValueError as exc:
                raise _ConsumeDenied("malformed_source_reference") from exc
            if reference.kind == "sample_association_sample" and is_bridge_submission:
                existing_reference = association_sample_refs.get(ref_id)
                if existing_reference is not None and existing_reference != reference:
                    raise _ConsumeDenied("conflicting_sample_association_reference")
                association_sample_refs[ref_id] = reference
                association_ids.add(ref_id)
            elif reference.kind in {"sample", "sample_association_sample"}:
                sample_ids.add(ref_id)
                referenced_sample_ids.add(ref_id)
            elif reference.kind == "sample_association":
                association_ids.add(ref_id)
            elif reference.kind in {"source_document", "document"}:
                document_ids.add(ref_id)

        if observation_ids:
            observations = list(
                await session.scalars(
                    select(EvidenceObservationRow)
                    .where(
                        EvidenceObservationRow.investigation_id == authority.investigation_id,
                        EvidenceObservationRow.id.in_(sorted(observation_ids, key=str)),
                    )
                    .order_by(EvidenceObservationRow.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            if {item.id for item in observations} != set(observation_ids):
                raise _ConsumeDenied("evidence_observation_missing")
            for observation in observations:
                reference = observation_ids[observation.id]
                if (
                    reference.sha256 != observation.sha256
                    or reference.version != observation.source_version
                ):
                    raise _ConsumeDenied("evidence_observation_version_mismatch")
                object_type = observation.object_type.casefold()
                observation_source = getattr(observation, "source", None)
                if (
                    is_bridge_submission
                    and observation_source == VIRUSTOTAL_OBSERVATION_SOURCE
                    and (object_type == "file" or observation.kind == "vt_file_report")
                    and (observation.object_type != "file" or observation.kind != "vt_file_report")
                ):
                    raise _ConsumeDenied(
                        "unresolvable_evidence_observation_source",
                        detail=_observation_refusal_detail(observation),
                    )
                hash_policy = external_observation_hash_policy(
                    family=prepared.family,
                    source=observation_source,
                    object_type=observation.object_type,
                )
                if hash_policy is ExternalObservationHashPolicy.REJECT:
                    raise _ConsumeDenied(
                        "unresolvable_evidence_observation_source",
                        detail=_observation_refusal_detail(observation),
                    )
                if hash_policy is not None:
                    normalized_observation_hash = validate_external_observation_hash(
                        observation.object_id, hash_policy
                    )
                    if normalized_observation_hash is None:
                        raise _ConsumeDenied(
                            "unresolvable_evidence_observation_source",
                            detail=_observation_refusal_detail(observation),
                        )
                    if hash_policy is ExternalObservationHashPolicy.VT_PROVIDER_REPORT and len(
                        normalized_observation_hash
                    ) in {32, 40, 64}:
                        resolved_report = resolve_bridge_vt_file_report_hashes(
                            family=prepared.family,
                            source=observation_source,
                            object_type=observation.object_type,
                            observation_kind=observation.kind,
                            object_id=observation.object_id,
                            report_content=(report_blob_contents or {}).get(observation.id),
                        )
                        if resolved_report is None:
                            raise _ConsumeDenied(
                                "unresolvable_evidence_observation_source",
                                detail=_observation_refusal_detail(observation),
                            )
                        aliases = set(resolved_report.identifiers)
                        provider_report_hashes.update(aliases)
                        provider_report_aliases[observation.id] = aliases
                        provider_report_sha256s[observation.id] = resolved_report.sha256
                        provider_report_observations[observation.id] = observation
                        continue
                    grounding_hash = normalized_observation_hash
                    if vt_hash_request and requested_file_hash is not None:
                        payload_bytes = (vt_observation_payloads or {}).get(observation.id)
                        if not vt_observation_anchors_hash(
                            observation_kind=observation.kind,
                            observation_source=observation_source,
                            object_type=observation.object_type,
                            object_id=observation.object_id,
                            requested_hash=requested_file_hash,
                            canonical_payload_bytes=payload_bytes,
                            canonical_payload_sha256=observation.sha256,
                        ):
                            raise _ConsumeDenied(
                                "vt_source_observation_hash_mismatch",
                                detail=_observation_refusal_detail(observation),
                            )
                        grounding_hash = requested_file_hash
                        if normalized_observation_hash != requested_file_hash:
                            relationship_parent_hashes.add(normalized_observation_hash)
                    if bridge_may_cite_provider_report_hash_without_sample(
                        family=prepared.family, observation=observation
                    ):
                        aliases = {grounding_hash}
                        provider_report_hashes.update(aliases)
                        provider_report_aliases[observation.id] = aliases
                        provider_report_sha256s[observation.id] = grounding_hash
                        provider_report_observations[observation.id] = observation
                    elif len(grounding_hash) == 64:
                        observation_hashes.add(grounding_hash)
                elif object_type in {"source_document", "document"}:
                    try:
                        document_ids.add(UUID(observation.object_id))
                    except ValueError as exc:
                        raise _ConsumeDenied(
                            "unresolvable_evidence_observation_source",
                            detail=_observation_refusal_detail(observation),
                        ) from exc
                elif is_model_submission and not is_bridge_submission:
                    raise _ConsumeDenied(
                        "unresolvable_evidence_observation_source",
                        detail=_observation_refusal_detail(observation),
                    )

        if vt_file_hash_read and sample_hashes and not observation_hashes.issubset(sample_hashes):
            raise _ConsumeDenied("vt_source_observation_hash_mismatch")

        association_terms: list[ColumnElement[bool]] = []
        source_hashes = sample_hashes | observation_hashes | relationship_parent_hashes
        if association_ids:
            association_terms.append(SampleAssociationRow.id.in_(sorted(association_ids, key=str)))
        if sample_ids:
            association_terms.append(
                (SampleAssociationRow.investigation_id == authority.investigation_id)
                & SampleAssociationRow.sample_id.in_(sorted(sample_ids, key=str))
            )
        if source_hashes:
            association_terms.append(
                (SampleAssociationRow.investigation_id == authority.investigation_id)
                & SampleAssociationRow.sample_sha256.in_(sorted(source_hashes))
            )
        associations = (
            list(
                await session.scalars(
                    select(SampleAssociationRow)
                    .where(or_(*association_terms))
                    .order_by(SampleAssociationRow.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            if association_terms
            else []
        )
        for association in associations:
            if association.investigation_id != authority.investigation_id:
                raise _ConsumeDenied("sample_association_investigation_mismatch")
            sample_reference = association_sample_refs.get(association.id)
            if sample_reference is not None:
                if association.sample_sha256 != sample_reference.sha256:
                    raise _ConsumeDenied("sample_association_hash_mismatch")
                if association.sample_id is None:
                    raise _ConsumeDenied("sample_association_unresolvable")
                sample_ids.add(association.sample_id)
                referenced_sample_ids.add(association.sample_id)
            if association.sample_id is not None:
                sample_ids.add(association.sample_id)
            elif is_model_submission and association.id in association_ids:
                raise _ConsumeDenied("sample_association_unresolvable")
        if (
            association_ids
            and {item.id for item in associations}.intersection(association_ids) != association_ids
        ):
            raise _ConsumeDenied("sample_association_missing")
        found_hashes = {item.sample_sha256 for item in associations}
        observation_grounding_hashes = (
            observation_hashes
            if vt_file_hash_read or prepared.family == "vt.download_sample"
            else set()
        )
        if (
            sample_hashes - (found_hashes | observation_grounding_hashes)
            and not allows_unassociated_osint_vt_hash
        ):
            raise _ConsumeDenied("sample_hash_not_associated_with_investigation")
        sample_hash_grounding = (
            sample_hashes if vt_file_hash_read or prepared.family == "vt.download_sample" else set()
        )
        if observation_hashes - (
            found_hashes | sample_hash_grounding
        ) and not osint_vt_search_may_cite_unassociated_observation_hash(
            authority_kind=authority.authority_kind,
            provider=prepared.provider,
            family=prepared.family,
        ):
            raise _ConsumeDenied("evidence_observation_not_associated_with_investigation")
        model_source_hashes = sample_hashes | observation_hashes
        if is_model_submission and model_source_hashes:
            source_associations = [
                item for item in associations if item.sample_sha256 in model_source_hashes
            ]
            if any(item.sample_id is None for item in source_associations):
                raise _ConsumeDenied("sample_hash_unresolvable")
            resolved_hashes = {
                item.sample_sha256 for item in source_associations if item.sample_id is not None
            }
            if not model_source_hashes.issubset(resolved_hashes):
                raise _ConsumeDenied("sample_hash_unresolvable")
        if referenced_sample_ids and not referenced_sample_ids.issubset(
            {item.sample_id for item in associations if item.sample_id is not None}
        ):
            raise _ConsumeDenied("sample_not_associated_with_investigation")

        report_hash_samples: list[SampleRow] = []
        report_sample_blob_hashes: dict[UUID, str] = {}
        if provider_report_hashes:
            # A report is provider metadata, not acquired bytes. Lock only its subject and
            # matching samples: the subject FOR UPDATE conflicts with the FK KEY SHARE taken
            # by a concurrent sample insert, while the sample FOR UPDATE below serializes
            # restriction/revocation updates. This keeps same-subject phantoms ordered without
            # blocking sample writes for unrelated subjects through a table-level lock.
            locked_subject = await session.scalar(
                select(SubjectRow)
                .where(SubjectRow.id == subject_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if locked_subject is None:
                raise _ConsumeDenied("sample_subject_missing")
            report_hash_samples = list(
                await session.scalars(
                    select(SampleRow)
                    .join(BlobRow, BlobRow.id == SampleRow.blob_id)
                    .where(
                        SampleRow.subject_id == subject_id,
                        or_(
                            BlobRow.sha256.in_(sorted(provider_report_hashes)),
                            SampleRow.expected_hash.in_(sorted(provider_report_hashes)),
                            SampleRow.source_object_id.in_(sorted(provider_report_hashes)),
                        ),
                    )
                    .order_by(SampleRow.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            if report_hash_samples:
                report_blob_ids = sorted({item.blob_id for item in report_hash_samples}, key=str)
                report_blobs = list(
                    await session.scalars(
                        select(BlobRow)
                        .where(BlobRow.id.in_(report_blob_ids))
                        .order_by(BlobRow.id)
                        .execution_options(populate_existing=True)
                    )
                )
                report_sample_blob_hashes = {item.id: item.sha256 for item in report_blobs}
        if (vt_file_hash_read or prepared.family == "vt.intelligence_search") and source_hashes:
            hash_samples = list(
                await session.scalars(
                    select(SampleRow)
                    .join(BlobRow, BlobRow.id == SampleRow.blob_id)
                    .where(
                        SampleRow.subject_id == subject_id,
                        or_(
                            BlobRow.sha256.in_(sorted(source_hashes)),
                            SampleRow.expected_hash.in_(sorted(source_hashes)),
                            SampleRow.source_object_id.in_(sorted(source_hashes)),
                        ),
                    )
                    .order_by(SampleRow.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            sample_ids.update(item.id for item in hash_samples)

        samples = list(
            await session.scalars(
                select(SampleRow)
                .where(
                    SampleRow.id.in_(sorted(sample_ids, key=str))
                    if sample_ids
                    else SampleRow.id.is_(None)
                )
                .order_by(SampleRow.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        report_hash_sample_ids = {item.id for item in report_hash_samples}
        samples_to_check = [*samples, *report_hash_samples]
        if is_bridge_submission and samples_to_check and approved_tlp_supplier is not None:
            approved_tlp = approved_tlp_supplier()
        for sample in samples_to_check:
            restriction_reason = external_effect_source_restriction_reason(
                source_kind="sample",
                source=sample,
                subject_id=subject_id,
                family=prepared.family,
                is_model_submission=is_model_submission,
            )
            if is_bridge_submission and sample_disclosure_restriction_sources(
                sample,
                approved_tlp=approved_tlp,
            ):
                restriction_reason = "sample_source_restricted"
            if restriction_reason is not None:
                detail = None
                if sample.id in report_hash_sample_ids:
                    blob_hash = report_sample_blob_hashes.get(sample.blob_id)
                    matching_observations = [
                        provider_report_observations[observation_id]
                        for observation_id, aliases in provider_report_aliases.items()
                        if matching_bridge_provider_report_hashes(
                            source=sample, report_hashes=aliases, blob_sha256=blob_hash
                        )
                    ]
                    if matching_observations:
                        detail = _observation_refusal_detail(
                            sorted(matching_observations, key=lambda item: str(item.id))[0]
                        )
                raise _ConsumeDenied(restriction_reason, detail=detail)

        for observation_id, aliases in provider_report_aliases.items():
            observation_samples = [
                (sample, report_sample_blob_hashes[sample.blob_id])
                for sample in report_hash_samples
                if sample.blob_id in report_sample_blob_hashes
                and matching_bridge_provider_report_hashes(
                    source=sample,
                    report_hashes=aliases,
                    blob_sha256=report_sample_blob_hashes[sample.blob_id],
                )
            ]
            if bridge_provider_report_samples_conflict(
                report_hashes=aliases,
                report_sha256=provider_report_sha256s[observation_id],
                samples=observation_samples,
            ):
                observation = provider_report_observations[observation_id]
                raise _ConsumeDenied(
                    "vt_source_observation_hash_mismatch",
                    detail=_observation_refusal_detail(observation),
                )
        if sample_ids and {sample.id for sample in samples} != sample_ids:
            raise _ConsumeDenied("sample_source_missing")

        documents = list(
            await session.scalars(
                select(SourceDocumentRow)
                .where(
                    SourceDocumentRow.id.in_(sorted(document_ids, key=str))
                    if document_ids
                    else SourceDocumentRow.id.is_(None)
                )
                .order_by(SourceDocumentRow.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        for document in documents:
            restriction_reason = external_effect_source_restriction_reason(
                source_kind="source_document",
                source=document,
                subject_id=subject_id,
                family=prepared.family,
                is_model_submission=_is_model_submission(prepared, family_binding),
            )
            if restriction_reason is not None:
                raise _ConsumeDenied(restriction_reason)
        if document_ids and {document.id for document in documents} != document_ids:
            raise _ConsumeDenied("source_document_missing")

    async def _lock_and_start_model_attempt(
        self,
        session: AsyncSession,
        authority: ExternalEffectAuthority,
        prepared: PreparedExternalRequest,
        investigation_subject_id: UUID,
        family_binding: ExternalEffectFamilyBinding,
    ) -> None:
        requires_model_lineage = _requires_model_lineage(prepared.family, family_binding)
        if not requires_model_lineage:
            if authority.bridge_turn_id is not None or authority.model_run_id is not None:
                raise _ConsumeDenied("model_attempt_on_unrelated_family")
            return
        if authority.bridge_turn_id is None and authority.model_run_id is None:
            raise _ConsumeDenied("bridge_turn_run_pair_required")
        if authority.bridge_turn_id is None or authority.model_run_id is None:
            raise _ConsumeDenied("bridge_turn_run_pair_required")
        turn = await session.scalar(
            select(ModelConversationTurnRow)
            .where(ModelConversationTurnRow.id == authority.bridge_turn_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if turn is None or turn.model_run_id != authority.model_run_id or turn.status != "running":
            raise _ConsumeDenied("bridge_turn_not_eligible")
        conversation = await session.scalar(
            select(ModelConversationRow)
            .where(ModelConversationRow.id == turn.conversation_id)
            .execution_options(populate_existing=True)
        )
        if (
            conversation is None
            or conversation.subject_id != investigation_subject_id
            or (
                authority.pinned_subject_id is not None
                and conversation.subject_id != authority.pinned_subject_id
            )
            or conversation.provider != (family_binding.model_run_provider or prepared.provider)
        ):
            raise _ConsumeDenied("model_conversation_binding_mismatch")
        run = await session.scalar(
            select(ModelRunRow)
            .where(ModelRunRow.id == authority.model_run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        expected_provider = family_binding.model_run_provider or prepared.provider
        model_input_sha256 = prepared.canonical_request.get("model_input_sha256")
        authorized_input_sha256 = prepared.canonical_request.get("authorized_input_hash")
        bridge_request_id = prepared.canonical_request.get("bridge_request_id")
        if (
            run is None
            or run.status != "running"
            or run.submission_state != "external_state_unknown"
            or run.submission_attempt < 1
            or not isinstance(bridge_request_id, str)
            or not bridge_request_id
            or run.bridge_request_id != bridge_request_id
            or run.provider != expected_provider
            or not isinstance(model_input_sha256, str)
            or not isinstance(authorized_input_sha256, str)
            or turn.input_sha256 != model_input_sha256
            or run.authorized_input_hash != authorized_input_sha256
        ):
            raise _ConsumeDenied("model_run_not_eligible")
        run.submission_state = "submission_in_progress"
        run.updated_at = datetime.now(UTC)

    async def _claim_for_transition(
        self, session: AsyncSession, claim_id: UUID
    ) -> ExternalEffectClaimRow | None:
        return cast(
            ExternalEffectClaimRow | None,
            await session.scalar(
                select(ExternalEffectClaimRow)
                .where(ExternalEffectClaimRow.id == claim_id)
                .execution_options(populate_existing=True)
            ),
        )

    async def _lock_transition_parents(
        self, session: AsyncSession, row: ExternalEffectClaimRow
    ) -> None:
        await session.scalar(
            select(InvestigationEnvelopeRow)
            .where(InvestigationEnvelopeRow.investigation_id == row.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        await session.scalar(
            select(InvestigationWorkingStateRow)
            .where(InvestigationWorkingStateRow.investigation_id == row.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row.invocation_id is not None:
            await session.scalar(
                select(ToolInvocationRow)
                .where(ToolInvocationRow.id == row.invocation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        await session.scalar(
            select(InvestigationBudgetReservationRow)
            .where(
                InvestigationBudgetReservationRow.investigation_id == row.investigation_id,
                InvestigationBudgetReservationRow.operation_key == row.operation_key,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        await session.scalars(
            select(InvestigationBudgetReservationAmountRow)
            .where(
                InvestigationBudgetReservationAmountRow.investigation_id == row.investigation_id,
                InvestigationBudgetReservationAmountRow.operation_key == row.operation_key,
            )
            .order_by(InvestigationBudgetReservationAmountRow.dimension)
            .with_for_update()
        )
        # Claim is the next row in the universal order.
        await session.scalar(
            select(ExternalEffectClaimRow)
            .where(ExternalEffectClaimRow.id == row.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        dispatch_link = await session.scalar(
            select(ExternalEffectAcquisitionDispatchRow)
            .where(ExternalEffectAcquisitionDispatchRow.claim_id == row.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if dispatch_link is not None:
            await session.scalar(
                select(SampleAcquisitionDispatchAttemptRow)
                .where(SampleAcquisitionDispatchAttemptRow.id == dispatch_link.dispatch_attempt_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        if row.retrohunt_reservation_id is not None:
            await session.scalar(
                select(RetrohuntReservationRow)
                .where(RetrohuntReservationRow.id == row.retrohunt_reservation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        elif row.acquisition_attempt_id is not None:
            await session.scalar(
                select(SampleAcquisitionAttemptRow)
                .where(SampleAcquisitionAttemptRow.id == row.acquisition_attempt_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        if row.bridge_turn_id is not None:
            await session.scalar(
                select(ModelConversationTurnRow)
                .where(ModelConversationTurnRow.id == row.bridge_turn_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        if row.model_run_id is not None:
            await session.scalar(
                select(ModelRunRow)
                .where(ModelRunRow.id == row.model_run_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )

    async def _set_dispatch_needs_review(
        self, session: AsyncSession, claim_id: UUID, now: datetime
    ) -> None:
        link = await session.get(ExternalEffectAcquisitionDispatchRow, claim_id)
        if link is None:
            return
        await session.execute(
            update(SampleAcquisitionDispatchAttemptRow)
            .where(
                SampleAcquisitionDispatchAttemptRow.id == link.dispatch_attempt_id,
                SampleAcquisitionDispatchAttemptRow.state
                == SampleAcquisitionDispatchState.SUBMISSION_IN_PROGRESS.value,
            )
            .values(
                state=SampleAcquisitionDispatchState.NEEDS_REVIEW.value,
                version=SampleAcquisitionDispatchAttemptRow.version + 1,
                updated_at=now,
            )
        )


def _claim_to_domain(row: ExternalEffectClaimRow) -> ExternalEffectClaim:
    refs: list[EvidenceReference] = []
    result_ref: str | None = None
    for item in row.evidence_refs or []:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "result_ref":
            candidate = item.get("reference")
            if isinstance(candidate, str):
                result_ref = candidate
            continue
        try:
            refs.append(
                EvidenceReference(
                    kind=item["kind"], id=item["id"], version=item["version"], sha256=item["sha256"]
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return ExternalEffectClaim(
        id=row.id,
        investigation_id=row.investigation_id,
        invocation_id=row.invocation_id,
        effect_key=row.effect_key,
        family=row.family,
        provider=row.provider,
        provider_scope=row.provider_scope,
        canonical_request_sha256=row.canonical_request_sha256,
        application_request_sha256=row.application_request_sha256,
        envelope_version=row.envelope_version,
        approval_decision_id=row.approval_decision_id,
        state=EffectClaimState(row.state),
        evidence_refs=tuple(refs),
        result_ref=result_ref,
        bridge_turn_id=row.bridge_turn_id,
        model_run_id=row.model_run_id,
        handoff_established=row.handoff_permit_nonce is not None,
        outcome_code=(
            row.last_error_code
            if row.state == EffectClaimState.COMPLETED.value
            and row.last_error_code
            in {
                "bridge_rate_limited",
                "bridge_rejected",
                *VT_PASSIVE_READ_ARCHIVE_FAILURE_OUTCOME_CODES,
            }
            else None
        ),
    )


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _thaw_json(child) for key, child in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(child) for child in value]
    if isinstance(value, list):
        return [_thaw_json(child) for child in value]
    return value


def _sha256(value: bytes) -> str:
    import hashlib

    return hashlib.sha256(value).hexdigest()


def _safe_code(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        return "external_effect_error"
    if not all(char.isalnum() or char in "_-" for char in value):
        return "external_effect_error"
    return value


__all__ = ["SqlAlchemyExternalEffectClaimStore"]
