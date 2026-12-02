"""SQLAlchemy repositories for the durable investigation contracts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from cti_app.application.context_pagination import (
    KeysetPageV1,
    decode_keyset_cursor,
    decode_keyset_sort_key,
    make_keyset_page,
)
from cti_app.application.investigation_persistence import (
    InvestigationBudgetSnapshot,
    VersionConflictError,
    _same_detection_candidate_version,
)
from cti_app.application.investigation_state import InvestigationStateVersionConflict
from cti_app.domain.analyst_opinion import (
    AnalystOpinionStatus,
    AnalystOpinionV1,
    OpinionBlock,
    OpinionBlockType,
    OpinionClaimQualification,
    OpinionOperatorFigureV1,
    OpinionProtocolFigureV1,
    validate_analyst_opinion_rebase,
)
from cti_app.domain.investigation import (
    AgendaItem,
    BudgetDimension,
    BudgetReservation,
    BudgetReservationStatus,
    DetectionCandidateProvenance,
    DetectionCandidateStatus,
    DetectionCandidateVersion,
    DisclosureBounds,
    EnvelopeAuthorityKind,
    EvidenceKind,
    EvidenceObservation,
    FindingAssessment,
    FindingKind,
    InvestigationAgenda,
    InvestigationBudget,
    InvestigationEnvelope,
    InvestigationExecutionMode,
    InvestigationFinding,
    MotifProvenance,
    NoveltyClass,
    QualificationActorKind,
    QualificationChange,
    SampleAssociation,
    SampleOrigin,
    SampleQualification,
    TLPLevel,
    ToolInvocation,
    ToolInvocationActorKind,
    ToolInvocationStatus,
    thaw_json,
)
from cti_app.domain.investigation_experiment import InvestigationExperimentV1
from cti_app.domain.investigation_state import (
    Hypothesis,
    HypothesisStatus,
    InvestigationWorkingState,
    StopReason,
)
from cti_app.infrastructure.database.models.core import BlobRow, SampleRow
from cti_app.infrastructure.database.models.investigation import (
    AnalystOpinionVersionRow,
    DetectionCandidateMotifObservationRow,
    DetectionCandidateMotifRow,
    DetectionCandidateTestRefRow,
    DetectionCandidateVersionRow,
    EvidenceObservationRow,
    InvestigationBudgetLimitRow,
    InvestigationBudgetRecordRow,
    InvestigationBudgetReservationAmountRow,
    InvestigationBudgetReservationRow,
    InvestigationEnvelopeRow,
    InvestigationFindingClaimRow,
    InvestigationFindingObservationRow,
    InvestigationFindingVersionRow,
    InvestigationWorkingStateRow,
    QualificationChangeRow,
    SampleAssociationVersionRow,
    ToolInvocationRow,
)
from cti_app.infrastructure.database.models.investigation import (
    SampleAssociationRow as SampleAssociationIdentityRow,
)
from cti_app.infrastructure.database.models.production import AnalystInvestigationRow

_CANDIDATE_PROVENANCE_PREFIX = "detection-candidate-provenance.v1:"
_CANDIDATE_PROVENANCE_MOTIF = "__candidate_provenance__"


def _budget_to_payload(budget: InvestigationBudget) -> dict[str, Any]:
    return {
        "limits": {dimension.value: amount for dimension, amount in budget.limits.items()},
        "reservations": [
            {
                "operation_key": reservation.operation_key,
                "amounts": {
                    dimension.value: amount for dimension, amount in reservation.amounts.items()
                },
                "status": reservation.status.value,
                "committed_amounts": {
                    dimension.value: amount
                    for dimension, amount in reservation.committed_amounts.items()
                },
            }
            for reservation in budget.reservations
        ],
    }


def _budget_from_payload(payload: Mapping[str, Any]) -> InvestigationBudget:
    limits = {BudgetDimension(key): amount for key, amount in dict(payload["limits"]).items()}
    budget = InvestigationBudget(limits=limits)
    for value in payload["reservations"]:
        amounts = {BudgetDimension(key): amount for key, amount in dict(value["amounts"]).items()}
        operation_key = str(value["operation_key"])
        status = BudgetReservationStatus(value["status"])
        committed = {
            BudgetDimension(key): amount for key, amount in dict(value["committed_amounts"]).items()
        }
        budget.restore_reservation(
            BudgetReservation(
                operation_key=operation_key,
                amounts=amounts,
                status=status,
                committed_amounts=committed,
            )
        )
    return budget


def _budget_dimension_amounts(value: Mapping[str, int]) -> dict[BudgetDimension, int]:
    return {BudgetDimension(key): amount for key, amount in value.items()}


def _budget_amounts_to_json(value: Mapping[BudgetDimension, int]) -> dict[str, int]:
    return {dimension.value: amount for dimension, amount in value.items()}


def _keyset_predicate(
    sort_column: Any,
    id_column: Any,
    *,
    sort_key: datetime | None,
    item_id: UUID,
    descending: bool,
) -> Any:
    """Build the stable timestamp/UUID seek with NULL timestamps ordered last."""
    id_after = id_column < item_id if descending else id_column > item_id
    if sort_key is None:
        return and_(sort_column.is_(None), id_after)
    sort_after = sort_column < sort_key if descending else sort_column > sort_key
    return or_(sort_after, and_(sort_column == sort_key, id_after), sort_column.is_(None))


class SqlAlchemyToolInvocationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @asynccontextmanager
    async def lock_operation_prefix(self, operation_prefix: str) -> AsyncIterator[None]:
        """Serialize idempotency-prefix admission across database workers.

        PostgreSQL releases this transaction-scoped lock at the invocation's
        RUNNING commit, after which a retry sees the durable row before it can
        dispatch another effect.
        """
        digest = hashlib.blake2b(
            operation_prefix.encode("utf-8"), digest_size=8, person=b"autowork-op-key"
        ).digest()
        lock_key = int.from_bytes(digest, byteorder="big", signed=True)
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": lock_key}
        )
        yield

    async def get(self, invocation_id: UUID) -> ToolInvocation | None:
        row = await self._session.scalar(
            select(ToolInvocationRow)
            .where(ToolInvocationRow.id == invocation_id)
            .execution_options(populate_existing=True)
        )
        return _tool_invocation_from_row(row) if row is not None else None

    async def get_by_operation_key(self, operation_key: str) -> ToolInvocation | None:
        row = await self._session.scalar(
            select(ToolInvocationRow)
            .where(ToolInvocationRow.operation_key == operation_key)
            .execution_options(populate_existing=True)
        )
        return _tool_invocation_from_row(row) if row is not None else None

    async def list_for_investigation(self, investigation_id: UUID) -> tuple[ToolInvocation, ...]:
        rows = await self._session.scalars(
            select(ToolInvocationRow)
            .where(ToolInvocationRow.investigation_id == investigation_id)
            .order_by(ToolInvocationRow.created_at, ToolInvocationRow.id)
            .execution_options(populate_existing=True)
        )
        return tuple(_tool_invocation_from_row(row) for row in rows)

    async def page_for_investigation(
        self,
        investigation_id: UUID,
        *,
        cursor: str | None,
        limit: int,
        descending: bool = False,
        section: str = "tool_invocations",
    ) -> KeysetPageV1[ToolInvocation]:
        if not 1 <= limit <= 1_000:
            raise ValueError("Context page limit must be between 1 and 1000")
        decoded = decode_keyset_cursor(
            cursor,
            section=section,
            investigation_id=investigation_id,
            descending=descending,
        )
        statement = select(ToolInvocationRow).where(
            ToolInvocationRow.investigation_id == investigation_id
        )
        if decoded is not None:
            statement = statement.where(
                _keyset_predicate(
                    ToolInvocationRow.created_at,
                    ToolInvocationRow.id,
                    sort_key=datetime.fromisoformat(decoded["sort_key"]),
                    item_id=UUID(decoded["item_id"]),
                    descending=descending,
                )
            )
        total = await self._session.scalar(
            select(func.count())
            .select_from(ToolInvocationRow)
            .where(ToolInvocationRow.investigation_id == investigation_id)
        )
        order = (
            (ToolInvocationRow.created_at.desc(), ToolInvocationRow.id.desc())
            if descending
            else (ToolInvocationRow.created_at, ToolInvocationRow.id)
        )
        rows = await self._session.scalars(
            statement.order_by(*order).limit(limit + 1).execution_options(populate_existing=True)
        )
        items = tuple(_tool_invocation_from_row(row) for row in rows)
        return make_keyset_page(
            section=section,
            investigation_id=investigation_id,
            items=items,
            total=int(total or 0),
            limit=limit,
            cursor=cursor,
            position=lambda item: (item.created_at, item.id),
            descending=descending,
        )

    async def add_if_absent(self, invocation: ToolInvocation) -> ToolInvocation:
        existing_id = await self.get(invocation.id)
        if existing_id is not None:
            if existing_id != invocation:
                raise ValueError("Invocation id is already used")
            return existing_id

        statement = (
            insert(ToolInvocationRow)
            .values(**_tool_invocation_values(invocation))
            .on_conflict_do_nothing(index_elements=[ToolInvocationRow.operation_key])
            .returning(ToolInvocationRow.id)
        )
        inserted_id = await self._session.scalar(statement)
        if inserted_id is not None:
            return invocation

        existing = await self.get_by_operation_key(invocation.operation_key)
        if existing is None:
            raise RuntimeError("Conflicting tool invocation was not visible after insert")
        if (
            existing.investigation_id != invocation.investigation_id
            or existing.tool_name != invocation.tool_name
            or existing.schema_version != invocation.schema_version
            or existing.normalized_parameters != invocation.normalized_parameters
        ):
            raise ValueError("An operation key cannot identify different invocation content")
        return existing

    async def update_if_version(
        self, invocation: ToolInvocation, *, expected_version: int
    ) -> ToolInvocation:
        current = await self.get(invocation.id)
        if current == invocation:
            return invocation
        if current is None or current.version != expected_version:
            raise VersionConflictError("Tool invocation version changed")
        if (
            invocation.operation_key != current.operation_key
            or invocation.investigation_id != current.investigation_id
            or invocation.tool_name != current.tool_name
            or invocation.schema_version != current.schema_version
            or invocation.normalized_parameters != current.normalized_parameters
            or invocation.purpose != current.purpose
            or invocation.version != expected_version + 1
        ):
            raise ValueError(
                "Tool invocation updates must preserve identity and advance one version"
            )

        result = await self._session.execute(
            update(ToolInvocationRow)
            .where(
                ToolInvocationRow.id == invocation.id,
                ToolInvocationRow.version == expected_version,
            )
            .values(
                status=invocation.status.value,
                reserved_budget=_budget_amounts_to_json(invocation.reserved_budget),
                consumed_budget=_budget_amounts_to_json(invocation.consumed_budget),
                response_refs=[str(item) for item in invocation.response_refs],
                updated_at=invocation.updated_at,
                version=invocation.version,
            )
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            refreshed = await self.get(invocation.id)
            if refreshed == invocation:
                return invocation
            raise VersionConflictError("Tool invocation version changed")
        await self._session.flush()
        return invocation


def _tool_invocation_values(invocation: ToolInvocation) -> dict[str, Any]:
    return {
        "id": invocation.id,
        "investigation_id": invocation.investigation_id,
        "operation_key": invocation.operation_key,
        "tool_name": invocation.tool_name,
        "schema_version": invocation.schema_version,
        "normalized_parameters": thaw_json(invocation.normalized_parameters),
        "passive_read_retry_trusted": invocation.passive_read_retry_trusted,
        "purpose": invocation.purpose,
        "task_id": invocation.task_id,
        "agent_session_id": invocation.agent_session_id,
        "context_task_id": invocation.context_task_id,
        "actor_kind": invocation.actor_kind.value if invocation.actor_kind else None,
        "actor_id": invocation.actor_id,
        "status": invocation.status.value,
        "reserved_budget": _budget_amounts_to_json(invocation.reserved_budget),
        "consumed_budget": _budget_amounts_to_json(invocation.consumed_budget),
        "response_refs": [str(item) for item in invocation.response_refs],
        "created_at": invocation.created_at,
        "updated_at": invocation.updated_at,
        "version": invocation.version,
    }


def _tool_invocation_from_row(row: ToolInvocationRow) -> ToolInvocation:
    return ToolInvocation(
        id=row.id,
        investigation_id=row.investigation_id,
        operation_key=row.operation_key,
        tool_name=row.tool_name,
        schema_version=row.schema_version,
        normalized_parameters=row.normalized_parameters,
        passive_read_retry_trusted=row.passive_read_retry_trusted,
        purpose=row.purpose,
        task_id=row.task_id,
        agent_session_id=row.agent_session_id,
        context_task_id=row.context_task_id,
        actor_kind=ToolInvocationActorKind(row.actor_kind) if row.actor_kind else None,
        actor_id=row.actor_id,
        status=ToolInvocationStatus(row.status),
        reserved_budget=_budget_dimension_amounts(row.reserved_budget),
        consumed_budget=_budget_dimension_amounts(row.consumed_budget),
        response_refs=tuple(UUID(item) for item in row.response_refs),
        created_at=row.created_at,
        updated_at=row.updated_at,
        version=row.version,
    )


class SqlAlchemyEvidenceObservationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, observation_id: UUID) -> EvidenceObservation | None:
        row = await self._session.scalar(
            select(EvidenceObservationRow)
            .where(EvidenceObservationRow.id == observation_id)
            .execution_options(populate_existing=True)
        )
        return _evidence_observation_from_row(row) if row is not None else None

    async def list_for_investigation(
        self, investigation_id: UUID
    ) -> tuple[EvidenceObservation, ...]:
        rows = await self._session.scalars(
            select(EvidenceObservationRow)
            .where(EvidenceObservationRow.investigation_id == investigation_id)
            # observed_at is NOT NULL in the current schema; NULLS LAST keeps
            # full-context ordering explicit for future or migrated nullable data.
            .order_by(
                EvidenceObservationRow.observed_at.asc().nulls_last(),
                EvidenceObservationRow.id.asc(),
            )
        )
        return tuple(_evidence_observation_from_row(row) for row in rows)

    async def page_for_investigation(
        self,
        investigation_id: UUID,
        *,
        cursor: str | None,
        limit: int,
        descending: bool = False,
        section: str = "evidence_observations",
    ) -> KeysetPageV1[EvidenceObservation]:
        if not 1 <= limit <= 1_000:
            raise ValueError("Context page limit must be between 1 and 1000")
        decoded = decode_keyset_cursor(
            cursor,
            section=section,
            investigation_id=investigation_id,
            descending=descending,
        )
        statement = select(EvidenceObservationRow).where(
            EvidenceObservationRow.investigation_id == investigation_id
        )
        if decoded is not None:
            statement = statement.where(
                _keyset_predicate(
                    EvidenceObservationRow.observed_at,
                    EvidenceObservationRow.id,
                    sort_key=decode_keyset_sort_key(decoded["sort_key"]),
                    item_id=UUID(decoded["item_id"]),
                    descending=descending,
                )
            )
        total = await self._session.scalar(
            select(func.count())
            .select_from(EvidenceObservationRow)
            .where(EvidenceObservationRow.investigation_id == investigation_id)
        )
        order = (
            (
                EvidenceObservationRow.observed_at.desc().nulls_last(),
                EvidenceObservationRow.id.desc(),
            )
            if descending
            else (
                EvidenceObservationRow.observed_at.asc().nulls_last(),
                EvidenceObservationRow.id.asc(),
            )
        )
        rows = await self._session.scalars(
            statement.order_by(*order).limit(limit + 1).execution_options(populate_existing=True)
        )
        items = tuple(_evidence_observation_from_row(row) for row in rows)
        return make_keyset_page(
            section=section,
            investigation_id=investigation_id,
            items=items,
            total=int(total or 0),
            limit=limit,
            cursor=cursor,
            position=lambda item: (item.observed_at, item.id),
            descending=descending,
        )

    async def append_if_absent(self, observation: EvidenceObservation) -> EvidenceObservation:
        existing = await self.get(observation.id)
        if existing is not None:
            if existing != observation:
                raise ValueError(
                    "An immutable observation id cannot be reused with different content"
                )
            return existing

        same_identity = await self._session.scalar(
            select(EvidenceObservationRow).where(
                EvidenceObservationRow.investigation_id == observation.investigation_id,
                EvidenceObservationRow.sha256 == observation.sha256,
                EvidenceObservationRow.kind == observation.kind.value,
                EvidenceObservationRow.object_type == observation.object_type,
                EvidenceObservationRow.object_id == observation.object_id,
            )
        )
        if same_identity is not None:
            return _evidence_observation_from_row(same_identity)

        blob_sha256 = await self._session.scalar(
            select(BlobRow.sha256).where(BlobRow.id == observation.blob_id)
        )
        if blob_sha256 is not None and blob_sha256 != observation.sha256:
            raise ValueError("Observation SHA-256 must match its canonical blob")

        statement = (
            insert(EvidenceObservationRow)
            .values(**_evidence_observation_values(observation))
            .on_conflict_do_nothing()
            .returning(EvidenceObservationRow.id)
        )
        inserted_id = await self._session.scalar(statement)
        if inserted_id is not None:
            return observation

        existing = await self.get(observation.id)
        if existing is not None:
            if existing != observation:
                raise ValueError(
                    "An immutable observation id cannot be reused with different content"
                )
            return existing
        same_identity = await self._session.scalar(
            select(EvidenceObservationRow).where(
                EvidenceObservationRow.investigation_id == observation.investigation_id,
                EvidenceObservationRow.sha256 == observation.sha256,
                EvidenceObservationRow.kind == observation.kind.value,
                EvidenceObservationRow.object_type == observation.object_type,
                EvidenceObservationRow.object_id == observation.object_id,
            )
        )
        if same_identity is None:
            raise RuntimeError("Conflicting evidence observation was not visible after insert")
        return _evidence_observation_from_row(same_identity)


def _evidence_observation_values(observation: EvidenceObservation) -> dict[str, Any]:
    return {
        "id": observation.id,
        "investigation_id": observation.investigation_id,
        "kind": observation.kind.value,
        "blob_id": observation.blob_id,
        "sha256": observation.sha256,
        "source": observation.source,
        "source_version": observation.source_version,
        "observed_at": observation.observed_at,
        "object_type": observation.object_type,
        "object_id": observation.object_id,
        "limitations": list(observation.limitations),
        "invocation_ref": observation.invocation_ref,
    }


def _evidence_observation_from_row(row: EvidenceObservationRow) -> EvidenceObservation:
    return EvidenceObservation(
        id=row.id,
        investigation_id=row.investigation_id,
        kind=EvidenceKind(row.kind),
        blob_id=row.blob_id,
        sha256=row.sha256,
        source=row.source,
        source_version=row.source_version,
        observed_at=row.observed_at,
        object_type=row.object_type,
        object_id=row.object_id,
        limitations=tuple(row.limitations),
        invocation_ref=row.invocation_ref,
    )


class SqlAlchemyFindingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, finding_id: UUID) -> InvestigationFinding | None:
        row = await self._session.scalar(
            select(InvestigationFindingVersionRow)
            .where(InvestigationFindingVersionRow.id == finding_id)
            .execution_options(populate_existing=True)
        )
        return await self._finding_from_row(row) if row is not None else None

    async def list_for_investigation(
        self, investigation_id: UUID
    ) -> tuple[InvestigationFinding, ...]:
        rows = await self._session.scalars(
            select(InvestigationFindingVersionRow)
            .where(InvestigationFindingVersionRow.investigation_id == investigation_id)
            .order_by(InvestigationFindingVersionRow.created_at, InvestigationFindingVersionRow.id)
        )
        return tuple([await self._finding_from_row(row) for row in rows])

    async def version_count_for_investigation(self, investigation_id: UUID) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(InvestigationFindingVersionRow)
            .where(InvestigationFindingVersionRow.investigation_id == investigation_id)
        )
        return int(count or 0)

    async def page_for_investigation(
        self,
        investigation_id: UUID,
        *,
        cursor: str | None,
        limit: int,
        descending: bool = False,
        section: str = "findings",
        latest_only: bool = False,
    ) -> KeysetPageV1[InvestigationFinding]:
        if not 1 <= limit <= 1_000:
            raise ValueError("Context page limit must be between 1 and 1000")
        decoded = decode_keyset_cursor(
            cursor,
            section=section,
            investigation_id=investigation_id,
            descending=descending,
        )
        statement = select(InvestigationFindingVersionRow).where(
            InvestigationFindingVersionRow.investigation_id == investigation_id
        )
        count_statement = (
            select(func.count())
            .select_from(InvestigationFindingVersionRow)
            .where(InvestigationFindingVersionRow.investigation_id == investigation_id)
        )
        if latest_only:
            superseding_row = aliased(InvestigationFindingVersionRow)
            superseding = (
                select(superseding_row.id)
                .where(superseding_row.supersedes_id == InvestigationFindingVersionRow.id)
                .exists()
            )
            statement = statement.where(~superseding)
            count_statement = count_statement.where(~superseding)
        if decoded is not None:
            statement = statement.where(
                _keyset_predicate(
                    InvestigationFindingVersionRow.created_at,
                    InvestigationFindingVersionRow.id,
                    sort_key=datetime.fromisoformat(decoded["sort_key"]),
                    item_id=UUID(decoded["item_id"]),
                    descending=descending,
                )
            )
        total = await self._session.scalar(count_statement)
        order = (
            (
                InvestigationFindingVersionRow.created_at.desc(),
                InvestigationFindingVersionRow.id.desc(),
            )
            if descending
            else (
                InvestigationFindingVersionRow.created_at,
                InvestigationFindingVersionRow.id,
            )
        )
        rows = await self._session.scalars(
            statement.order_by(*order).limit(limit + 1).execution_options(populate_existing=True)
        )
        items = tuple([await self._finding_from_row(row) for row in rows])
        return make_keyset_page(
            section=section,
            investigation_id=investigation_id,
            items=items,
            total=int(total or 0),
            limit=limit,
            cursor=cursor,
            position=lambda item: (item.created_at, item.id),
            descending=descending,
        )

    async def append_version(
        self, finding: InvestigationFinding, *, expected_previous_id: UUID | None
    ) -> InvestigationFinding:
        existing = await self.get(finding.id)
        if existing is not None:
            if existing == finding:
                return existing
            raise ValueError("Finding version id is already used")
        if finding.supersedes != expected_previous_id:
            raise ValueError("Finding supersedes must match the expected prior version")
        if expected_previous_id is None:
            if finding.version != 1:
                raise VersionConflictError("A first finding version must be v1")
        else:
            previous_row = await self._session.scalar(
                select(InvestigationFindingVersionRow)
                .where(InvestigationFindingVersionRow.id == expected_previous_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if previous_row is None or previous_row.version + 1 != finding.version:
                raise VersionConflictError("Finding prior version changed")
            if (
                previous_row.investigation_id != finding.investigation_id
                or previous_row.kind != finding.kind.value
            ):
                raise ValueError("Finding versions must retain investigation and kind")
            newer = await self._session.scalar(
                select(InvestigationFindingVersionRow.id).where(
                    InvestigationFindingVersionRow.supersedes_id == expected_previous_id
                )
            )
            if newer is not None:
                raise VersionConflictError("Finding already has a newer version")

        self._session.add(InvestigationFindingVersionRow(**_finding_values(finding)))
        await self._session.flush()
        self._session.add_all(
            [
                InvestigationFindingObservationRow(
                    finding_id=finding.id, position=index, observation_id=observation_id
                )
                for index, observation_id in enumerate(finding.observation_refs)
            ]
        )
        self._session.add_all(
            [
                InvestigationFindingClaimRow(
                    finding_id=finding.id, position=index, claim_ref=claim_ref
                )
                for index, claim_ref in enumerate(finding.claim_refs)
            ]
        )
        await self._session.flush()
        return finding

    async def _finding_from_row(self, row: InvestigationFindingVersionRow) -> InvestigationFinding:
        observation_links = await self._session.scalars(
            select(InvestigationFindingObservationRow.observation_id)
            .where(InvestigationFindingObservationRow.finding_id == row.id)
            .order_by(InvestigationFindingObservationRow.position)
        )
        claim_links = await self._session.scalars(
            select(InvestigationFindingClaimRow.claim_ref)
            .where(InvestigationFindingClaimRow.finding_id == row.id)
            .order_by(InvestigationFindingClaimRow.position)
        )
        observation_refs = tuple(UUID(value) for value in row.observation_ids)
        claim_refs = tuple(row.claim_refs)
        if tuple(observation_links) != observation_refs or tuple(claim_links) != claim_refs:
            raise ValueError("Finding reference metadata is inconsistent with its link records")
        return InvestigationFinding(
            id=row.id,
            investigation_id=row.investigation_id,
            kind=FindingKind(row.kind),
            assessment=FindingAssessment(row.assessment),
            statement=row.statement,
            observation_refs=observation_refs,
            claim_refs=claim_refs,
            novelty=NoveltyClass(row.novelty) if row.novelty is not None else None,
            scope=row.scope,
            limitations=tuple(row.limitations),
            author_actor_id=row.author_actor_id,
            version=row.version,
            supersedes=row.supersedes_id,
            created_at=row.created_at,
        )


class SqlAlchemyInvestigationExperimentRepository:
    """CAS append-only storage for a single investigation experiment stream."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def version(self, investigation_id: UUID) -> int:
        from cti_app.infrastructure.database.models.investigation import (
            InvestigationExperimentHeadRow,
        )

        version = await self._session.scalar(
            select(InvestigationExperimentHeadRow.version).where(
                InvestigationExperimentHeadRow.investigation_id == investigation_id
            )
        )
        return int(version or 0)

    async def list_for_investigation(
        self, investigation_id: UUID
    ) -> tuple[InvestigationExperimentV1, ...]:
        from cti_app.infrastructure.database.models.investigation import (
            InvestigationExperimentRow,
        )

        rows = await self._session.scalars(
            select(InvestigationExperimentRow)
            .where(InvestigationExperimentRow.investigation_id == investigation_id)
            .order_by(InvestigationExperimentRow.version)
        )
        return tuple(self._experiment_from_row(row) for row in rows)

    async def append_if_version(
        self, experiment: InvestigationExperimentV1, *, expected_version: int
    ) -> InvestigationExperimentV1:
        from cti_app.infrastructure.database.models.investigation import (
            InvestigationExperimentHeadRow,
            InvestigationExperimentRow,
        )

        existing = await self._session.scalar(
            select(InvestigationExperimentRow).where(InvestigationExperimentRow.id == experiment.id)
        )
        if existing is not None:
            current = self._experiment_from_row(existing)
            if current.identity_sha256 == experiment.identity_sha256:
                return current
            raise ValueError("Experiment identity is already used with different content")

        await self._session.execute(
            insert(InvestigationExperimentHeadRow)
            .values(
                investigation_id=experiment.investigation_id,
                version=0,
                updated_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(
                index_elements=[InvestigationExperimentHeadRow.investigation_id]
            )
        )
        head = await self._session.scalar(
            select(InvestigationExperimentHeadRow)
            .where(InvestigationExperimentHeadRow.investigation_id == experiment.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if head is None or head.version != expected_version:
            raise VersionConflictError("Investigation experiment timeline version changed")
        if experiment.version != expected_version + 1:
            raise VersionConflictError("Experiment version must append to the expected timeline")

        payload = experiment.to_payload()
        self._session.add(
            InvestigationExperimentRow(
                id=experiment.id,
                investigation_id=experiment.investigation_id,
                version=experiment.version,
                hypothesis_id=experiment.hypothesis_id,
                claim_ids=list(experiment.claim_ids),
                schema_version=experiment.schema_version,
                payload=payload,
                payload_sha256=experiment.canonical_sha256,
                recorded_at=experiment.recorded_at,
            )
        )
        head.version = experiment.version
        head.updated_at = datetime.now(UTC)
        await self._session.flush()
        return experiment

    @staticmethod
    def _experiment_from_row(row: Any) -> InvestigationExperimentV1:
        from cti_app.domain.investigation import canonical_json_bytes

        if hashlib.sha256(canonical_json_bytes(row.payload)).hexdigest() != row.payload_sha256:
            raise ValueError("Persisted experiment payload hash does not match")
        experiment = InvestigationExperimentV1.from_payload(row.payload)
        if (
            experiment.id != row.id
            or experiment.investigation_id != row.investigation_id
            or experiment.version != row.version
            or experiment.hypothesis_id != row.hypothesis_id
            or list(experiment.claim_ids) != list(row.claim_ids)
        ):
            raise ValueError("Persisted experiment payload does not match its indexed columns")
        return experiment


def _finding_values(finding: InvestigationFinding) -> dict[str, Any]:
    return {
        "id": finding.id,
        "investigation_id": finding.investigation_id,
        "kind": finding.kind.value,
        "assessment": finding.assessment.value,
        "statement": finding.statement,
        "observation_ids": [str(item) for item in finding.observation_refs],
        "claim_refs": list(finding.claim_refs),
        "novelty": finding.novelty.value if finding.novelty is not None else None,
        "scope": finding.scope,
        "limitations": list(finding.limitations),
        "author_actor_id": finding.author_actor_id,
        "version": finding.version,
        "supersedes_id": finding.supersedes,
        "created_at": finding.created_at,
    }


class SqlAlchemySampleAssociationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, association_id: UUID) -> SampleAssociation | None:
        identity = await self._session.scalar(
            select(SampleAssociationIdentityRow)
            .where(SampleAssociationIdentityRow.id == association_id)
            .execution_options(populate_existing=True)
        )
        return await self._association_from_identity(identity) if identity is not None else None

    async def list_for_investigation(self, investigation_id: UUID) -> tuple[SampleAssociation, ...]:
        identities = tuple(
            await self._session.scalars(
                select(SampleAssociationIdentityRow)
                .where(SampleAssociationIdentityRow.investigation_id == investigation_id)
                .order_by(
                    SampleAssociationIdentityRow.sample_sha256, SampleAssociationIdentityRow.id
                )
            )
        )
        if not identities:
            return ()

        association_ids = tuple(identity.id for identity in identities)
        latest_versions = (
            select(
                SampleAssociationVersionRow.association_id.label("association_id"),
                func.max(SampleAssociationVersionRow.version).label("version"),
            )
            .where(SampleAssociationVersionRow.association_id.in_(association_ids))
            .group_by(SampleAssociationVersionRow.association_id)
            .subquery()
        )
        version_rows = await self._session.scalars(
            select(SampleAssociationVersionRow).join(
                latest_versions,
                and_(
                    SampleAssociationVersionRow.association_id == latest_versions.c.association_id,
                    SampleAssociationVersionRow.version == latest_versions.c.version,
                ),
            )
        )
        changes_rows = await self._session.scalars(
            select(QualificationChangeRow)
            .where(QualificationChangeRow.association_id.in_(association_ids))
            .order_by(QualificationChangeRow.association_id, QualificationChangeRow.version)
        )
        versions_by_association = {row.association_id: row for row in version_rows}
        changes_by_association: dict[UUID, list[QualificationChangeRow]] = {}
        for row in changes_rows:
            changes_by_association.setdefault(row.association_id, []).append(row)

        associations: list[SampleAssociation] = []
        for identity in identities:
            version_row = versions_by_association.get(identity.id)
            if version_row is None:
                continue
            associations.append(
                self._association_from_rows(
                    identity,
                    version_row,
                    changes_by_association.get(identity.id, ()),
                )
            )
        return tuple(associations)

    async def append_version(
        self, association: SampleAssociation, *, expected_version: int
    ) -> SampleAssociation:
        existing_identity = await self._session.scalar(
            select(SampleAssociationIdentityRow)
            .where(SampleAssociationIdentityRow.id == association.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if existing_identity is None and (expected_version != 0 or association.version != 1):
            raise VersionConflictError("A first sample association version must be v1")
        identity_values = {
            "id": association.id,
            "investigation_id": association.investigation_id,
            "sample_id": await self._sample_id_for_hash(association.sample_sha256),
            "sample_sha256": association.sample_sha256,
            "origin": association.origin.value,
        }
        if existing_identity is None:
            await self._session.scalar(
                insert(SampleAssociationIdentityRow)
                .values(**identity_values)
                .on_conflict_do_nothing(index_elements=[SampleAssociationIdentityRow.id])
                .returning(SampleAssociationIdentityRow.id)
            )
        identity = await self._session.scalar(
            select(SampleAssociationIdentityRow)
            .where(SampleAssociationIdentityRow.id == association.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if identity is None:
            raise RuntimeError("Sample association identity was not visible after insert")
        if (
            identity.investigation_id != association.investigation_id
            or identity.sample_sha256 != association.sample_sha256
            or identity.origin != association.origin.value
        ):
            raise ValueError("Sample association versions must retain sample identity")

        current = await self._association_from_identity(identity)
        if current == association:
            return association
        if current is None:
            if expected_version != 0 or association.version != 1:
                raise VersionConflictError("A first sample association version must be v1")
        elif current.version != expected_version or association.version != expected_version + 1:
            raise VersionConflictError("Sample association version changed")
        elif (
            current.investigation_id != association.investigation_id
            or current.sample_sha256 != association.sample_sha256
            or current.origin is not association.origin
        ):
            raise ValueError("Sample association versions must retain sample identity")

        if current is not None and association.changes[:-1] != current.changes:
            raise ValueError("Qualification history is append-only")
        self._session.add(
            SampleAssociationVersionRow(
                association_id=association.id,
                version=association.version,
                qualification=association.qualification.value,
                related_sample_sha256=list(association.related_sample_sha256),
            )
        )
        await self._session.flush()
        if association.changes:
            change = association.changes[-1]
            self._session.add(
                QualificationChangeRow(
                    association_id=association.id,
                    version=association.version,
                    from_qualification=change.from_qualification.value,
                    to_qualification=change.to_qualification.value,
                    actor_kind=change.actor_kind.value,
                    actor_id=change.actor_id,
                    reason=change.reason,
                    changed_at=change.changed_at,
                )
            )
        await self._session.flush()
        return association

    async def link_sample(
        self, association_id: UUID, sample_id: UUID, *, expected_sha256: str
    ) -> None:
        identity = await self._session.scalar(
            select(SampleAssociationIdentityRow)
            .where(SampleAssociationIdentityRow.id == association_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if identity is None or identity.sample_sha256 != expected_sha256:
            raise ValueError("Sample association does not match the acquired sample hash")
        subject_id = await self._session.scalar(
            select(AnalystInvestigationRow.subject_id).where(
                AnalystInvestigationRow.id == identity.investigation_id
            )
        )
        matching_sample_id = await self._session.scalar(
            select(SampleRow.id)
            .join(BlobRow, BlobRow.id == SampleRow.blob_id)
            .where(
                SampleRow.id == sample_id,
                SampleRow.subject_id == subject_id,
                BlobRow.sha256 == expected_sha256,
            )
        )
        if subject_id is None or matching_sample_id != sample_id:
            raise ValueError("Acquired sample does not belong to the investigation subject")
        if identity.sample_id not in {None, sample_id}:
            raise ValueError("Sample association is already linked to another sample")
        identity.sample_id = sample_id
        await self._session.flush()

    async def _sample_id_for_hash(self, sha256: str) -> UUID | None:
        sample_ids = list(
            await self._session.scalars(
                select(SampleRow.id)
                .join(BlobRow, BlobRow.id == SampleRow.blob_id)
                .where(BlobRow.sha256 == sha256)
                .order_by(SampleRow.id)
                .limit(2)
            )
        )
        return sample_ids[0] if len(sample_ids) == 1 else None

    async def _association_from_identity(
        self, identity: SampleAssociationIdentityRow
    ) -> SampleAssociation | None:
        version_row = await self._session.scalar(
            select(SampleAssociationVersionRow)
            .where(SampleAssociationVersionRow.association_id == identity.id)
            .order_by(SampleAssociationVersionRow.version.desc())
            .limit(1)
        )
        if version_row is None:
            return None
        changes_rows = await self._session.scalars(
            select(QualificationChangeRow)
            .where(QualificationChangeRow.association_id == identity.id)
            .order_by(QualificationChangeRow.version)
        )
        return self._association_from_rows(identity, version_row, changes_rows)

    @staticmethod
    def _association_from_rows(
        identity: SampleAssociationIdentityRow,
        version_row: SampleAssociationVersionRow,
        changes_rows: Any,
    ) -> SampleAssociation:
        changes = tuple(
            QualificationChange(
                from_qualification=SampleQualification(row.from_qualification),
                to_qualification=SampleQualification(row.to_qualification),
                actor_kind=QualificationActorKind(row.actor_kind),
                actor_id=row.actor_id,
                reason=row.reason,
                changed_at=row.changed_at,
            )
            for row in changes_rows
        )
        return SampleAssociation(
            id=identity.id,
            investigation_id=identity.investigation_id,
            sample_sha256=identity.sample_sha256,
            origin=SampleOrigin(identity.origin),
            qualification=SampleQualification(version_row.qualification),
            changes=changes,
            related_sample_sha256=tuple(version_row.related_sample_sha256),
            version=version_row.version,
            sample_id=identity.sample_id,
        )


class SqlAlchemyDetectionCandidateRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, version_id: UUID) -> DetectionCandidateVersion | None:
        row = await self._session.scalar(
            select(DetectionCandidateVersionRow)
            .where(DetectionCandidateVersionRow.id == version_id)
            .execution_options(populate_existing=True)
        )
        return await self._candidate_from_row(row) if row is not None else None

    async def list_for_candidate(self, candidate_id: UUID) -> tuple[DetectionCandidateVersion, ...]:
        rows = await self._session.scalars(
            select(DetectionCandidateVersionRow)
            .where(DetectionCandidateVersionRow.candidate_id == candidate_id)
            .order_by(DetectionCandidateVersionRow.version, DetectionCandidateVersionRow.id)
        )
        return tuple([await self._candidate_from_row(row) for row in rows])

    async def list_for_investigation(
        self, investigation_id: UUID
    ) -> tuple[DetectionCandidateVersion, ...]:
        rows = await self._session.scalars(
            select(DetectionCandidateVersionRow)
            .where(DetectionCandidateVersionRow.investigation_id == investigation_id)
            .order_by(
                DetectionCandidateVersionRow.candidate_id,
                DetectionCandidateVersionRow.version,
                DetectionCandidateVersionRow.id,
            )
        )
        return tuple([await self._candidate_from_row(row) for row in rows])

    async def append_version_idempotently(
        self, version: DetectionCandidateVersion
    ) -> tuple[DetectionCandidateVersion, bool]:
        if version.version != 1 or version.parent_version_id is not None:
            raise ValueError("Idempotent candidate imports must create a first version")

        existing_versions = await self.list_for_candidate(version.candidate_id)
        if existing_versions:
            existing = existing_versions[0]
            if _same_detection_candidate_version(existing, version):
                return existing, True
            raise VersionConflictError("Detection candidate import identity already exists")

        # The unique v1 constraint arbitrates imports in separate processes.
        # DO NOTHING is important here: append_version may find an identical row
        # after this method's preflight read and cannot tell a replay from an insert.
        async with self._session.begin_nested():
            inserted_id = await self._session.scalar(
                insert(DetectionCandidateVersionRow)
                .values(**_candidate_values(version))
                .on_conflict_do_nothing()
                .returning(DetectionCandidateVersionRow.id)
            )
            if inserted_id is not None:
                await self._append_candidate_details(version)

        if inserted_id is not None:
            return version, False

        # Under READ COMMITTED, this new statement sees the transaction that won
        # the unique insert after PostgreSQL made DO NOTHING wait for its commit.
        existing_by_id = await self.get(version.id)
        if existing_by_id is not None and _same_detection_candidate_version(
            existing_by_id, version
        ):
            return existing_by_id, True
        existing_versions = await self.list_for_candidate(version.candidate_id)
        matching = next(
            (
                item
                for item in existing_versions
                if _same_detection_candidate_version(item, version)
            ),
            None,
        )
        if matching is not None:
            return matching, True
        if existing_by_id is not None or existing_versions:
            raise VersionConflictError("Detection candidate import identity already exists")
        raise VersionConflictError("Detection candidate import conflicted without a visible row")

    async def append_version(
        self, version: DetectionCandidateVersion, *, expected_previous_id: UUID | None
    ) -> DetectionCandidateVersion:
        existing = await self.get(version.id)
        if existing is not None:
            if existing == version:
                return existing
            raise ValueError("Detection version id is already used")
        if version.parent_version_id != expected_previous_id:
            raise ValueError("Detection parent must match the expected prior version")
        if expected_previous_id is None:
            if version.version != 1:
                raise VersionConflictError("A first detection candidate must be v1")
        else:
            previous_row = await self._session.scalar(
                select(DetectionCandidateVersionRow)
                .where(DetectionCandidateVersionRow.id == expected_previous_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if previous_row is None or previous_row.version + 1 != version.version:
                raise VersionConflictError("Detection candidate prior version changed")
            if previous_row.candidate_id != version.candidate_id:
                raise ValueError("Detection versions must share a candidate identity")
            if previous_row.investigation_id != version.investigation_id:
                raise ValueError("Detection versions must retain investigation identity")
            newer = await self._session.scalar(
                select(DetectionCandidateVersionRow.id).where(
                    DetectionCandidateVersionRow.parent_version_id == expected_previous_id
                )
            )
            if newer is not None:
                raise VersionConflictError("Detection candidate already has a newer version")

        duplicate_version = await self._session.scalar(
            select(DetectionCandidateVersionRow.id).where(
                DetectionCandidateVersionRow.candidate_id == version.candidate_id,
                DetectionCandidateVersionRow.version == version.version,
            )
        )
        if duplicate_version is not None:
            raise VersionConflictError("Detection candidate version already exists")

        self._session.add(DetectionCandidateVersionRow(**_candidate_values(version)))
        await self._session.flush()
        await self._append_candidate_details(version)
        return version

    async def _append_candidate_details(self, version: DetectionCandidateVersion) -> None:
        provenance_position = len(version.motif_provenance)
        motif_rows = [
            DetectionCandidateMotifRow(
                version_id=version.id,
                position=motif_index,
                motif=motif.motif,
                rationale=motif.rationale,
            )
            for motif_index, motif in enumerate(version.motif_provenance)
        ]
        if version.provenance is not None:
            provenance_payload = {
                "kind": version.provenance.kind,
                "metadata": thaw_json(version.provenance.metadata),
            }
            motif_rows.append(
                DetectionCandidateMotifRow(
                    version_id=version.id,
                    position=provenance_position,
                    motif=_CANDIDATE_PROVENANCE_MOTIF,
                    rationale=(
                        _CANDIDATE_PROVENANCE_PREFIX
                        + json.dumps(
                            provenance_payload,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            sort_keys=True,
                        )
                    ),
                )
            )
        self._session.add_all(motif_rows)
        await self._session.flush()
        for motif_index, motif in enumerate(version.motif_provenance):
            self._session.add_all(
                [
                    DetectionCandidateMotifObservationRow(
                        version_id=version.id,
                        motif_position=motif_index,
                        observation_position=observation_index,
                        observation_id=observation_id,
                    )
                    for observation_index, observation_id in enumerate(motif.observation_refs)
                ]
            )
        if version.provenance is not None:
            self._session.add_all(
                [
                    DetectionCandidateMotifObservationRow(
                        version_id=version.id,
                        motif_position=provenance_position,
                        observation_position=observation_index,
                        observation_id=observation_id,
                    )
                    for observation_index, observation_id in enumerate(
                        version.provenance.observation_refs
                    )
                ]
            )
        self._session.add_all(
            [
                DetectionCandidateTestRefRow(
                    version_id=version.id, position=index, test_ref=test_ref
                )
                for index, test_ref in enumerate(version.test_refs)
            ]
        )
        await self._session.flush()

    async def _candidate_from_row(
        self, row: DetectionCandidateVersionRow
    ) -> DetectionCandidateVersion:
        motif_rows = await self._session.scalars(
            select(DetectionCandidateMotifRow)
            .where(DetectionCandidateMotifRow.version_id == row.id)
            .order_by(DetectionCandidateMotifRow.position)
        )
        motifs: list[MotifProvenance] = []
        provenance: DetectionCandidateProvenance | None = None
        for motif_row in motif_rows:
            refs = await self._session.scalars(
                select(DetectionCandidateMotifObservationRow.observation_id)
                .where(
                    DetectionCandidateMotifObservationRow.version_id == row.id,
                    DetectionCandidateMotifObservationRow.motif_position == motif_row.position,
                )
                .order_by(DetectionCandidateMotifObservationRow.observation_position)
            )
            if motif_row.motif == _CANDIDATE_PROVENANCE_MOTIF and motif_row.rationale.startswith(
                _CANDIDATE_PROVENANCE_PREFIX
            ):
                payload = json.loads(motif_row.rationale[len(_CANDIDATE_PROVENANCE_PREFIX) :])
                if not isinstance(payload, Mapping) or not isinstance(
                    payload.get("metadata"), Mapping
                ):
                    raise ValueError("Persisted detection candidate provenance is invalid")
                provenance = DetectionCandidateProvenance(
                    kind=str(payload.get("kind", "")),
                    metadata=payload["metadata"],
                    observation_refs=tuple(refs),
                )
                continue
            motifs.append(
                MotifProvenance(
                    motif=motif_row.motif,
                    rationale=motif_row.rationale,
                    observation_refs=tuple(refs),
                )
            )
        test_refs = await self._session.scalars(
            select(DetectionCandidateTestRefRow.test_ref)
            .where(DetectionCandidateTestRefRow.version_id == row.id)
            .order_by(DetectionCandidateTestRefRow.position)
        )
        return DetectionCandidateVersion(
            id=row.id,
            candidate_id=row.candidate_id,
            investigation_id=row.investigation_id,
            source=row.source,
            source_sha256=row.source_sha256,
            motif_provenance=tuple(motifs),
            status=DetectionCandidateStatus(row.status),
            version=row.version,
            parent_version_id=row.parent_version_id,
            test_refs=tuple(test_refs),
            provenance=provenance,
            created_at=row.created_at,
        )


def _candidate_values(version: DetectionCandidateVersion) -> dict[str, Any]:
    if any(
        motif.motif == _CANDIDATE_PROVENANCE_MOTIF
        and motif.rationale.startswith(_CANDIDATE_PROVENANCE_PREFIX)
        for motif in version.motif_provenance
    ):
        raise ValueError("Detection candidate motif conflicts with reserved provenance encoding")
    return {
        "id": version.id,
        "candidate_id": version.candidate_id,
        "investigation_id": version.investigation_id,
        "source": version.source,
        "source_sha256": version.source_sha256,
        "status": version.status.value,
        "version": version.version,
        "parent_version_id": version.parent_version_id,
        "created_at": version.created_at,
    }


class SqlAlchemyAnalystOpinionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, opinion_id: UUID, *, version: int | None = None) -> AnalystOpinionV1 | None:
        statement = select(AnalystOpinionVersionRow).where(
            AnalystOpinionVersionRow.opinion_id == opinion_id
        )
        if version is not None:
            statement = statement.where(AnalystOpinionVersionRow.version == version)
        else:
            statement = statement.order_by(AnalystOpinionVersionRow.version.desc()).limit(1)
        row = await self._session.scalar(statement.execution_options(populate_existing=True))
        return _opinion_from_row(row) if row is not None else None

    async def append_version(
        self, opinion: AnalystOpinionV1, *, expected_version: int
    ) -> AnalystOpinionV1:
        existing = await self.get(opinion.id, version=opinion.version)
        if existing is not None:
            if existing == opinion:
                return existing
            raise ValueError("Opinion version is append-only")
        current_row = await self._session.scalar(
            select(AnalystOpinionVersionRow)
            .where(AnalystOpinionVersionRow.opinion_id == opinion.id)
            .order_by(AnalystOpinionVersionRow.version.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        current = _opinion_from_row(current_row) if current_row is not None else None
        current_version = current.version if current is not None else 0
        if current_version != expected_version or opinion.version != expected_version + 1:
            raise VersionConflictError("Analyst opinion version changed")
        if current is not None and (
            current.investigation_id != opinion.investigation_id
            or current.synthesis_artifact_id != opinion.synthesis_artifact_id
            or current.synthesis_sha256 != opinion.synthesis_sha256
            or current.base_publication_artifact_id != opinion.base_publication_artifact_id
            or current.base_publication_sha256 != opinion.base_publication_sha256
        ):
            raise ValueError("Opinion versions must retain their article and synthesis identity")
        self._session.add(
            AnalystOpinionVersionRow(
                opinion_id=opinion.id,
                version=opinion.version,
                investigation_id=opinion.investigation_id,
                content=opinion.to_payload(),
                content_sha256=opinion.content_sha256,
                status=opinion.status.value,
                created_at=opinion.created_at,
            )
        )
        await self._session.flush()
        return opinion

    async def append_rebased_version(
        self, opinion: AnalystOpinionV1, *, expected_version: int
    ) -> AnalystOpinionV1:
        existing = await self.get(opinion.id, version=opinion.version)
        if existing is not None:
            if existing == opinion:
                return existing
            raise ValueError("Opinion version is append-only")
        current_row = await self._session.scalar(
            select(AnalystOpinionVersionRow)
            .where(AnalystOpinionVersionRow.opinion_id == opinion.id)
            .order_by(AnalystOpinionVersionRow.version.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        current = _opinion_from_row(current_row) if current_row is not None else None
        if (
            current is None
            or current.version != expected_version
            or opinion.version != expected_version + 1
        ):
            raise VersionConflictError("Analyst opinion version changed")
        validate_analyst_opinion_rebase(current, opinion)
        self._session.add(
            AnalystOpinionVersionRow(
                opinion_id=opinion.id,
                version=opinion.version,
                investigation_id=opinion.investigation_id,
                content=opinion.to_payload(),
                content_sha256=opinion.content_sha256,
                status=opinion.status.value,
                created_at=opinion.created_at,
            )
        )
        await self._session.flush()
        return opinion


def _opinion_from_row(row: AnalystOpinionVersionRow) -> AnalystOpinionV1:
    content = row.content
    if (
        UUID(str(content["id"])) != row.opinion_id
        or int(content["version"]) != row.version
        or UUID(str(content["investigation_id"])) != row.investigation_id
        or content["content_sha256"] != row.content_sha256
        or content["status"] != row.status
    ):
        raise ValueError("Opinion content metadata does not match its version row")
    blocks = tuple(
        OpinionBlock(
            block_type=OpinionBlockType(item["type"]),
            text=str(item["text"]),
            finding_refs=tuple(UUID(value) for value in item["finding_refs"]),
            evidence_refs=tuple(UUID(value) for value in item["evidence_refs"]),
            qualification=OpinionClaimQualification(item["qualification"]),
            certainty=float(item["certainty"]),
        )
        for item in content["blocks"]
    )
    return AnalystOpinionV1(
        id=row.opinion_id,
        version=row.version,
        investigation_id=row.investigation_id,
        synthesis_artifact_id=UUID(str(content["synthesis_artifact_id"])),
        synthesis_sha256=str(content["synthesis_sha256"]),
        base_publication_artifact_id=UUID(str(content["base_publication_artifact_id"])),
        base_publication_sha256=str(content["base_publication_sha256"]),
        blocks=blocks,
        unresolved_points=tuple(str(value) for value in content["unresolved_points"]),
        protocol_figures=tuple(
            OpinionProtocolFigureV1.from_payload(item)
            for item in content.get("protocol_figures", [])
        ),
        operator_figures=tuple(
            OpinionOperatorFigureV1.from_payload(item)
            for item in content.get("operator_figures", [])
        ),
        author_id=str(content["author_id"]),
        reviewer_id=(str(content["reviewer_id"]) if content["reviewer_id"] is not None else None),
        status=AnalystOpinionStatus(row.status),
        created_at=datetime.fromisoformat(str(content["created_at"])),
        content_sha256=row.content_sha256,
        bridge_drafting_gap_acknowledged=content.get("bridge_drafting_gap_acknowledged", False),
    )


def _working_state_from_row(row: InvestigationWorkingStateRow) -> InvestigationWorkingState:
    payload = row.state
    if not isinstance(payload, dict):
        raise ValueError("Persisted investigation state must be a JSON object")
    if payload.get("schema") != InvestigationWorkingState.SCHEMA:
        raise ValueError("Persisted investigation state has an unsupported schema")
    try:
        agenda = InvestigationAgenda(
            items=tuple(
                AgendaItem(
                    question=item["question"],
                    potential=item["potential"],
                    rank=item["rank"],
                )
                for item in payload["agenda"]
            )
        )
        hypotheses = tuple(
            Hypothesis(
                id=item["id"],
                statement=item["statement"],
                status=HypothesisStatus(item["status"]),
                evidence_refs=tuple(UUID(value) for value in item["evidence_refs"]),
                finding_refs=tuple(UUID(value) for value in item["finding_refs"]),
            )
            for item in payload["hypotheses"]
        )
        state = InvestigationWorkingState(
            investigation_id=UUID(payload["investigation_id"]),
            agenda=agenda,
            version=payload["version"],
            hypotheses=hypotheses,
            turn_index=payload["turn_index"],
            last_context_sha256=payload["last_context_sha256"],
            last_decision_sha256=payload["last_decision_sha256"],
            pending_context_snapshot_id=(
                UUID(payload["pending_context_snapshot_id"])
                if payload["pending_context_snapshot_id"] is not None
                else None
            ),
            pending_context_sha256=payload["pending_context_sha256"],
            stop_reason=StopReason(payload["stop_reason"])
            if payload["stop_reason"] is not None
            else None,
            no_progress_streak=payload["no_progress_streak"],
            deduplicated_findings=payload.get("deduplicated_findings", 0),
            last_seen_evidence_ids=tuple(
                UUID(value) for value in payload["last_seen_evidence_ids"]
            ),
            last_seen_finding_ids=tuple(UUID(value) for value in payload["last_seen_finding_ids"]),
            recent_actions=tuple(payload["recent_actions"]),
            base_publication_artifact_id=(
                UUID(payload["base_publication_artifact_id"])
                if payload["base_publication_artifact_id"] is not None
                else None
            ),
            base_publication_sha256=payload["base_publication_sha256"],
            execution_mode=InvestigationExecutionMode(
                payload.get("execution_mode", InvestigationExecutionMode.BRIDGE_LED.value)
            ),
        )
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Persisted investigation state is invalid") from exc
    normalized_payload = dict(payload)
    # Legacy v1 states may predate these additive fields. Their read defaults
    # are zero deduplicated findings and bridge-led execution.
    normalized_payload.setdefault("deduplicated_findings", 0)
    normalized_payload.setdefault("execution_mode", InvestigationExecutionMode.BRIDGE_LED.value)
    if (
        state.to_payload() != normalized_payload
        or state.investigation_id != row.investigation_id
        or state.version != row.version
        or state.turn_index != row.turn_index
        or (state.stop_reason.value if state.stop_reason else None) != row.stop_reason
    ):
        raise ValueError("Persisted investigation state disagrees with its indexed columns")
    return state


def _working_state_values(
    state: InvestigationWorkingState, *, updated_at: datetime
) -> dict[str, Any]:
    return {
        "investigation_id": state.investigation_id,
        "state": state.to_payload(),
        "version": state.version,
        "turn_index": state.turn_index,
        "stop_reason": state.stop_reason.value if state.stop_reason else None,
        "updated_at": updated_at,
    }


class SqlAlchemyInvestigationStateRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, investigation_id: UUID) -> InvestigationWorkingState | None:
        row = await self._session.scalar(
            select(InvestigationWorkingStateRow)
            .where(InvestigationWorkingStateRow.investigation_id == investigation_id)
            .execution_options(populate_existing=True)
        )
        return _working_state_from_row(row) if row is not None else None

    async def save_if_version(
        self, state: InvestigationWorkingState, *, expected_version: int | None
    ) -> InvestigationWorkingState:
        current_row = await self._session.scalar(
            select(InvestigationWorkingStateRow)
            .where(InvestigationWorkingStateRow.investigation_id == state.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        current = _working_state_from_row(current_row) if current_row is not None else None
        if current == state:
            return current
        if current is None:
            if expected_version is not None or state.version != 1:
                raise InvestigationStateVersionConflict("First state version must be v1")
            inserted_id = await self._session.scalar(
                insert(InvestigationWorkingStateRow)
                .values(**_working_state_values(state, updated_at=datetime.now(UTC)))
                .on_conflict_do_nothing(
                    index_elements=[InvestigationWorkingStateRow.investigation_id]
                )
                .returning(InvestigationWorkingStateRow.investigation_id)
            )
            if inserted_id is not None:
                return state
            current = await self.get(state.investigation_id)
            if current == state:
                return current
            raise InvestigationStateVersionConflict("Investigation state version changed")
        if current.version != expected_version or state.version != current.version + 1:
            raise InvestigationStateVersionConflict("Investigation state version changed")

        result = await self._session.execute(
            update(InvestigationWorkingStateRow)
            .where(
                InvestigationWorkingStateRow.investigation_id == state.investigation_id,
                InvestigationWorkingStateRow.version == expected_version,
            )
            .values(**_working_state_values(state, updated_at=datetime.now(UTC)))
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            raise InvestigationStateVersionConflict("Investigation state version changed")
        await self._session.flush()
        return state


class SqlAlchemyInvestigationEnvelopeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, investigation_id: UUID) -> InvestigationEnvelope | None:
        row = await self._session.scalar(
            select(InvestigationEnvelopeRow)
            .where(InvestigationEnvelopeRow.investigation_id == investigation_id)
            .execution_options(populate_existing=True)
        )
        return _envelope_from_row(row) if row is not None else None

    async def get_for_update(self, investigation_id: UUID) -> InvestigationEnvelope | None:
        row = await self._session.scalar(
            select(InvestigationEnvelopeRow)
            .where(InvestigationEnvelopeRow.investigation_id == investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return _envelope_from_row(row) if row is not None else None

    async def save_if_version(
        self, envelope: InvestigationEnvelope, *, expected_version: int | None
    ) -> InvestigationEnvelope:
        current_row = await self._session.scalar(
            select(InvestigationEnvelopeRow)
            .where(InvestigationEnvelopeRow.investigation_id == envelope.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        current = _envelope_from_row(current_row) if current_row is not None else None
        if current == envelope:
            return current
        if current is None:
            if expected_version is not None or envelope.version != 1:
                raise VersionConflictError("A first envelope version must be v1")
            inserted_id = await self._session.scalar(
                insert(InvestigationEnvelopeRow)
                .values(**_envelope_values(envelope, updated_at=datetime.now(UTC)))
                .on_conflict_do_nothing(index_elements=[InvestigationEnvelopeRow.investigation_id])
                .returning(InvestigationEnvelopeRow.investigation_id)
            )
            if inserted_id is not None:
                return envelope
            current = await self.get(envelope.investigation_id)
            if current == envelope:
                return current
            raise VersionConflictError("Investigation envelope version changed")
        if current.version != expected_version or envelope.version != current.version + 1:
            raise VersionConflictError("Investigation envelope version changed")

        result = await self._session.execute(
            update(InvestigationEnvelopeRow)
            .where(
                InvestigationEnvelopeRow.investigation_id == envelope.investigation_id,
                InvestigationEnvelopeRow.version == expected_version,
            )
            .values(**_envelope_values(envelope, updated_at=datetime.now(UTC)))
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            raise VersionConflictError("Investigation envelope version changed")
        await self._session.flush()
        return envelope


def _envelope_values(envelope: InvestigationEnvelope, *, updated_at: datetime) -> dict[str, Any]:
    return {
        "investigation_id": envelope.investigation_id,
        "allowed_providers": list(envelope.allowed_providers),
        "budget_snapshot": _budget_to_payload(envelope.budget),
        "acquire_hits_allowed": envelope.acquire_hits_allowed,
        "disclosure_tlp": envelope.disclosure.tlp.value if envelope.disclosure.tlp else None,
        "disclosure_do_not_submit": envelope.disclosure.do_not_submit,
        "disclosure_external_llm_allowed": envelope.disclosure.external_llm_allowed,
        "approval_decision_id": envelope.approval_decision_id,
        "approval_actor_id": envelope.approval_actor_id,
        "authority_kind": envelope.authority_kind.value,
        "inherited_policy_id": envelope.inherited_policy_id,
        "inherited_policy_version": envelope.inherited_policy_version,
        "inherited_policy_event_id": envelope.inherited_policy_event_id,
        "approved_at": envelope.approved_at,
        "updated_at": updated_at,
        "version": envelope.version,
    }


def _envelope_from_row(row: InvestigationEnvelopeRow) -> InvestigationEnvelope:
    return InvestigationEnvelope(
        investigation_id=row.investigation_id,
        allowed_providers=tuple(row.allowed_providers),
        budget=_budget_from_payload(row.budget_snapshot),
        acquire_hits_allowed=row.acquire_hits_allowed,
        disclosure=DisclosureBounds(
            tlp=TLPLevel(row.disclosure_tlp) if row.disclosure_tlp is not None else None,
            do_not_submit=row.disclosure_do_not_submit,
            external_llm_allowed=row.disclosure_external_llm_allowed,
        ),
        approval_decision_id=row.approval_decision_id,
        approval_actor_id=row.approval_actor_id,
        authority_kind=EnvelopeAuthorityKind(
            row.authority_kind or EnvelopeAuthorityKind.HUMAN_G2.value
        ),
        inherited_policy_id=row.inherited_policy_id,
        inherited_policy_version=row.inherited_policy_version,
        inherited_policy_event_id=row.inherited_policy_event_id,
        approved_at=row.approved_at,
        version=row.version,
    )


class SqlAlchemyInvestigationBudgetRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, investigation_id: UUID) -> InvestigationBudgetSnapshot | None:
        row = await self._session.scalar(
            select(InvestigationBudgetRecordRow)
            .where(InvestigationBudgetRecordRow.investigation_id == investigation_id)
            .execution_options(populate_existing=True)
        )
        return await self._snapshot_from_row(row) if row is not None else None

    async def save_if_version(
        self,
        snapshot: InvestigationBudgetSnapshot,
        *,
        expected_version: int | None,
    ) -> InvestigationBudgetSnapshot:
        row = await self._session.scalar(
            select(InvestigationBudgetRecordRow)
            .where(InvestigationBudgetRecordRow.investigation_id == snapshot.investigation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            if expected_version is not None or snapshot.version != 1:
                raise VersionConflictError("A first investigation budget must be v1")
            inserted_id = await self._session.scalar(
                insert(InvestigationBudgetRecordRow)
                .values(
                    investigation_id=snapshot.investigation_id,
                    version=snapshot.version,
                    updated_at=datetime.now(UTC),
                )
                .on_conflict_do_nothing(
                    index_elements=[InvestigationBudgetRecordRow.investigation_id]
                )
                .returning(InvestigationBudgetRecordRow.investigation_id)
            )
            if inserted_id is not None:
                await self._write_budget_children(snapshot)
                await self._session.flush()
                saved = await self.get(snapshot.investigation_id)
                if saved is None:
                    raise RuntimeError("Saved investigation budget was not visible")
                return saved
            current = await self.get(snapshot.investigation_id)
            if current == snapshot:
                return current
            raise VersionConflictError("Investigation budget version changed")

        current = await self._snapshot_from_row(row)
        if current == snapshot:
            return current
        if current.version != expected_version or snapshot.version != current.version + 1:
            raise VersionConflictError("Investigation budget version changed")

        result = await self._session.execute(
            update(InvestigationBudgetRecordRow)
            .where(
                InvestigationBudgetRecordRow.investigation_id == snapshot.investigation_id,
                InvestigationBudgetRecordRow.version == expected_version,
            )
            .values(version=snapshot.version, updated_at=datetime.now(UTC))
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            raise VersionConflictError("Investigation budget version changed")
        await self._replace_budget_children(snapshot)
        await self._session.flush()
        saved = await self.get(snapshot.investigation_id)
        if saved is None:
            raise RuntimeError("Saved investigation budget was not visible")
        return saved

    async def _snapshot_from_row(
        self, row: InvestigationBudgetRecordRow
    ) -> InvestigationBudgetSnapshot:
        limits_rows = await self._session.scalars(
            select(InvestigationBudgetLimitRow)
            .where(InvestigationBudgetLimitRow.investigation_id == row.investigation_id)
            .order_by(InvestigationBudgetLimitRow.dimension)
        )
        limits = {BudgetDimension(item.dimension): item.amount for item in limits_rows}
        reservations = await self._session.scalars(
            select(InvestigationBudgetReservationRow)
            .where(InvestigationBudgetReservationRow.investigation_id == row.investigation_id)
            .order_by(InvestigationBudgetReservationRow.sequence)
        )
        budget = InvestigationBudget(limits=limits)
        for reservation in reservations:
            amount_rows = await self._session.scalars(
                select(InvestigationBudgetReservationAmountRow)
                .where(
                    InvestigationBudgetReservationAmountRow.investigation_id
                    == row.investigation_id,
                    InvestigationBudgetReservationAmountRow.operation_key
                    == reservation.operation_key,
                )
                .order_by(InvestigationBudgetReservationAmountRow.dimension)
            )
            amounts: dict[BudgetDimension, int] = {}
            committed: dict[BudgetDimension, int] = {}
            for amount_row in amount_rows:
                dimension = BudgetDimension(amount_row.dimension)
                if amount_row.reserved_amount is not None:
                    amounts[dimension] = amount_row.reserved_amount
                if amount_row.committed_amount is not None:
                    committed[dimension] = amount_row.committed_amount
            status = BudgetReservationStatus(reservation.status)
            budget.restore_reservation(
                BudgetReservation(
                    operation_key=reservation.operation_key,
                    amounts=amounts,
                    status=status,
                    committed_amounts=committed,
                )
            )
        return InvestigationBudgetSnapshot(
            investigation_id=row.investigation_id,
            version=row.version,
            budget=budget,
        )

    async def _write_budget_children(self, snapshot: InvestigationBudgetSnapshot) -> None:
        budget = snapshot.budget
        self._session.add_all(
            [
                InvestigationBudgetLimitRow(
                    investigation_id=snapshot.investigation_id,
                    dimension=dimension.value,
                    amount=amount,
                )
                for dimension, amount in budget.limits.items()
            ]
        )
        reservations = budget.reservations
        self._session.add_all(
            [
                InvestigationBudgetReservationRow(
                    investigation_id=snapshot.investigation_id,
                    operation_key=reservation.operation_key,
                    status=reservation.status.value,
                    sequence=sequence,
                )
                for sequence, reservation in enumerate(reservations, start=1)
            ]
        )
        await self._session.flush()
        for reservation in reservations:
            dimensions = set(reservation.amounts) | set(reservation.committed_amounts)
            self._session.add_all(
                [
                    InvestigationBudgetReservationAmountRow(
                        investigation_id=snapshot.investigation_id,
                        operation_key=reservation.operation_key,
                        dimension=dimension.value,
                        reserved_amount=reservation.amounts.get(dimension),
                        committed_amount=reservation.committed_amounts.get(dimension),
                    )
                    for dimension in dimensions
                ]
            )

    async def _replace_budget_children(self, snapshot: InvestigationBudgetSnapshot) -> None:
        investigation_id = snapshot.investigation_id
        await self._session.execute(
            delete(InvestigationBudgetReservationAmountRow).where(
                InvestigationBudgetReservationAmountRow.investigation_id == investigation_id
            )
        )
        await self._session.execute(
            delete(InvestigationBudgetReservationRow).where(
                InvestigationBudgetReservationRow.investigation_id == investigation_id
            )
        )
        await self._session.execute(
            delete(InvestigationBudgetLimitRow).where(
                InvestigationBudgetLimitRow.investigation_id == investigation_id
            )
        )
        await self._write_budget_children(snapshot)


__all__ = [
    "SqlAlchemyAnalystOpinionRepository",
    "SqlAlchemyDetectionCandidateRepository",
    "SqlAlchemyEvidenceObservationRepository",
    "SqlAlchemyFindingRepository",
    "SqlAlchemyInvestigationBudgetRepository",
    "SqlAlchemyInvestigationEnvelopeRepository",
    "SqlAlchemySampleAssociationRepository",
    "SqlAlchemyToolInvocationRepository",
]
