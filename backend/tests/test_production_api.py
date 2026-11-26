"""API-level tests for the production endpoints.

These cover the "nothing started yet" entry point: the UI decides whether to
offer a start button based on a 404, so these endpoints must answer 404 — never
422 from a broken dependency wiring.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from cti_app.api import production as production_api
from cti_app.api.production import router
from cti_app.application.diagnostics import DiagnosticsLog
from cti_app.application.identity import LocalIdentityProvider
from cti_app.application.production_read_model import (
    BatchStatusItem,
    ProductionActivitySnapshot,
)
from cti_app.application.production_reconciliation_resolver import ReconciliationOutcome
from cti_app.application.production_state import (
    ProductionStateSnapshotV5,
    compute_production_state_checksum,
)
from cti_app.application.subject_production import capture_production_input_snapshot
from cti_app.domain.classification import TLP
from cti_app.domain.collection import CollectionState, SourceAcquisitionMethod
from cti_app.domain.discovery import SourceRole
from cti_app.domain.editions import EditionStatus
from cti_app.domain.entities import Subject
from cti_app.domain.jobs import JobStatus
from cti_app.domain.model_runs import ModelSubmissionState
from cti_app.domain.production import (
    PRODUCTION_RECONCILIATION_ERROR_CODE,
    AnalystInputPack,
    AnalystInvestigation,
    EditionProductionBatch,
    EditionProductionBatchItem,
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionBatchPhase,
    ProductionBatchStatus,
    ProductionReuseInvalidation,
    ProductionRun,
    ProductionRunStatus,
    ProductionStage,
    ProductionSubmissionReconciliation,
)
from cti_app.domain.production_pipeline import (
    downstream_artifacts_from_artifact_stage,
    downstream_artifacts_from_pipeline_stage,
)
from cti_app.domain.production_references import (
    PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    ProductionEditorialRole,
    ProductionSourceCriticality,
    ProductionSourceCriticalityReason,
)
from cti_app.domain.production_routing import (
    RoutingCriticalSourceDiagnosticV1,
    RoutingHumanWaiverPath,
    RoutingReasonCode,
    RoutingRemainingControlCode,
    RoutingStatus,
    RoutingWaiverUnavailableReason,
)
from cti_app.domain.publication_kind import PublicationKind
from cti_app.domain.selection import SubjectDiscoveryOrigin
from cti_app.integrations.models import BridgeTransportError
from cti_app.logging import CorrelationIdMiddleware
from tests.test_production_state import canonical_production_state_artifacts


def _origin(edition_id: UUID, subject_id: UUID) -> SubjectDiscoveryOrigin:
    return SubjectDiscoveryOrigin(
        subject_id=subject_id,
        edition_id=edition_id,
        discovery_subject_id=uuid4(),
        selection_decision_id=uuid4(),
        selected_snapshot_id=uuid4(),
        selected_snapshot_version=1,
    )


class _Origins:
    def __init__(self) -> None:
        self.items: list[SubjectDiscoveryOrigin] = []

    async def add(self, origin: SubjectDiscoveryOrigin) -> None:
        self.items.append(origin)

    async def get_by_subject(self, subject_id: UUID) -> SubjectDiscoveryOrigin | None:
        return next((origin for origin in self.items if origin.subject_id == subject_id), None)

    async def list_for_edition(self, edition_id: UUID) -> Sequence[SubjectDiscoveryOrigin]:
        return [origin for origin in self.items if origin.edition_id == edition_id]


class _Subjects:
    def __init__(self) -> None:
        self.items: dict[UUID, Subject] = {}

    def add(self, edition_id: UUID, title: str, subject_id: UUID) -> None:
        self.items.setdefault(
            subject_id,
            Subject(
                id=subject_id,
                edition_id=edition_id,
                title=title,
                slug=f"subject-{subject_id.hex}",
                tlp=TLP.AMBER,
            ),
        )

    async def get(self, subject_id: UUID) -> Subject | None:
        return self.items.get(subject_id)


class _Edition:
    def __init__(self, edition_id: UUID) -> None:
        self.id = edition_id
        self.state = EditionStatus.OPEN
        self.version = 1
        today = datetime.now(UTC).date()
        self.period_start = today
        self.period_end = today
        self.languages = ("fr",)

    def snapshot(self) -> dict[str, Any]:
        return {"id": str(self.id), "state": self.state.value, "version": self.version}


class _Editions:
    def __init__(self) -> None:
        self.items: dict[UUID, _Edition] = {}

    async def get(self, edition_id: UUID) -> _Edition:
        return self.items.setdefault(edition_id, _Edition(edition_id))

    async def get_for_update(self, edition_id: UUID) -> _Edition:
        return await self.get(edition_id)

    async def update(self, edition: _Edition, expected_version: int) -> bool:
        if edition.version != expected_version + 1:
            return False
        self.items[edition.id] = edition
        return True


class _Audit:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def append(self, event: Any) -> None:
        self.events.append(event)


class _DiscoveryLineage:
    """The Discovery identity, snapshot and candidates a run freezes.

    Production resolves its inputs through `SubjectDiscoveryOrigin` and the
    active snapshot, so the fakes model that chain instead of the batches the
    old editorial projection used to walk.
    """

    def __init__(self) -> None:
        self.canonical_ids: dict[UUID, UUID] = {}
        self.candidates: dict[UUID, list[SimpleNamespace]] = {}
        self.snapshots: dict[UUID, SimpleNamespace] = {}

    def register(self, edition_id: UUID, discovery_subject_id: UUID) -> UUID:
        """Add one canonical discovery subject with a single member candidate."""
        self.canonical_ids[discovery_subject_id] = discovery_subject_id
        candidate_id = uuid4()
        candidate = SimpleNamespace(
            id=candidate_id,
            discovery_batch_id=uuid4(),
            actor_or_campaign="Campaign X",
            evidence=SimpleNamespace(
                actors=("Actor Y",),
                campaigns=(),
                sources=(
                    SimpleNamespace(
                        id=uuid4(),
                        canonical_url=f"https://example.test/{candidate_id.hex}",
                        role=SourceRole.PRIMARY,
                        title="Candidate source",
                        publisher="Publisher",
                        published_at=date(2026, 8, 2),
                        tlp=TLP.CLEAR,
                        sensitivity="public",
                        external_llm_allowed=True,
                    ),
                ),
            ),
        )
        self.candidates.setdefault(edition_id, []).append(candidate)
        snapshot = self.snapshots.get(edition_id)
        entry = SimpleNamespace(
            subject_id=discovery_subject_id,
            member_references=(SimpleNamespace(candidate_id=candidate_id),),
            candidate=SimpleNamespace(summary="Résumé Discovery"),
        )
        subjects = (*snapshot.subjects, entry) if snapshot is not None else (entry,)
        self.snapshots[edition_id] = SimpleNamespace(
            id=snapshot.id if snapshot is not None else uuid4(),
            version=7,
            subjects=subjects,
        )
        return candidate_id


class _DiscoverySubjectIdentities:
    def __init__(self, lineage: _DiscoveryLineage) -> None:
        self._lineage = lineage

    async def resolve_canonical_subject(self, subject_id: UUID) -> UUID:
        return self._lineage.canonical_ids.get(subject_id, subject_id)


class _DiscoverySnapshots:
    def __init__(self, lineage: _DiscoveryLineage) -> None:
        self._lineage = lineage

    async def get_active(self, edition_id: UUID) -> SimpleNamespace | None:
        return self._lineage.snapshots.get(edition_id)


class _DiscoveryCandidates:
    def __init__(self, lineage: _DiscoveryLineage) -> None:
        self._lineage = lineage

    async def list_for_edition(
        self, edition_id: UUID, include_replaced: bool = False
    ) -> Sequence[SimpleNamespace]:
        return list(self._lineage.candidates.get(edition_id, []))


class _Snapshots:
    def __init__(self) -> None:
        self.items: dict[UUID, Any] = {}

    async def add(self, snapshot: Any) -> None:
        self.items[snapshot.production_run_id] = snapshot

    async def get_by_run(self, run_id: UUID) -> Any | None:
        return self.items.get(run_id)


class _Runs:
    def __init__(self) -> None:
        self.items: dict[UUID, ProductionRun] = {}

    async def add(self, run: ProductionRun) -> None:
        self.items[run.id] = run

    async def get(self, run_id: UUID) -> ProductionRun | None:
        return self.items.get(run_id)

    async def get_for_update(self, run_id: UUID) -> ProductionRun | None:
        # A real SQL repository reloads a distinct object on every fetch;
        # returning the exact same reference here would let a caller that
        # merely mutates in place look correct by accident. `replace` detaches
        # the returned object so only an explicit `save` makes a change stick.
        run = self.items.get(run_id)
        return dataclasses.replace(run) if run is not None else None

    async def save(self, run: ProductionRun) -> None:
        self.items[run.id] = run

    async def get_current_for_subject(self, subject_id: UUID) -> ProductionRun | None:
        # Mirrors the real repository: the highest subject-local run number
        # wins, not insertion order — a new run must shadow the old one.
        matches = [r for r in self.items.values() if r.subject_id == subject_id]
        return max(matches, key=lambda r: r.run_number) if matches else None

    async def get_latest_terminal_for_edition_subject(
        self, edition_id: UUID, subject_id: UUID
    ) -> ProductionRun | None:
        matches = [
            r
            for r in self.items.values()
            if r.edition_id == edition_id
            and r.subject_id == subject_id
            and r.status not in (ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING)
        ]
        return max(matches, key=lambda r: r.run_number) if matches else None

    async def lock_creation_for_subject(self, subject_id: UUID) -> None:
        del subject_id

    async def allocate_next_run_number(self, subject_id: UUID) -> int:
        return 1 + max(
            (r.run_number for r in self.items.values() if r.subject_id == subject_id),
            default=0,
        )

    async def list_for_edition(self, edition_id: UUID) -> Sequence[ProductionRun]:
        return [r for r in self.items.values() if r.edition_id == edition_id]

    async def list_for_subject(self, subject_id: UUID) -> Sequence[ProductionRun]:
        return sorted(
            (r for r in self.items.values() if r.subject_id == subject_id),
            key=lambda r: r.run_number,
            reverse=True,
        )


class _Batches:
    def __init__(self) -> None:
        self.items: dict[UUID, EditionProductionBatch] = {}

    async def add(self, batch: EditionProductionBatch) -> None:
        self.items[batch.id] = batch

    async def get(self, batch_id: UUID) -> EditionProductionBatch | None:
        return self.items.get(batch_id)

    async def get_by_idempotency_key(
        self, edition_id: UUID, idempotency_key: str
    ) -> EditionProductionBatch | None:
        return next(
            (
                batch
                for batch in self.items.values()
                if batch.edition_id == edition_id and batch.idempotency_key == idempotency_key
            ),
            None,
        )

    async def get_for_update(self, batch_id: UUID) -> EditionProductionBatch | None:
        return self.items.get(batch_id)

    async def save(self, batch: EditionProductionBatch) -> None:
        self.items[batch.id] = batch

    async def get_latest_for_edition(self, edition_id: UUID) -> EditionProductionBatch | None:
        matches = [b for b in self.items.values() if b.edition_id == edition_id]
        return matches[-1] if matches else None

    async def get_active_for_edition(self, edition_id: UUID) -> EditionProductionBatch | None:
        return next(
            (
                b
                for b in self.items.values()
                if b.edition_id == edition_id and b.status in ("queued", "running", "paused")
            ),
            None,
        )

    async def list_recent_for_edition(
        self, edition_id: UUID, limit: int
    ) -> Sequence[EditionProductionBatch]:
        # Mirrors the SQL repository: finished batches only, newest first.
        matches = [
            b
            for b in self.items.values()
            if b.edition_id == edition_id and b.status not in ("queued", "running", "paused")
        ]
        return list(reversed(matches))[:limit]


class _BatchItems:
    def __init__(self) -> None:
        self.items: list[EditionProductionBatchItem] = []

    async def append_many(self, items: Sequence[EditionProductionBatchItem]) -> None:
        self.items.extend(items)

    async def list_for_batch(self, batch_id: UUID) -> Sequence[EditionProductionBatchItem]:
        return [i for i in self.items if i.batch_id == batch_id]

    async def get_by_run(self, run_id: UUID) -> EditionProductionBatchItem | None:
        return next((item for item in self.items if item.production_run_id == run_id), None)


class _BatchStatusReadModel:
    """In-memory port double; one call represents one set-based read."""

    def __init__(self, uow: Any) -> None:
        self._uow = uow
        self.calls = 0
        self.snapshots: dict[UUID, SimpleNamespace] = {}
        self.activity_calls = 0
        self.activity_snapshots: dict[UUID, ProductionActivitySnapshot] = {}

    async def list_activity_for_runs(
        self, run_ids: Sequence[UUID]
    ) -> Sequence[ProductionActivitySnapshot]:
        self.activity_calls += 1
        return tuple(
            self.activity_snapshots[run_id]
            for run_id in run_ids
            if run_id in self.activity_snapshots
        )

    async def list_for_batch(self, batch_id: UUID) -> Sequence[BatchStatusItem]:
        self.calls += 1
        items = [
            item
            for item in self._uow.edition_production_batch_items.items
            if item.batch_id == batch_id
        ]
        runs = self._uow.production_runs.items
        subjects = self._uow.subjects.items
        result: list[BatchStatusItem] = []
        for item in items:
            run = runs.get(item.production_run_id)
            if run is None:
                continue
            subject = subjects.get(item.subject_id)
            snapshot = self.snapshots.get(run.id)
            result.append(
                BatchStatusItem(
                    position=item.position,
                    subject_id=item.subject_id,
                    title=(
                        snapshot.subject_title
                        if snapshot is not None
                        else subject.title
                        if subject is not None
                        else str(item.subject_id)
                    ),
                    run_id=run.id,
                    status=run.status,
                    current_stage=run.current_stage,
                    pipeline_generation=run.pipeline_generation,
                    auto_recovery_count=item.auto_recovery_count,
                    error_code=run.error_code,
                    error_message=run.error_message,
                    extraction_progress=run.extraction_progress,
                )
            )
        return result


class _Artifacts:
    def __init__(self) -> None:
        self.items: list[ProductionArtifact] = []

    async def get(self, artifact_id: UUID) -> ProductionArtifact | None:
        return next((artifact for artifact in self.items if artifact.id == artifact_id), None)

    async def append(self, artifact: ProductionArtifact) -> None:
        self.items.append(artifact)

    async def list_for_run(self, run_id: UUID) -> Sequence[Any]:
        return [artifact for artifact in self.items if artifact.production_run_id == run_id]

    async def get_current(self, run_id: UUID, stage: str) -> ProductionArtifact | None:
        matches = [
            artifact
            for artifact in self.items
            if artifact.production_run_id == run_id
            and artifact.stage.value == stage
            and artifact.status is not ProductionArtifactStatus.STALE
        ]
        return max(matches, key=lambda artifact: artifact.version) if matches else None

    async def mark_downstream_stale(self, run_id: UUID, stage: str) -> None:
        try:
            downstream = downstream_artifacts_from_artifact_stage(
                ProductionArtifactStage(stage), inclusive=False
            )
        except ValueError:
            return
        affected = {item.value for item in downstream}
        for artifact in self.items:
            if artifact.production_run_id == run_id and artifact.stage.value in affected:
                artifact.status = ProductionArtifactStatus.STALE

    async def mark_from_stage_stale(self, run_id: UUID, stage: str) -> list[str]:
        """Mirror the SQL repository's selected-stage-plus-downstream semantics."""
        try:
            affected = downstream_artifacts_from_pipeline_stage(
                ProductionStage(stage), inclusive=True
            )
        except ValueError:
            return []
        affected_values = [item.value for item in affected]
        for artifact in self.items:
            if (
                artifact.production_run_id == run_id
                and artifact.stage.value in affected_values
                and artifact.status is not ProductionArtifactStatus.STALE
            ):
                artifact.status = ProductionArtifactStatus.STALE
        return affected_values


class _RoutingDecisions:
    def __init__(self) -> None:
        self.items: dict[UUID, Any] = {}

    async def get(self, decision_id: UUID) -> Any | None:
        return self.items.get(decision_id)


class _SourceCollections:
    async def list_for_subject(self, subject_id: UUID) -> Sequence[SimpleNamespace]:
        del subject_id
        return [SimpleNamespace(state=CollectionState.ARCHIVED)]


class _Investigations:
    def __init__(self) -> None:
        self.items: dict[UUID, AnalystInvestigation] = {}

    async def get(self, investigation_id: UUID) -> AnalystInvestigation | None:
        return self.items.get(investigation_id)

    async def get_for_run(self, run_id: UUID) -> AnalystInvestigation | None:
        return next(
            (item for item in self.items.values() if item.production_run_id == run_id), None
        )

    async def add(self, investigation: AnalystInvestigation) -> None:
        self.items[investigation.id] = investigation

    async def save(self, investigation: AnalystInvestigation) -> None:
        self.items[investigation.id] = investigation


class _InputPacks:
    def __init__(self) -> None:
        self.items: dict[UUID, AnalystInputPack] = {}

    async def get_for_investigation(self, investigation_id: UUID) -> AnalystInputPack | None:
        return next(
            (item for item in self.items.values() if item.investigation_id == investigation_id),
            None,
        )

    async def append(self, pack: AnalystInputPack) -> None:
        self.items[pack.id] = pack


class _ReuseInvalidations:
    def __init__(self) -> None:
        self.items: list[ProductionReuseInvalidation] = []

    async def add(self, invalidation: ProductionReuseInvalidation) -> None:
        self.items.append(invalidation)

    async def list_for_subject(
        self, edition_id: UUID, subject_id: UUID
    ) -> Sequence[ProductionReuseInvalidation]:
        return [
            item
            for item in self.items
            if item.edition_id == edition_id and item.subject_id == subject_id
        ]


class _Uow:
    """Single shared in-memory unit of work; commit is a no-op."""

    def __init__(self) -> None:
        self.subjects = _Subjects()
        self.subject_discovery_origins = _Origins()
        self.editions = _Editions()
        self.discovery_lineage = _DiscoveryLineage()
        self.discovery_subject_identities = _DiscoverySubjectIdentities(self.discovery_lineage)
        self.discovery_snapshots = _DiscoverySnapshots(self.discovery_lineage)
        self.discovery_candidates = _DiscoveryCandidates(self.discovery_lineage)
        self.production_runs = _Runs()
        self.production_input_snapshots = _Snapshots()
        self.edition_production_batches = _Batches()
        self.edition_production_batch_items = _BatchItems()
        self.production_artifacts = _Artifacts()
        self.production_routing_decisions = _RoutingDecisions()
        self.edition_audit = _Audit()
        self.batch_status_read_model = _BatchStatusReadModel(self)
        self.source_collections = _SourceCollections()
        self.analyst_investigations = _Investigations()
        self.analyst_input_packs = _InputPacks()
        self.production_reuse_invalidations = _ReuseInvalidations()

    async def __aenter__(self) -> _Uow:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _Job:
    def __init__(self) -> None:
        self.id = uuid4()
        self.status = JobStatus.QUEUED


class _Jobs:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []
        self.jobs_by_key: dict[str, _Job] = {}
        self.fail_before_submit = False

    async def submit(self, **kwargs: Any) -> _Job:
        if self.fail_before_submit:
            self.fail_before_submit = False
            raise RuntimeError("crash before job submit")
        existing = self.jobs_by_key.get(kwargs["idempotency_key"])
        if existing is not None:
            return existing
        job = _Job()
        self.submitted.append(kwargs)
        self.jobs_by_key[kwargs["idempotency_key"]] = job
        return job


class _TrackedJob:
    def __init__(self, *, subject_id: UUID, run_id: UUID) -> None:
        self.id = uuid4()
        self.subject_id = subject_id
        self.input_parameters = {"run_id": str(run_id)}
        self.status = JobStatus.QUEUED

    @property
    def is_terminal(self) -> bool:
        return self.status is JobStatus.CANCELLED


class _CancelableJobs:
    def __init__(self) -> None:
        self.submitted: list[dict[str, Any]] = []
        self.jobs: list[_TrackedJob] = []
        self.cancelled: list[UUID] = []

    async def submit(self, **kwargs: Any) -> _TrackedJob:
        job = _TrackedJob(
            subject_id=kwargs["aggregate_id"],
            run_id=UUID(kwargs["input_parameters"]["run_id"]),
        )
        self.submitted.append(kwargs)
        self.jobs.append(job)
        return job

    async def list_for_aggregate(
        self, aggregate_type: str, aggregate_id: UUID
    ) -> list[_TrackedJob]:
        assert aggregate_type == "subject"
        return [job for job in self.jobs if job.subject_id == aggregate_id]

    async def cancel(self, job_id: UUID, *, actor_id: str = "system") -> _TrackedJob:
        del actor_id
        job = next(job for job in self.jobs if job.id == job_id)
        job.status = JobStatus.CANCELLED
        self.cancelled.append(job.id)
        return job


class _Dispatcher:
    def __init__(self) -> None:
        self.dispatched: list[UUID] = []
        self.delays: list[int] = []
        self.fail_before_dispatch = False

    async def dispatch(self, job_id: UUID, *, delay_ms: int = 0) -> None:
        if self.fail_before_dispatch:
            self.fail_before_dispatch = False
            raise RuntimeError("crash before dispatch")
        if job_id in self.dispatched:
            return
        self.dispatched.append(job_id)
        self.delays.append(delay_ms)


class _FailingModel:
    """Import must never reach a model service or gateway."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"model must not be called during state import: {name}")


class _Bridge404:
    async def retrieve(self, response_id: str) -> dict[str, Any]:
        del response_id
        raise BridgeTransportError(
            "bridge_protocol_error", "not found", retryable=False, status_code=404
        )


class _ArtifactStore:
    def __init__(self) -> None:
        self.payloads: dict[UUID, object] = {}

    async def store_stage_payloads(
        self,
        *,
        raw: str | None = None,
        canonical: dict[str, Any] | None = None,
        rendered: str | None = None,
    ) -> tuple[UUID | None, UUID | None, UUID | None]:
        async def save(value: object | None) -> UUID | None:
            if value is None:
                return None
            blob_id = uuid4()
            self.payloads[blob_id] = value
            return blob_id

        return await save(raw), await save(canonical), await save(rendered)

    async def read_json(self, blob_id: UUID) -> dict[str, Any]:
        value = self.payloads[blob_id]
        assert isinstance(value, dict)
        return value

    async def read_bytes(self, blob_id: UUID) -> bytes:
        value = self.payloads[blob_id]
        assert isinstance(value, dict)
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")

    async def read_text(self, blob_id: UUID) -> str:
        value = self.payloads[blob_id]
        assert isinstance(value, str)
        return value

    async def put_canonical_json(self, payload: dict[str, Any], *, bucket: str) -> tuple[UUID, str]:
        del bucket
        encoded = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        blob_id = uuid4()
        self.payloads[blob_id] = payload
        return blob_id, hashlib.sha256(encoded).hexdigest()


@pytest.fixture
def uow() -> _Uow:
    return _Uow()


def _select(uow: _Uow, edition_id: UUID, title: str, subject_id: UUID) -> None:
    uow.subjects.add(edition_id, title, subject_id)
    origin = _origin(edition_id, subject_id)
    uow.subject_discovery_origins.items.append(origin)
    uow.discovery_lineage.register(edition_id, origin.discovery_subject_id)


@pytest.fixture
def production_app(uow: _Uow) -> FastAPI:
    application = FastAPI()
    application.add_middleware(CorrelationIdMiddleware)
    application.include_router(router)
    application.state.uow_factory = lambda: uow
    application.state.job_service = _Jobs()
    application.state.job_dispatcher = _Dispatcher()
    application.state.identity_provider = LocalIdentityProvider()
    application.state.production_artifact_store = _ArtifactStore()
    application.state.model_service = _FailingModel()
    application.state.model_gateway = _FailingModel()
    return application


@pytest.fixture
async def api(production_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=production_app), base_url="http://test"
    ) as client:
        yield client


async def _start_batch(
    api: AsyncClient,
    edition_id: UUID,
    subject_ids: Sequence[UUID],
    *,
    idempotency_key: str = "production-test-batch",
) -> Any:
    return await api.post(
        f"/api/editions/{edition_id}/production/batches",
        headers={"Idempotency-Key": idempotency_key},
        json={"subject_ids": [str(subject_id) for subject_id in subject_ids]},
    )


async def test_get_subject_production_without_run_returns_404(api: AsyncClient) -> None:
    """The latest-run shortcut never creates a run; no run is a plain 404."""
    response = await api.get(f"/api/subjects/{uuid4()}/production")

    assert response.status_code == 404
    assert response.status_code != 422


async def test_get_edition_production_without_batch_returns_an_empty_board(
    api: AsyncClient,
) -> None:
    edition_id = uuid4()
    response = await api.get(f"/api/editions/{edition_id}/production")

    assert response.status_code == 200
    assert response.json() == {
        "edition_id": str(edition_id),
        "active_batch": None,
        "subjects": [],
        "recent_batches": [],
    }


async def test_get_edition_production_exposes_subject_activity_schema(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Probe", subject_id)
    run = ProductionRun(subject_id=subject_id, edition_id=edition_id)
    await uow.production_runs.add(run)
    created_at = datetime.now(UTC)
    uow.batch_status_read_model.activity_snapshots[run.id] = ProductionActivitySnapshot(
        subject_id=subject_id,
        run_id=run.id,
        stage=run.current_stage,
        run_status=run.status,
        job_kind="production.subject.reconciliation_probe",
        job_status="queued",
        job_created_at=created_at,
        attempt=1,
    )

    response = await api.get(f"/api/editions/{edition_id}/production")

    assert response.status_code == 200, response.text
    body = response.json()
    activity = body["subjects"][0]["activity"]
    assert activity["kind"] == "reconciliation_probe"
    assert activity["stage"] == run.current_stage.value
    assert activity["started_at"] == created_at.isoformat()
    assert activity["attempt"] == 1
    assert "aucune requête modèle" in activity["detail"]
    assert uow.batch_status_read_model.activity_calls == 1


async def test_batch_status_marks_a_manual_retry_reopening_review(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Retry", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    batch_id = UUID(started.json()["batch_id"])
    batch = uow.edition_production_batches.items[batch_id]
    item = uow.edition_production_batch_items.items[0]
    run = uow.production_runs.items[item.production_run_id]
    run.pipeline_generation = 1
    batch.status = ProductionBatchStatus.RUNNING
    batch.phase = ProductionBatchPhase.REVIEW

    response = await api.get(f"/api/editions/{edition_id}/production")

    assert response.status_code == 200, response.text
    assert response.json()["active_batch"]["reactivated_by_retry"] is True


async def test_invalidate_reuse_without_run_returns_404(api: AsyncClient) -> None:
    response = await api.post(
        f"/api/subjects/{uuid4()}/production/reuse/invalidate",
        json={"from_stage": "references"},
    )

    assert response.status_code == 404


async def test_invalidate_reuse_rejects_active_run(api: AsyncClient, uow: _Uow) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Active", subject_id)
    await uow.production_runs.add(ProductionRun(subject_id=subject_id, edition_id=edition_id))

    response = await api.post(
        f"/api/subjects/{subject_id}/production/reuse/invalidate",
        json={"from_stage": "references"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "reuse_invalidation_run_active"


async def test_source_addition_promotion_fence_conflict_maps_to_409(
    api: AsyncClient, uow: _Uow, monkeypatch: pytest.MonkeyPatch
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Promotion fence", subject_id)
    run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        status=ProductionRunStatus.RUNNING,
    )
    await uow.production_runs.add(run)

    class _Service:
        async def promote_for_routing(self, **_kwargs: Any) -> Any:
            raise production_api.SourceAdditionConflictError("source_addition_fence_conflict")

    monkeypatch.setattr(
        production_api, "_production_source_addition_service", lambda _request: _Service()
    )
    response = await api.post(
        f"/api/subjects/{subject_id}/production/source-additions/promote",
        json={
            "production_run_id": str(run.id),
            "request_id": str(uuid4()),
            "expected_pipeline_generation": run.pipeline_generation,
            "base_artifacts": [
                {
                    "stage": stage,
                    "artifact_id": str(uuid4()),
                    "canonical_sha256": "a" * 64,
                }
                for stage in ("references", "extraction", "relevance_projection")
            ],
            "manifest_hash": "b" * 64,
        },
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "source_addition_fence_conflict"


@pytest.mark.parametrize("from_stage", ["sources", "assembly"])
async def test_invalidate_reuse_rejects_non_costly_stage(
    api: AsyncClient, uow: _Uow, from_stage: str
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Rejected", subject_id)
    await uow.production_runs.add(
        _terminal_run(edition_id, subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    )

    response = await api.post(
        f"/api/subjects/{subject_id}/production/reuse/invalidate",
        json={"from_stage": from_stage},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "reuse_invalidation_stage_not_allowed"
    assert uow.production_reuse_invalidations.items == []


@pytest.mark.parametrize(
    "from_stage", ["references", "extraction", "synthesis", "editorial_enrichment"]
)
async def test_invalidate_reuse_persists_identity_from_provider(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    from_stage: str,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Accepted", subject_id)
    run = _terminal_run(edition_id, subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    await uow.production_runs.add(run)
    production_app.state.identity_provider = LocalIdentityProvider("provider-user")

    response = await api.post(
        f"/api/subjects/{subject_id}/production/reuse/invalidate",
        json={"from_stage": from_stage, "actor_id": "spoofed-body-user"},
        headers={"X-Correlation-ID": "reuse-api-correlation"},
    )

    assert response.status_code == 200, response.text
    persisted = uow.production_reuse_invalidations.items
    assert len(persisted) == 1
    invalidation = persisted[0]
    assert invalidation.edition_id == edition_id
    assert invalidation.subject_id == subject_id
    assert invalidation.from_stage.value == from_stage
    assert invalidation.actor_id == "provider-user"
    assert invalidation.correlation_id == "reuse-api-correlation"
    assert invalidation.occurred_at.tzinfo is not None


async def test_subject_production_has_no_start_endpoint(api: AsyncClient, uow: _Uow) -> None:
    """Starting a single subject goes through the edition batch primitive only."""
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)

    response = await api.post(f"/api/subjects/{subject_id}/production", json={})

    assert response.status_code == 405, response.text


async def test_start_subject_production_ignores_spoofed_user_query_parameter(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "Identity", subject_id)
    production_app.state.identity_provider = LocalIdentityProvider("real-user")

    response = await api.post(
        f"/api/editions/{edition_id}/production/batches?user=administrator",
        headers={"Idempotency-Key": "identity-test"},
        json={"subject_ids": [str(subject_id)]},
    )

    assert response.status_code == 200, response.text
    assert production_app.state.job_service.submitted[-1]["actor_id"] == "real-user"


async def test_start_subject_production_returns_the_run_actually_started(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    """The response must reflect the run start_run() persisted, not the
    QUEUED object create_run() handed back before it was started -- the fake
    repository detaches objects on every fetch, like the real SQL one does,
    so this only passes if the API keeps the object start_run() returns."""
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)

    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 200, response.text
    run = next(iter(uow.production_runs.items.values()))
    assert run.status is ProductionRunStatus.RUNNING
    assert run.current_stage is ProductionStage.SOURCES

    jobs = production_app.state.job_service
    sources_jobs = [job for job in jobs.submitted if job["kind"] == "production.subject.sources"]
    assert len(sources_jobs) == 1
    assert sources_jobs[0]["max_attempts"] == 3
    edition = await uow.editions.get(edition_id)
    assert edition.state is EditionStatus.OPEN
    assert edition.version == 1


async def test_start_subject_production_rejects_archived_edition_without_mutation(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "Archived", subject_id)
    edition = await uow.editions.get(edition_id)
    edition.state = EditionStatus.ARCHIVED
    version = edition.version

    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "production_edition_archived"
    assert uow.production_runs.items == {}
    assert production_app.state.job_service.submitted == []
    assert production_app.state.job_dispatcher.dispatched == []
    assert edition.state is EditionStatus.ARCHIVED
    assert edition.version == version


async def test_archive_winning_batch_dispatch_fence_submits_nothing(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "Race", subject_id)
    edition = await uow.editions.get(edition_id)

    async def archive_before_dispatch(
        _uow_factory: Any,
        _run_id: UUID,
        *,
        batch_id: UUID | None = None,
    ) -> bool:
        del _uow_factory, _run_id, batch_id
        edition.state = EditionStatus.ARCHIVED
        return False

    monkeypatch.setattr(production_api, "_production_run_can_dispatch", archive_before_dispatch)
    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 200, response.text
    assert production_app.state.job_service.submitted == []
    assert production_app.state.job_dispatcher.dispatched == []
    assert edition.state is EditionStatus.ARCHIVED


async def test_standalone_cancellation_exposes_archived_conflict_without_mutation(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "Cancel archived", subject_id)

    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    run_id = next(iter(uow.production_runs.items))
    edition = await uow.editions.get(edition_id)
    edition.state = EditionStatus.ARCHIVED
    version = edition.version

    response = await api.post(f"/api/subjects/{subject_id}/production/cancel")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "production_edition_archived"
    assert uow.production_runs.items[run_id].status is ProductionRunStatus.RUNNING
    assert edition.state is EditionStatus.ARCHIVED
    assert edition.version == version
    assert len(production_app.state.job_service.submitted) == 1


async def test_rebuild_references_resume_retries_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id = uuid4()
    run_id = uuid4()

    class _Runs:
        async def get_current_for_subject(self, requested_subject_id: UUID) -> Any:
            if requested_subject_id != subject_id:
                return None
            return SimpleNamespace(id=run_id)

    class _Uow:
        production_runs = _Runs()

        async def __aenter__(self) -> _Uow:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    class _ReferenceRepair:
        async def rebuild_from_archived_q1(self, requested_run_id: UUID, *, actor_id: str) -> Any:
            assert requested_run_id == run_id
            assert actor_id == "repair-analyst"
            return SimpleNamespace(
                artifact=SimpleNamespace(id=uuid4()),
                changed=True,
                restored_source_ids=(),
                restored_event_ids=(),
            )

    async def retry_stage(
        _request: Any,
        requested_run_id: UUID,
        payload: Any,
        _actor_id: str,
    ) -> dict[str, str]:
        assert requested_run_id == run_id
        return {"stage": payload.stage.value}

    monkeypatch.setattr(production_api, "_retry_production_run", retry_stage)
    application = FastAPI()
    application.include_router(router)
    application.state.uow_factory = _Uow
    application.state.production_reference_repair_service = _ReferenceRepair()
    application.state.identity_provider = LocalIdentityProvider("repair-analyst")

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/api/subjects/{subject_id}/production/repairs/rebuild-references",
            json={"resume": True},
        )

    assert response.status_code == 200, response.text
    assert response.json()["resume"]["stage"] == ProductionStage.EXTRACTION.value


async def test_start_edition_uses_subject_origins_for_eligibility(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subjects = [uuid4() for _ in range(3)]
    for name, subject_id in zip(("A", "B", "C"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)

    response = await _start_batch(api, edition_id, subjects)

    assert response.status_code == 200, response.text
    assert response.json()["items"] == 3
    edition = await uow.editions.get(edition_id)
    assert edition.state is EditionStatus.OPEN
    assert edition.version == 1


async def test_start_edition_rejects_an_archived_edition(api: AsyncClient, uow: _Uow) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "A", subject_id)
    edition = await uow.editions.get(edition_id)
    edition.state = EditionStatus.ARCHIVED
    version = edition.version

    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 409
    assert not uow.edition_production_batches.items
    assert edition.state is EditionStatus.ARCHIVED
    assert edition.version == version


async def test_start_edition_honours_subject_selection(api: AsyncClient, uow: _Uow) -> None:
    edition_id = uuid4()
    subjects = [uuid4() for _ in range(3)]
    for name, subject_id in zip(("A", "B", "C"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    uow.subject_discovery_origins.items[:] = [
        uow.subject_discovery_origins.items[2],
        uow.subject_discovery_origins.items[0],
        uow.subject_discovery_origins.items[1],
    ]

    response = await _start_batch(api, edition_id, [subjects[0], subjects[2]])

    assert response.status_code == 200, response.text
    assert response.json()["items"] == 2

    produced = [
        item.subject_id
        for item in sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    ]
    assert produced == [subjects[0], subjects[2]]


async def test_start_edition_rejects_explicit_empty_subject_selection(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "A", subject_id)

    response = await api.post(
        f"/api/editions/{edition_id}/production/batches",
        headers={"Idempotency-Key": "empty-selection"},
        json={"subject_ids": []},
    )

    assert response.status_code == 422
    assert not uow.edition_production_batches.items
    assert (await uow.editions.get(edition_id)).state is EditionStatus.OPEN


async def test_start_subject_requires_subject_discovery_origin(api: AsyncClient, uow: _Uow) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "Without origin", subject_id)
    uow.subject_discovery_origins.items.clear()

    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "production_subject_discovery_origin_missing"


async def test_start_edition_with_more_eligible_than_selected_runs_only_the_chosen_subset(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    """Reproduces the real operator scenario: 4 editorially eligible articles
    (A/B/C/D), request only B and D. The batch must contain exactly B and D
    at positions 1 and 2; A and C must receive no run and no dispatched job."""
    edition_id = uuid4()
    subject_a, subject_b, subject_c, subject_d = (uuid4() for _ in range(4))
    for name, subject_id in zip(
        ("A", "B", "C", "D"),
        (subject_a, subject_b, subject_c, subject_d),
        strict=True,
    ):
        _select(uow, edition_id, name, subject_id)

    response = await _start_batch(api, edition_id, [subject_b, subject_d])

    assert response.status_code == 200, response.text
    assert response.json()["items"] == 2

    items = sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    assert [item.subject_id for item in items] == [subject_b, subject_d]
    assert [item.position for item in items] == [1, 2]

    produced_subjects = {run.subject_id for run in uow.production_runs.items.values()}
    assert produced_subjects == {subject_b, subject_d}
    assert subject_a not in produced_subjects
    assert subject_c not in produced_subjects

    jobs = production_app.state.job_service
    sources_jobs = [job for job in jobs.submitted if job["kind"] == "production.subject.sources"]
    assert len(sources_jobs) == 1
    assert sources_jobs[0]["aggregate_id"] == subject_b


async def test_start_edition_submits_sources_job_with_standard_retry_policy(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)

    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 200, response.text
    jobs = production_app.state.job_service
    sources_jobs = [job for job in jobs.submitted if job["kind"] == "production.subject.sources"]
    assert len(sources_jobs) == 1
    assert sources_jobs[0]["max_attempts"] == 3


async def test_batch_replay_repairs_crash_after_run_promotion_before_job_submit(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "Replay before submit", subject_id)
    jobs = production_app.state.job_service
    jobs.fail_before_submit = True

    with pytest.raises(RuntimeError, match="crash before job submit"):
        await _start_batch(api, edition_id, [subject_id], idempotency_key="replay-before-submit")

    batch = next(iter(uow.edition_production_batches.items.values()))
    run = next(iter(uow.production_runs.items.values()))
    assert run.status is ProductionRunStatus.RUNNING
    assert jobs.submitted == []
    assert production_app.state.job_dispatcher.dispatched == []

    replay = await _start_batch(
        api, edition_id, [subject_id], idempotency_key="replay-before-submit"
    )

    assert replay.status_code == 200, replay.text
    assert replay.json()["batch_id"] == str(batch.id)
    assert len(uow.production_runs.items) == 1
    assert len(jobs.submitted) == 1
    assert jobs.submitted[0]["input_parameters"]["run_id"] == str(run.id)
    assert len(production_app.state.job_dispatcher.dispatched) == 1


async def test_batch_replay_repairs_crash_after_job_submit_before_dispatch(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "Replay before dispatch", subject_id)
    dispatcher = production_app.state.job_dispatcher
    dispatcher.fail_before_dispatch = True

    with pytest.raises(RuntimeError, match="crash before dispatch"):
        await _start_batch(api, edition_id, [subject_id], idempotency_key="replay-before-dispatch")

    batch = next(iter(uow.edition_production_batches.items.values()))
    run = next(iter(uow.production_runs.items.values()))
    jobs = production_app.state.job_service
    job = jobs.jobs_by_key[f"production-sources-{run.id}-g0"]
    assert run.status is ProductionRunStatus.RUNNING
    assert len(jobs.submitted) == 1
    assert dispatcher.dispatched == []

    replay = await _start_batch(
        api, edition_id, [subject_id], idempotency_key="replay-before-dispatch"
    )

    assert replay.status_code == 200, replay.text
    assert replay.json()["batch_id"] == str(batch.id)
    assert len(uow.production_runs.items) == 1
    assert len(jobs.submitted) == 1
    assert jobs.jobs_by_key[f"production-sources-{run.id}-g0"].id == job.id
    assert dispatcher.dispatched == [job.id]


async def test_batch_status_exposes_phase_schedule_and_item_error_details(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text

    batch = next(iter(uow.edition_production_batches.items.values()))
    batch.phase = ProductionBatchPhase.RECOVERY
    batch.next_dispatch_at = datetime.now(UTC)
    item = uow.edition_production_batch_items.items[0]
    item.auto_recovery_count = 1
    run = uow.production_runs.items[item.production_run_id]
    run.pipeline_generation = 2
    run.mark_failed(code="bridge_timeout", message="bridge stopped")

    response = await api.get(f"/api/editions/{edition_id}/production")
    assert response.status_code == 200, response.text
    body = response.json()["active_batch"]
    assert body["phase"] == "recovery"
    assert body["next_dispatch_at"] is not None
    assert body["item_details"][0]["auto_recovery_count"] == 1
    assert body["item_details"][0]["pipeline_generation"] == 2
    assert body["item_details"][0]["error_code"] == "bridge_timeout"
    assert body["item_details"][0]["error_message"] == "bridge stopped"
    assert "error_details" not in body["item_details"][0]


async def test_batch_pause_and_resume_are_visible_and_emit_events(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    tmp_path: Path,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    batch_id = started.json()["batch_id"]
    production_app.state.production_diagnostics = DiagnosticsLog.from_env(tmp_path)

    paused = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/pause")
    repeated = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/pause")
    board = await api.get(f"/api/editions/{edition_id}/production")

    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == "paused"
    assert paused.json()["paused_at"] is not None
    assert paused.json()["paused_by"] == "dev-analyst"
    assert paused.json()["changed"] is True
    assert repeated.status_code == 200
    assert repeated.json()["changed"] is False
    active = board.json()["active_batch"]
    assert active["status"] == "paused"
    assert active["paused_at"] == paused.json()["paused_at"]
    assert active["item_details"][0]["status"] == "running"
    assert active["item_details"][0]["paused"] is True
    assert active["item_details"][0]["paused_stage"] == "sources"

    resumed = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/resume")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "running"
    assert resumed.json()["changed"] is True
    events = [
        json.loads(line)["event"]
        for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "production.batch_paused" in events
    assert "production.batch_resumed" in events


async def test_subject_and_batch_status_expose_extraction_progress(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text

    run = uow.production_runs.items[next(iter(uow.production_runs.items))]
    progress = {
        "total_sources": 1,
        "completed_sources": 0,
        "full_total": 1,
        "full_completed": 0,
        "ioc_rules_total": 0,
        "ioc_rules_completed": 0,
        "cache_hits": 0,
        "model_calls": 1,
        "confirmed_iocs": 0,
        "contextual_iocs": 0,
        "rules_total": 0,
        "yara_rules": 0,
        "sigma_rules": 0,
        "suricata_rules": 0,
        "snort_rules": 0,
        "active_source_id": "S1",
        "active_source_title": "Source 1",
        "active_profile": "full",
        "sources": [
            {
                "source_id": "S1",
                "title": "Source 1",
                "profile": "full",
                "status": "running",
                "ioc_count": 0,
                "rule_count": 0,
            }
        ],
    }
    run.extraction_progress = progress

    subject_response = await api.get(f"/api/subjects/{subject_id}/production")
    batch_response = await api.get(f"/api/editions/{edition_id}/production")

    assert subject_response.status_code == 200, subject_response.text
    assert subject_response.json()["extraction_progress"] == progress
    assert batch_response.status_code == 200, batch_response.text
    assert (
        batch_response.json()["active_batch"]["item_details"][0]["extraction_progress"] == progress
    )


async def test_routing_projection_is_additive_and_uses_the_run_decision_pointer(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Format must not come from this title", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    run = next(iter(uow.production_runs.items.values()))

    not_yet = started.json()["item_details"][0]["routing"]
    assert not_yet["status"] == "not_yet"
    assert not_yet["publication_kind"] is None
    assert not_yet["confirmed_ioc_count"] is None
    assert not_yet["extraction_verification_state"] == "not_yet"

    decision_id = uuid4()
    run.routing_decision_id = decision_id
    uow.production_routing_decisions.items[decision_id] = SimpleNamespace(
        status=RoutingStatus.DECIDED,
        publication_kind=PublicationKind.BRIEF,
        reason_code=RoutingReasonCode.NO_SUBJECT_IOC,
        policy_version="subject-publication-routing-test-v1",
        confirmed_ioc_count=0,
        contextual_ioc_count=2,
        ambiguous_ioc_count=1,
        critical_source_diagnostics=(
            SimpleNamespace(
                source_id="source-1",
                source_url="https://source.example/brief",
                failure_code="source_not_represented",
                tier="core",
                criticality=SimpleNamespace(value="critical"),
                criticality_reason="source_required",
                policy_version="source-criticality-test-v1",
                editorial_role=None,
                acquisition_method=None,
                omission_collection_state=None,
                omission_error_code=None,
                remaining_control_code=RoutingRemainingControlCode.HUMAN_REVIEW_REQUIRED,
                human_waiver_path=RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING,
            ),
        ),
    )
    await uow.production_artifacts.append(
        ProductionArtifact(
            production_run_id=run.id,
            subject_id=subject_id,
            stage=ProductionArtifactStage.EXTRACTION,
            version=1,
            input_hash="a" * 64,
            status=ProductionArtifactStatus.VERIFIED,
        )
    )

    subject_response = await api.get(f"/api/subjects/{subject_id}/production")
    board_response = await api.get(f"/api/editions/{edition_id}/production")
    history_response = await api.get(f"/api/subjects/{subject_id}/production/runs")
    run_response = await api.get(f"/api/production/runs/{run.id}")

    assert subject_response.status_code == 200, subject_response.text
    assert board_response.status_code == 200, board_response.text
    assert history_response.status_code == 200, history_response.text
    assert run_response.status_code == 200, run_response.text
    projections = [
        subject_response.json()["routing"],
        board_response.json()["subjects"][0]["routing"],
        board_response.json()["active_batch"]["item_details"][0]["routing"],
        history_response.json()[0]["routing"],
        run_response.json()["routing"],
    ]
    for projection in projections:
        assert projection["status"] == "decided"
        assert projection["publication_kind"] == "brief"
        assert projection["reason_code"] == "no_subject_ioc"
        assert projection["policy_version"] == "subject-publication-routing-test-v1"
        assert projection["confirmed_ioc_count"] == 0
        assert projection["contextual_ioc_count"] == 2
        assert projection["ambiguous_ioc_count"] == 1
        assert projection["extraction_verification_state"] == "verified"
        assert projection["sources"][0]["source_url"] == "https://source.example/brief"

    decision = uow.production_routing_decisions.items[decision_id]
    decision.status = RoutingStatus.NEEDS_REVIEW
    decision.publication_kind = None
    decision.reason_code = RoutingReasonCode.INCOMPLETE_EXTRACTION
    review_response = await api.get(f"/api/production/runs/{run.id}")
    assert review_response.status_code == 200, review_response.text
    review_projection = review_response.json()["routing"]
    assert review_projection["status"] == "needs_review"
    assert review_projection["publication_kind"] is None
    assert review_projection["reason_code"] == "incomplete_extraction"


async def test_routing_redecision_api_forwards_cas_fences_and_returns_current_route(
    api: AsyncClient,
    production_app: FastAPI,
    uow: _Uow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id, edition_id = uuid4(), uuid4()
    run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        status=ProductionRunStatus.READY,
        current_stage=ProductionStage.RELEVANCE_PROJECTION,
    )
    await uow.production_runs.add(run)
    historical_decision_id = uuid4()
    historical_decision_hash = "a" * 64
    run.routing_decision_id = historical_decision_id
    expected_run_version = run.version
    uow_factory = production_app.state.uow_factory
    new_decision_id = uuid4()
    new_decision_hash = "b" * 64
    seen: dict[str, Any] = {}

    async def redecide(**kwargs: Any) -> Any:
        seen.update(kwargs)
        run.routing_decision_id = new_decision_id
        run.version += 1
        return SimpleNamespace(status=RoutingStatus.DECIDED)

    async def routing_view(_uow: _Uow, current: ProductionRun) -> Any:
        assert current.id == run.id
        return production_api.ProductionRoutingView(
            status="decided",
            decision_id=new_decision_id,
            decision_hash=new_decision_hash,
            pipeline_generation=run.pipeline_generation,
            run_version=run.version,
            publication_kind=PublicationKind.ARTICLE,
            reason_code=RoutingReasonCode.SUBJECT_IOC_CONFIRMED,
            policy_version="subject-publication-routing-v6-source-disposition-v1",
            confirmed_ioc_count=1,
            contextual_ioc_count=0,
            ambiguous_ioc_count=0,
            extraction_verification_state="verified",
        )

    monkeypatch.setattr(production_api, "redecide_production_routing", redecide)
    monkeypatch.setattr(production_api, "_production_routing_view", routing_view)
    production_app.state.production_artifact_store = _ArtifactStore()
    response = await api.post(
        f"/api/subjects/{subject_id}/production/routing/redecide",
        json={
            "expected_routing_decision_id": str(historical_decision_id),
            "expected_decision_hash": historical_decision_hash,
            "expected_pipeline_generation": run.pipeline_generation,
            "expected_run_version": expected_run_version,
        },
    )

    assert response.status_code == 200, response.text
    assert seen["uow_factory"] is uow_factory
    assert seen["artifact_store"] is production_app.state.production_artifact_store
    assert seen["production_run_id"] == run.id
    assert seen["expected_routing_decision_id"] == historical_decision_id
    assert seen["expected_decision_hash"] == historical_decision_hash
    assert seen["expected_pipeline_generation"] == run.pipeline_generation
    assert seen["expected_run_version"] == expected_run_version
    assert response.json()["routing"]["decision_id"] == str(new_decision_id)
    assert response.json()["routing"]["decision_hash"] == new_decision_hash
    assert response.json()["resumed"] is False
    assert response.json()["resume"] is None

    async def stale_redecision(**_kwargs: Any) -> Any:
        raise production_api.ProductionRoutingRedecisionConflictError

    monkeypatch.setattr(production_api, "redecide_production_routing", stale_redecision)
    stale_response = await api.post(
        f"/api/subjects/{subject_id}/production/routing/redecide",
        json={
            "expected_routing_decision_id": str(historical_decision_id),
            "expected_decision_hash": historical_decision_hash,
            "expected_pipeline_generation": run.pipeline_generation,
            "expected_run_version": expected_run_version,
        },
    )
    assert stale_response.status_code == 409
    assert stale_response.json()["detail"]["code"] == "production_routing_redecision_stale"


@pytest.mark.asyncio
async def test_redecide_dispatch_failure_is_recoverable(
    api: AsyncClient,
    production_app: FastAPI,
    uow: _Uow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id, edition_id = uuid4(), uuid4()
    run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        status=ProductionRunStatus.NEEDS_REVIEW,
        current_stage=ProductionStage.RELEVANCE_PROJECTION,
    )
    run.error_code = "publication_routing_needs_review"
    historical_decision_id = uuid4()
    run.routing_decision_id = historical_decision_id
    await uow.production_runs.add(run)

    decision = SimpleNamespace(
        decision_id=uuid4(),
        production_run_id=run.id,
        pipeline_generation=run.pipeline_generation,
        decision_hash="b" * 64,
        status=RoutingStatus.DECIDED,
        publication_kind=PublicationKind.ARTICLE,
    )
    initial_version = run.version
    redecision_calls = 0

    async def redecide(**kwargs: Any) -> Any:
        nonlocal redecision_calls
        redecision_calls += 1
        if (
            kwargs["expected_routing_decision_id"] != historical_decision_id
            or kwargs["expected_run_version"] != initial_version
        ):
            raise production_api.ProductionRoutingRedecisionConflictError
        run.routing_decision_id = decision.decision_id
        run.version += 1
        uow.production_routing_decisions.items[decision.decision_id] = decision
        return decision

    async def routing_view(_uow: _Uow, current: ProductionRun) -> Any:
        return production_api.ProductionRoutingView(
            status="decided",
            decision_id=decision.decision_id,
            decision_hash=decision.decision_hash,
            pipeline_generation=current.pipeline_generation,
            run_version=current.version,
            publication_kind=PublicationKind.ARTICLE,
            reason_code=RoutingReasonCode.SUBJECT_IOC_CONFIRMED,
            policy_version="subject-publication-routing-v6-source-disposition-v1",
            confirmed_ioc_count=1,
            contextual_ioc_count=0,
            ambiguous_ioc_count=0,
            extraction_verification_state="verified",
        )

    monkeypatch.setattr(production_api, "redecide_production_routing", redecide)
    monkeypatch.setattr(production_api, "_production_routing_view", routing_view)
    production_app.state.job_dispatcher.fail_before_dispatch = True

    first = await api.post(
        f"/api/subjects/{subject_id}/production/routing/redecide",
        json={
            "expected_routing_decision_id": str(historical_decision_id),
            "expected_decision_hash": "a" * 64,
            "expected_pipeline_generation": run.pipeline_generation,
            "expected_run_version": initial_version,
        },
    )

    assert first.status_code == 200, first.text
    assert first.json()["resumed"] is True
    assert first.json()["resume"]["status"] == "dispatch_failed"
    assert uow.production_runs.items[run.id].status is ProductionRunStatus.RUNNING
    assert production_app.state.job_service.submitted[0]["idempotency_key"] == (
        f"production-routing-resume-{run.id}-{decision.decision_id}"
    )

    # Use the current routing fences returned by the failed attempt. The endpoint
    # reuses the committed route and route-specific job instead of recomputing it.
    route = first.json()["routing"]
    recovery_fences = {
        "expected_routing_decision_id": route["decision_id"],
        "expected_decision_hash": route["decision_hash"],
        "expected_pipeline_generation": route["pipeline_generation"],
        "expected_run_version": route["run_version"],
    }
    recovered = await api.post(
        f"/api/subjects/{subject_id}/production/routing/redecide",
        json=recovery_fences,
    )

    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["resume"]["status"] == "queued"
    assert redecision_calls == 1
    assert len(production_app.state.job_service.submitted) == 1
    assert len(production_app.state.job_dispatcher.dispatched) == 1


@pytest.mark.asyncio
async def test_redecide_recovery_double_call_does_not_dispatch_duplicate(
    api: AsyncClient,
    production_app: FastAPI,
    uow: _Uow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject_id, edition_id = uuid4(), uuid4()
    decision_id = uuid4()
    decision_hash = "c" * 64
    run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        status=ProductionRunStatus.RUNNING,
        current_stage=ProductionStage.RELEVANCE_PROJECTION,
    )
    run.routing_decision_id = decision_id
    await uow.production_runs.add(run)
    decision = SimpleNamespace(
        decision_id=decision_id,
        production_run_id=run.id,
        pipeline_generation=run.pipeline_generation,
        decision_hash=decision_hash,
        status=RoutingStatus.DECIDED,
        publication_kind=PublicationKind.ARTICLE,
    )
    uow.production_routing_decisions.items[decision_id] = decision

    async def stale_redecision(**_kwargs: Any) -> Any:
        raise production_api.ProductionRoutingRedecisionConflictError

    async def routing_view(_uow: _Uow, current: ProductionRun) -> Any:
        return production_api.ProductionRoutingView(
            status="decided",
            decision_id=decision_id,
            decision_hash=decision_hash,
            pipeline_generation=current.pipeline_generation,
            run_version=current.version,
            publication_kind=PublicationKind.ARTICLE,
            reason_code=RoutingReasonCode.SUBJECT_IOC_CONFIRMED,
            policy_version="subject-publication-routing-v6-source-disposition-v1",
            confirmed_ioc_count=1,
            contextual_ioc_count=0,
            ambiguous_ioc_count=0,
            extraction_verification_state="verified",
        )

    monkeypatch.setattr(production_api, "redecide_production_routing", stale_redecision)
    monkeypatch.setattr(production_api, "_production_routing_view", routing_view)
    payload = {
        "expected_routing_decision_id": str(decision_id),
        "expected_decision_hash": decision_hash,
        "expected_pipeline_generation": run.pipeline_generation,
        "expected_run_version": run.version,
    }
    url = f"/api/subjects/{subject_id}/production/routing/redecide"

    first = await api.post(url, json=payload)
    duplicate = await api.post(url, json=payload)

    assert first.status_code == 200, first.text
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "production_routing_redecision_stale"
    assert len(production_app.state.job_service.submitted) == 1
    assert len(production_app.state.job_dispatcher.dispatched) == 1


@pytest.mark.parametrize(
    ("reason_code", "acquisition_method", "collection_state", "error_code"),
    (
        (
            RoutingReasonCode.CRITICAL_SOURCE_INACCESSIBLE,
            None,
            CollectionState.BLOCKED,
            None,
        ),
        (
            RoutingReasonCode.CRITICAL_SOURCE_UNREADABLE,
            SourceAcquisitionMethod.DIRECT_HTTP,
            CollectionState.ARCHIVED,
            "extraction_source_text_unreadable",
        ),
        (
            RoutingReasonCode.CRITICAL_SOURCE_ALTERNATIVE_PROVENANCE,
            SourceAcquisitionMethod.WEB_ARCHIVE,
            CollectionState.ARCHIVED,
            None,
        ),
        (RoutingReasonCode.CRITICAL_SOURCE_MISSING, None, None, None),
    ),
)
async def test_needs_review_routing_projection_exposes_safe_source_diagnostics(
    api: AsyncClient,
    uow: _Uow,
    reason_code: RoutingReasonCode,
    acquisition_method: SourceAcquisitionMethod | None,
    collection_state: CollectionState | None,
    error_code: str | None,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Needs review", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    run = next(iter(uow.production_runs.items.values()))
    decision_id = uuid4()
    run.routing_decision_id = decision_id

    diagnostic_fields: dict[str, Any] = {}
    if reason_code is not RoutingReasonCode.CRITICAL_SOURCE_MISSING:
        diagnostic_fields = {
            "editorial_role": ProductionEditorialRole.PRIMARY,
            "acquisition_method": acquisition_method,
            "omission_collection_state": collection_state,
            "omission_error_code": error_code,
        }
    diagnostic = RoutingCriticalSourceDiagnosticV1(
        source_id="source-review",
        source_url="https://user:secret@source.example/report?token=secret#fragment",
        failure_code=reason_code.value,
        tier="core",
        criticality=ProductionSourceCriticality.CRITICAL,
        criticality_reason=ProductionSourceCriticalityReason.CORE_TIER.value,
        policy_version=PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
        **diagnostic_fields,
    )
    uow.production_routing_decisions.items[decision_id] = SimpleNamespace(
        status=RoutingStatus.NEEDS_REVIEW,
        publication_kind=None,
        reason_code=reason_code,
        policy_version="subject-publication-routing-test-v1",
        confirmed_ioc_count=0,
        contextual_ioc_count=0,
        ambiguous_ioc_count=0,
        critical_source_diagnostics=(diagnostic,),
    )

    response = await api.get(f"/api/production/runs/{run.id}")

    assert response.status_code == 200, response.text
    routing = response.json()["routing"]
    assert routing["status"] == "needs_review"
    assert routing["reason_code"] == reason_code.value
    assert routing["policy_version"] == "subject-publication-routing-test-v1"
    assert routing["sources"] == [
        {
            "source_id": "source-review",
            "source_url": "https://source.example/report",
            "failure_code": reason_code.value,
            "tier": "core",
            "criticality": "critical",
            "criticality_reason": "core_tier",
            "policy_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
            "editorial_role": (
                None
                if reason_code is RoutingReasonCode.CRITICAL_SOURCE_MISSING
                else ProductionEditorialRole.PRIMARY.value
            ),
            "acquisition_method": acquisition_method.value if acquisition_method else None,
            "collection_state": collection_state.value if collection_state else None,
            "error_code": error_code,
            "repair_key": None,
            "observed_artifact_id": None,
            "observed_pipeline_generation": None,
            "expected_effective_decision_id": None,
            "repair_decision_id": None,
            "repair_decision_actor_id": None,
            "repair_decision_reason": None,
            "waiver_unavailable_reason": (
                RoutingWaiverUnavailableReason.NO_CURRENT_REPAIR_ISSUE.value
            ),
            "remaining_control_code": RoutingRemainingControlCode.HUMAN_REVIEW_REQUIRED.value,
            "human_waiver_path": RoutingHumanWaiverPath.NOT_CONSUMED_BY_ROUTING.value,
        }
    ]
    assert "secret" not in json.dumps(routing)


async def test_subject_status_exposes_extraction_rejections_with_a_200_entry_limit(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text

    run = uow.production_runs.items[next(iter(uow.production_runs.items))]
    rejections: list[dict[str, Any]] = [
        {
            "source_id": "S3",
            "source_url": "https://example.test/source-3",
            "batch_id": "B1",
            "model_run_id": "model-1",
            "proposal_index": index + 1,
            "proposal_kind": "artifact",
            "artifact_type": "domain",
            "reason_code": "source_evidence_missing",
            "value": f"lost-{index}.example",
            "value_hash": "a" * 64,
        }
        for index in range(201)
    ]
    rejections[0]["proposal_kind"] = "rule"
    rejections[0]["artifact_type"] = "yara"
    rejections[0]["reason_code"] = "source_rule_evidence_missing"
    rejections[0]["value"] = "rule Lost { condition: true }"
    await uow.production_artifacts.append(
        ProductionArtifact(
            production_run_id=run.id,
            subject_id=subject_id,
            stage=ProductionArtifactStage.EXTRACTION,
            version=1,
            input_hash="b" * 64,
            metadata={
                "deterministic_verification": {
                    "q2_rejected_rules": [rejections[0]],
                    "q2_rejected_rule_count": 1,
                    "q2_rejected_artifact_count": 200,
                    "q2_source_evidence_rejections": rejections,
                }
            },
        )
    )

    response = await api.get(f"/api/subjects/{subject_id}/production")

    assert response.status_code == 200, response.text
    extraction_rejections = response.json()["extraction_rejections"]
    assert extraction_rejections["q2_rejected_rule_count"] == 1
    assert extraction_rejections["q2_rejected_artifact_count"] == 200
    assert extraction_rejections["q2_rejected_rules"][0]["value"] == (
        "rule Lost { condition: true }"
    )
    assert len(extraction_rejections["q2_source_evidence_rejections"]) == 200
    assert extraction_rejections["q2_source_evidence_rejections"][0]["value"] == (
        "rule Lost { condition: true }"
    )


async def test_batch_status_read_model_returns_set_based_rows_and_snapshot_titles(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subjects = [uuid4() for _ in range(3)]
    for name, subject_id in zip(("A", "B", "C"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    uow.subjects.items[subjects[2]].title = "Canonical subject title C"

    started = await _start_batch(api, edition_id, subjects)
    assert started.status_code == 200, started.text
    uow.batch_status_read_model.calls = 0
    batch_items = uow.edition_production_batch_items.items
    first_run = uow.production_runs.items[batch_items[0].production_run_id]
    first_run.pipeline_generation = 3
    uow.batch_status_read_model.snapshots[first_run.id] = SimpleNamespace(
        subject_title="Snapshot title"
    )

    response = await api.get(f"/api/editions/{edition_id}/production")

    assert response.status_code == 200, response.text
    details = response.json()["active_batch"]["item_details"]
    assert [detail["position"] for detail in details] == [1, 2, 3]
    assert details[0]["title"] == "Snapshot title"
    assert details[2]["title"] == "Canonical subject title C"
    assert details[0]["pipeline_generation"] == 3
    assert uow.batch_status_read_model.calls == 1


async def test_subject_status_uses_current_subject_title(api: AsyncClient, uow: _Uow) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Canonical subject title", subject_id)
    uow.subjects.items[subject_id].title = "Canonical subject title"
    run = _terminal_run(edition_id, subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    await uow.production_runs.add(run)
    await uow.production_input_snapshots.add(
        SimpleNamespace(
            production_run_id=run.id,
            subject_title="Frozen snapshot title",
            research_date=None,
        )
    )

    response = await api.get(f"/api/subjects/{subject_id}/production")

    assert response.status_code == 200, response.text
    assert response.json()["title"] == "Canonical subject title"


async def test_start_edition_rejects_unselected_subject(api: AsyncClient, uow: _Uow) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "A", subject_id)

    unknown = uuid4()
    response = await _start_batch(api, edition_id, [unknown])

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "production_subject_not_found",
        "subject_ids": [str(unknown)],
    }
    assert not uow.edition_production_batches.items


async def test_batch_creates_exactly_one_run_per_subject(api: AsyncClient, uow: _Uow) -> None:
    """create_batch already builds every run; the endpoint must not add another."""
    edition_id = uuid4()
    subjects = [uuid4() for _ in range(3)]
    for name, subject_id in zip(("A", "B", "C"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)

    response = await _start_batch(api, edition_id, subjects)

    assert response.status_code == 200, response.text
    assert len(uow.production_runs.items) == 3

    # Every batch item must point at a run that actually exists.
    linked = {item.production_run_id for item in uow.edition_production_batch_items.items}
    assert linked == set(uow.production_runs.items)

    running = [
        run
        for run in uow.production_runs.items.values()
        if run.status is ProductionRunStatus.RUNNING
    ]
    assert len(running) == 1


async def test_second_start_while_running_does_not_reprompt(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    """A duplicate POST must not start the run again nor submit a second job."""
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)

    first = await _start_batch(api, edition_id, [subject_id])
    assert first.status_code == 200, first.text

    jobs = production_app.state.job_service
    submitted_after_first = len(jobs.submitted)

    second = await _start_batch(api, edition_id, [subject_id])

    assert second.status_code == 200, second.text
    assert second.json()["batch_id"] == first.json()["batch_id"]
    assert len(jobs.submitted) == submitted_after_first
    assert len(uow.production_runs.items) == 1


def _terminal_run(
    edition_id: UUID,
    subject_id: UUID,
    *,
    status: ProductionRunStatus,
    run_number: int = 1,
) -> ProductionRun:
    run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        run_number=run_number,
    )
    run.start_running()
    if status is ProductionRunStatus.FAILED:
        run.mark_failed(code="model_gateway_error", message="Model run needs reconciliation")
    elif status is ProductionRunStatus.NEEDS_REVIEW:
        run.mark_needs_review(code="no_model_response", message="No response from model")
    else:  # pragma: no cover - guard against a bad call in a future edit
        raise AssertionError(f"Unsupported terminal status for this helper: {status}")
    return run


@pytest.mark.parametrize("status", (ProductionRunStatus.FAILED, ProductionRunStatus.NEEDS_REVIEW))
async def test_start_production_after_failure_creates_a_new_run(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    status: ProductionRunStatus,
) -> None:
    """P23.6 part F: POST /subjects/{id}/production is the retry path for a
    FAILED or NEEDS_REVIEW run -- it must create a brand-new run (new run_id,
    new run_number, its own idempotency keys/conversations) rather than
    reanimate the terminal one, and dispatch a real SOURCES job."""
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    previous = _terminal_run(edition_id, subject_id, status=status)
    await uow.production_runs.add(previous)

    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["batch_id"]
    new_run = next(run for run in uow.production_runs.items.values() if run.id != previous.id)
    assert new_run.status is ProductionRunStatus.RUNNING
    assert new_run.current_stage is ProductionStage.SOURCES

    # The old run is untouched, immutable history.
    assert uow.production_runs.items[previous.id].status is status
    assert uow.production_runs.items[previous.id].id == previous.id

    assert new_run.run_number == previous.run_number + 1
    assert new_run.status is ProductionRunStatus.RUNNING
    assert new_run.current_stage is ProductionStage.SOURCES

    jobs = production_app.state.job_service
    sources_jobs = [job for job in jobs.submitted if job["kind"] == "production.subject.sources"]
    assert len(sources_jobs) == 1
    assert sources_jobs[0]["idempotency_key"] == f"production-sources-{new_run.id}-g0"

    dispatcher = production_app.state.job_dispatcher
    assert len(dispatcher.dispatched) == 1


def _ready_run(edition_id: UUID, subject_id: UUID, *, run_number: int = 1) -> ProductionRun:
    run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        run_number=run_number,
    )
    run.start_running()
    run.mark_ready()
    return run


def _artifact(run: ProductionRun, stage: ProductionArtifactStage) -> ProductionArtifact:
    return ProductionArtifact(
        production_run_id=run.id,
        subject_id=run.subject_id,
        stage=stage,
        version=1,
        input_hash="a" * 64,
    )


def _state_payload(
    subject_id: UUID | None = None,
    *,
    production_input_hash: str = "a" * 64,
    subject_title: str = "TAG-182",
    research_date: date = date(2026, 8, 26),
    discovery_snapshot_id: UUID | None = None,
    discovery_snapshot_version: int = 1,
) -> dict[str, Any]:
    subject_id = subject_id or uuid4()
    canonical = canonical_production_state_artifacts(subject_id, production_input_hash)
    payload: dict[str, Any] = {
        "format": "autowork.production-state",
        "schema_version": 5,
        "exported_at": "2026-08-26T15:00:00Z",
        "origin": {
            "subject_title": subject_title,
            "subject_id": str(subject_id),
            "production_run_id": str(uuid4()),
            "research_date": research_date.isoformat(),
            "discovery_snapshot_id": str(discovery_snapshot_id or uuid4()),
            "discovery_snapshot_version": discovery_snapshot_version,
        },
        "artifacts": {
            "references": {
                "input_hash": "c" * 64,
                "canonical_content": canonical["references"],
            },
            "extraction": {
                "input_hash": "d" * 64,
                "canonical_content": canonical["extraction"],
            },
            "synthesis": {"input_hash": "e" * 64, "canonical_content": canonical["synthesis"]},
            "editorial_enrichment": {
                "input_hash": "f" * 64,
                "canonical_content": canonical["editorial_enrichment"],
            },
        },
        "content_sha256": "0" * 64,
    }
    snapshot = ProductionStateSnapshotV5.model_validate(payload)
    payload["content_sha256"] = compute_production_state_checksum(snapshot)
    return payload


async def _seed_exportable_run(
    uow: _Uow, store: _ArtifactStore, edition_id: UUID, subject_id: UUID
) -> ProductionRun:
    run = _terminal_run(edition_id, subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    run.current_stage = ProductionStage.ASSEMBLY
    await uow.production_runs.add(run)
    input_snapshot = await capture_production_input_snapshot(
        uow,
        production_run_id=run.id,
        subject_id=subject_id,
        edition_id=edition_id,
        research_date=date(2026, 8, 26),
        captured_at=run.created_at,
    )
    await uow.production_input_snapshots.add(input_snapshot)
    payload = _state_payload(
        subject_id,
        production_input_hash=input_snapshot.input_hash,
        subject_title=input_snapshot.subject_title,
        research_date=input_snapshot.research_date,
        discovery_snapshot_id=input_snapshot.discovery_snapshot_id,
        discovery_snapshot_version=input_snapshot.discovery_snapshot_version,
    )
    artifacts = payload["artifacts"]
    assert isinstance(artifacts, dict)
    for stage_name, stage in (
        ("references", ProductionArtifactStage.REFERENCES),
        ("extraction", ProductionArtifactStage.EXTRACTION),
        ("synthesis", ProductionArtifactStage.SYNTHESIS),
        ("editorial_enrichment", ProductionArtifactStage.EDITORIAL_ENRICHMENT),
    ):
        stage_payload = artifacts[stage_name]
        assert isinstance(stage_payload, dict)
        raw = (
            "SECRET_RAW_MODEL_OUTPUT_SENTINEL"
            if stage is ProductionArtifactStage.EXTRACTION
            else None
        )
        raw_blob, canonical_blob_id, _ = await store.store_stage_payloads(
            raw=raw,
            canonical=stage_payload["canonical_content"],
        )
        await uow.production_artifacts.append(
            ProductionArtifact(
                production_run_id=run.id,
                subject_id=subject_id,
                stage=stage,
                version=1,
                input_hash=stage_payload["input_hash"],
                status=ProductionArtifactStatus.VERIFIED,
                canonical_blob_id=canonical_blob_id,
                raw_blob_id=raw_blob,
            )
        )
    return run


async def test_imported_v5_state_is_directly_assemblable(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    uow.subjects.items[subject_id].title = "Canonical export title"
    store = production_app.state.production_artifact_store
    run = await _seed_exportable_run(uow, store, edition_id, subject_id)

    exported = await api.get(f"/api/subjects/{subject_id}/production/state/export")
    assert exported.status_code == 200, exported.text
    snapshot = exported.json()
    assert snapshot["format"] == "autowork.production-state"
    assert snapshot["schema_version"] == 5
    assert snapshot["origin"]["subject_title"] == "Canonical export title"
    input_snapshot = uow.production_input_snapshots.items[run.id]
    assert snapshot["origin"]["subject_id"] == str(subject_id)
    assert snapshot["origin"]["production_run_id"] == str(run.id)
    assert snapshot["origin"]["discovery_snapshot_id"] == str(input_snapshot.discovery_snapshot_id)
    assert (
        snapshot["origin"]["discovery_snapshot_version"]
        == input_snapshot.discovery_snapshot_version
    )
    # A run with no repair projection exports an explicitly empty audit block.
    assert snapshot["repair"] is None
    assert snapshot["content_sha256"]
    assert snapshot["artifacts"]["references"]["canonical_content"]["schema_version"] == 1
    assert (
        snapshot["artifacts"]["extraction"]["canonical_content"]["sources"][0]["facts"][0]["value"]
        == "ExampleRAT"
    )
    assert snapshot["artifacts"]["synthesis"]["canonical_content"]["title"] == "Example report"
    assert "canonical_content" in snapshot["artifacts"]["editorial_enrichment"]
    submitted = len(production_app.state.job_service.submitted)
    imported = await api.post(f"/api/subjects/{subject_id}/production/state/import", json=snapshot)
    assert imported.status_code == 200, imported.text
    assert imported.json()["status"] == "needs_review"
    assert imported.json()["current_stage"] == "assembly"
    assert imported.json()["imported_stages"] == [
        "references",
        "extraction",
        "synthesis",
        "editorial_enrichment",
    ]
    assert len(production_app.state.job_service.submitted) == submitted
    assert not uow.analyst_investigations.items
    assert not uow.analyst_input_packs.items

    production = await api.get(f"/api/subjects/{subject_id}/production")
    assert production.json()["status"] == "needs_review"
    assert production.json()["current_stage"] == "assembly"
    assert production.json()["stages"]["references"]["status"] == "succeeded"
    assert production.json()["stages"]["extraction"]["status"] == "succeeded"
    # The relevance projection is rebuilt deterministically on import.
    assert production.json()["stages"]["relevance_projection"]["status"] == "succeeded"
    assert production.json()["stages"]["synthesis"]["status"] == "succeeded"
    assert production.json()["stages"]["editorial_enrichment"]["status"] == "succeeded"
    assert production.json()["stages"]["assembly"]["status"] == "needs_review"
    imported_artifacts: dict[str, dict[str, Any]] = {}
    for stage in ("references", "extraction", "synthesis", "editorial_enrichment"):
        artifact = await api.get(f"/api/subjects/{subject_id}/production/artifacts/{stage}")
        assert artifact.status_code == 200, f"{stage}: {artifact.text}"
        assert artifact.json()["stage"] == stage
        assert artifact.json()["status"] == "verified"
        imported_artifacts[stage] = artifact.json()
    assert (
        imported_artifacts["references"]["canonical_content"]
        == snapshot["artifacts"]["references"]["canonical_content"]
    )
    assert (
        imported_artifacts["extraction"]["canonical_content"]
        == snapshot["artifacts"]["extraction"]["canonical_content"]
    )
    assert (
        imported_artifacts["synthesis"]["canonical_content"]
        == snapshot["artifacts"]["synthesis"]["canonical_content"]
    )
    assert (
        imported_artifacts["editorial_enrichment"]["canonical_content"]
        == snapshot["artifacts"]["editorial_enrichment"]["canonical_content"]
    )
    assert run.id != UUID(imported.json()["run_id"])

    imported_run = await uow.production_runs.get_current_for_subject(subject_id)
    assert imported_run is not None
    assert imported_run.edition_id == edition_id
    imported_enrichment = await uow.production_artifacts.get_current(
        imported_run.id, ProductionArtifactStage.EDITORIAL_ENRICHMENT.value
    )
    assert imported_enrichment is not None
    assert imported_enrichment.status is ProductionArtifactStatus.VERIFIED
    assert imported_enrichment.canonical_blob_id is not None
    assert (
        await store.read_json(imported_enrichment.canonical_blob_id)
        == snapshot["artifacts"]["editorial_enrichment"]["canonical_content"]
    )
    extraction_artifact = await uow.production_artifacts.get_current(imported_run.id, "extraction")
    assert extraction_artifact is not None and extraction_artifact.canonical_blob_id is not None
    restored = await store.read_json(extraction_artifact.canonical_blob_id)
    assert restored == snapshot["artifacts"]["extraction"]["canonical_content"]

    assembly_retry = await api.post(
        f"/api/subjects/{subject_id}/production/retry", json={"stage": "assembly"}
    )
    assert assembly_retry.status_code == 200, assembly_retry.text
    assert assembly_retry.json()["requested_stage"] == "assembly"
    assert production_app.state.job_service.submitted[-1]["kind"] == "production.subject.assemble"


async def test_production_state_import_has_no_generation_side_effects(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Subject", subject_id)
    await _seed_exportable_run(
        uow, production_app.state.production_artifact_store, edition_id, subject_id
    )
    snapshot = (await api.get(f"/api/subjects/{subject_id}/production/state/export")).json()
    jobs = production_app.state.job_service
    before_jobs = len(jobs.submitted)
    before_runs = len(uow.production_runs.items)
    response = await api.post(f"/api/subjects/{subject_id}/production/state/import", json=snapshot)
    assert response.status_code == 200
    assert len(jobs.submitted) == before_jobs
    assert len(uow.production_runs.items) == before_runs + 1


async def test_production_state_export_import_export_preserves_business_content(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Subject", subject_id)
    await _seed_exportable_run(
        uow, production_app.state.production_artifact_store, edition_id, subject_id
    )
    first = (await api.get(f"/api/subjects/{subject_id}/production/state/export")).json()
    assert (
        await api.post(f"/api/subjects/{subject_id}/production/state/import", json=first)
    ).status_code == 200
    second = (await api.get(f"/api/subjects/{subject_id}/production/state/export")).json()
    for stage, field in (
        ("references", "canonical_content"),
        ("extraction", "canonical_content"),
        ("synthesis", "canonical_content"),
        ("editorial_enrichment", "canonical_content"),
    ):
        assert second["artifacts"][stage][field] == first["artifacts"][stage][field]


async def test_production_state_import_keeps_history_and_previous_artifacts(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Subject", subject_id)
    original = await _seed_exportable_run(
        uow, production_app.state.production_artifact_store, edition_id, subject_id
    )
    snapshot = (await api.get(f"/api/subjects/{subject_id}/production/state/export")).json()
    imported_ids: list[UUID] = []
    for _ in range(2):
        response = await api.post(
            f"/api/subjects/{subject_id}/production/state/import", json=snapshot
        )
        assert response.status_code == 200
        imported_ids.append(UUID(response.json()["run_id"]))
    assert len(uow.production_runs.items) == 3
    assert (
        await uow.production_runs.get_current_for_subject(subject_id)
        == uow.production_runs.items[imported_ids[-1]]
    )
    for run_id in imported_ids:
        artifacts = await uow.production_artifacts.list_for_run(run_id)
        # Four imported artifacts plus the deterministically rebuilt projection.
        assert len(artifacts) == 5
        assert all(artifact.status is ProductionArtifactStatus.VERIFIED for artifact in artifacts)
    original_artifacts = await uow.production_artifacts.list_for_run(original.id)
    assert all(
        artifact.status is not ProductionArtifactStatus.STALE for artifact in original_artifacts
    )


async def test_production_state_export_excludes_foreign_ids_and_raw_output(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Subject", subject_id)
    run = await _seed_exportable_run(
        uow, production_app.state.production_artifact_store, edition_id, subject_id
    )
    extraction = next(
        a
        for a in uow.production_artifacts.items
        if a.production_run_id == run.id and a.stage is ProductionArtifactStage.EXTRACTION
    )
    extraction.metadata["model_run_ids"] = [str(uuid4())]
    snapshot = (await api.get(f"/api/subjects/{subject_id}/production/state/export")).json()
    serialized = json.dumps(snapshot)
    # The run id is part of the V4 provenance block; artifact and blob ids
    # are internals that must never cross the export boundary.
    assert snapshot["origin"]["production_run_id"] == str(run.id)
    forbidden = [str(a.id) for a in uow.production_artifacts.items if a.production_run_id == run.id]
    forbidden.extend(
        str(value) for value in (extraction.canonical_blob_id, extraction.rendered_blob_id)
    )
    assert all(value not in serialized for value in forbidden if value != "None")
    assert "SECRET_RAW_MODEL_OUTPUT_SENTINEL" not in serialized
    assert "model_run_ids" not in serialized


@pytest.mark.parametrize(
    ("payload_change", "code"),
    [
        ({"content_sha256": "d" * 64}, "production_state_checksum_mismatch"),
        ({"schema_version": 2}, "production_state_version_unsupported"),
    ],
)
async def test_production_state_import_maps_validation_errors(
    api: AsyncClient, uow: _Uow, payload_change: dict[str, Any], code: str
) -> None:
    subject_id, edition_id = uuid4(), uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    payload = _state_payload()
    payload.update(payload_change)
    response = await api.post(f"/api/subjects/{subject_id}/production/state/import", json=payload)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == code


@pytest.mark.parametrize(
    ("initial_status", "stage", "expected_stale"),
    (
        (
            ProductionRunStatus.READY,
            ProductionStage.SOURCES,
            [
                "references",
                "extraction",
                "relevance_projection",
                "synthesis",
                "editorial_enrichment",
                "publication",
            ],
        ),
        (
            ProductionRunStatus.READY,
            ProductionStage.REFERENCES,
            [
                "references",
                "extraction",
                "relevance_projection",
                "synthesis",
                "editorial_enrichment",
                "publication",
            ],
        ),
        (
            ProductionRunStatus.READY,
            ProductionStage.EXTRACTION,
            [
                "extraction",
                "relevance_projection",
                "synthesis",
                "editorial_enrichment",
                "publication",
            ],
        ),
        (
            ProductionRunStatus.READY,
            ProductionStage.SYNTHESIS,
            ["synthesis", "editorial_enrichment", "publication"],
        ),
        (
            ProductionRunStatus.READY,
            ProductionStage.EDITORIAL_ENRICHMENT,
            ["editorial_enrichment", "publication"],
        ),
        (ProductionRunStatus.READY, ProductionStage.ASSEMBLY, ["publication"]),
        (
            ProductionRunStatus.FAILED,
            ProductionStage.EXTRACTION,
            [
                "extraction",
                "relevance_projection",
                "synthesis",
                "editorial_enrichment",
                "publication",
            ],
        ),
        (
            ProductionRunStatus.NEEDS_REVIEW,
            ProductionStage.EXTRACTION,
            [
                "extraction",
                "relevance_projection",
                "synthesis",
                "editorial_enrichment",
                "publication",
            ],
        ),
    ),
)
async def test_retry_stage_reuses_run_and_stales_selected_stage_and_downstream(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    initial_status: ProductionRunStatus,
    stage: ProductionStage,
    expected_stale: list[str],
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = ProductionRun(subject_id=subject_id, edition_id=edition_id)
    run.start_running()
    run.current_stage = ProductionStage.ASSEMBLY
    if initial_status is ProductionRunStatus.READY:
        run.mark_ready()
    elif initial_status is ProductionRunStatus.FAILED:
        run.mark_failed(code="extraction_failed", message="failed")
    else:
        run.mark_needs_review(code="extraction_review", message="review")
    await uow.production_runs.add(run)
    (await uow.editions.get(edition_id)).state = EditionStatus.OPEN
    for artifact_stage in ProductionArtifactStage:
        await uow.production_artifacts.append(_artifact(run, artifact_stage))

    response = await api.post(
        f"/api/subjects/{subject_id}/production/retry", json={"stage": stage.value}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run_id"] == str(run.id)
    assert body["pipeline_generation"] == 1
    persisted = uow.production_runs.items[run.id]
    assert persisted.current_stage is stage
    assert persisted.status is ProductionRunStatus.RUNNING
    assert body["staled_artifacts"] == expected_stale
    stale = {
        item.stage.value
        for item in uow.production_artifacts.items
        if item.status is ProductionArtifactStatus.STALE
    }
    assert stale == set(expected_stale)
    assert all(
        item.status is ProductionArtifactStatus.VERIFIED
        for item in uow.production_artifacts.items
        if item.stage.value not in expected_stale
    )
    job = production_app.state.job_service.submitted[-1]
    expected_kind = (
        "production.subject.assemble"
        if stage is ProductionStage.ASSEMBLY
        else f"production.subject.{stage.value}"
    )
    assert job["kind"] == expected_kind
    assert job["idempotency_key"] == f"production-{stage.value}-{run.id}-g1"
    assert job["max_attempts"] == 3


@pytest.mark.parametrize("status", (ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING))
async def test_retry_stage_rejects_queued_or_running_run(
    api: AsyncClient, uow: _Uow, status: ProductionRunStatus
) -> None:
    run = ProductionRun(subject_id=uuid4(), edition_id=uuid4())
    if status is ProductionRunStatus.RUNNING:
        run.start_running()
    await uow.production_runs.add(run)
    (await uow.editions.get(run.edition_id)).state = EditionStatus.OPEN

    response = await api.post(
        f"/api/subjects/{run.subject_id}/production/retry", json={"stage": "extraction"}
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "retry_not_allowed_while_running"


async def test_publication_artifact_by_run_does_not_follow_subject_current_run(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    subject_id = uuid4()
    first = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.FAILED)
    second = _terminal_run(
        first.edition_id, subject_id, status=ProductionRunStatus.FAILED, run_number=2
    )
    await uow.production_runs.add(first)
    await uow.production_runs.add(second)
    first_artifact = _artifact(first, ProductionArtifactStage.PUBLICATION)
    second_artifact = _artifact(second, ProductionArtifactStage.PUBLICATION)
    await uow.production_artifacts.append(first_artifact)
    await uow.production_artifacts.append(second_artifact)

    by_run = await api.get(f"/api/production/runs/{first.id}/artifacts/publication")
    by_subject = await api.get(f"/api/subjects/{subject_id}/production/artifacts/publication")

    assert by_run.status_code == 200, by_run.text
    assert by_subject.status_code == 200, by_subject.text
    assert by_run.json()["artifact_id"] == str(first_artifact.id)
    assert by_subject.json()["artifact_id"] == str(second_artifact.id)


async def test_publication_artifact_version_by_id_reads_prior_base_in_current_run(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.FAILED)
    await uow.production_runs.add(run)
    base = _artifact(run, ProductionArtifactStage.PUBLICATION)
    base.version = 8
    base.canonical_blob_id = uuid4()
    canonical = {"schema_version": "5", "subject_id": str(subject_id)}
    canonical_bytes = json.dumps(
        canonical,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    production_app.state.production_artifact_store.payloads[base.canonical_blob_id] = canonical
    current = _artifact(run, ProductionArtifactStage.PUBLICATION)
    current.version = 9
    current.metadata["previous_publication_artifact_id"] = str(base.id)
    await uow.production_artifacts.append(base)
    await uow.production_artifacts.append(current)

    response = await api.get(
        f"/api/subjects/{subject_id}/production/artifacts/publication/{base.id}"
    )

    assert response.status_code == 200, response.text
    assert response.json()["artifact_id"] == str(base.id)
    assert response.json()["version"] == 8
    assert response.json()["input_hash"] == base.input_hash
    assert response.json()["canonical_content"] == canonical
    assert response.json()["canonical_sha256"] == hashlib.sha256(canonical_bytes).hexdigest()


async def test_publication_artifact_version_marks_only_noncurrent_v8_as_historical(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    from tests.test_publication_kind_resolution import _brief_v8_payload

    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.FAILED)
    await uow.production_runs.add(run)
    payload = _brief_v8_payload()
    store = production_app.state.production_artifact_store
    historical_blob_id, _ = await store.put_canonical_json(
        payload, bucket="production-artifacts-canonical"
    )
    current_blob_id, _ = await store.put_canonical_json(
        payload, bucket="production-artifacts-canonical"
    )
    historical = _artifact(run, ProductionArtifactStage.PUBLICATION)
    historical.version = 8
    historical.canonical_blob_id = historical_blob_id
    current = _artifact(run, ProductionArtifactStage.PUBLICATION)
    current.version = 9
    current.canonical_blob_id = current_blob_id
    await uow.production_artifacts.append(historical)
    await uow.production_artifacts.append(current)

    historical_response = await api.get(
        f"/api/subjects/{subject_id}/production/artifacts/publication/{historical.id}"
    )
    current_response = await api.get(
        f"/api/subjects/{subject_id}/production/artifacts/publication/{current.id}"
    )

    assert historical_response.status_code == 200, historical_response.text
    assert historical_response.json()["read_only_reason"] == "historical_version"
    assert "capabilities" not in historical_response.json()
    assert "allowed_operations" not in historical_response.json()
    assert current_response.status_code == 200, current_response.text
    assert current_response.json()["read_only_reason"] is None


async def test_publication_artifact_response_has_no_rendered_content(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.FAILED)
    await uow.production_runs.add(run)
    artifact = _artifact(run, ProductionArtifactStage.PUBLICATION)
    await uow.production_artifacts.append(artifact)

    response = await api.get(f"/api/production/runs/{run.id}/artifacts/publication")

    assert response.status_code == 200, response.text
    assert "rendered_content" not in response.json()


async def test_legacy_publication_artifact_api_returns_typed_conflict_for_v6(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    from cti_app.application.publication_augmentation import augment_publication_with_opinion
    from cti_app.domain.publication_document import serialize_publication_document
    from tests.test_publication_document_v6 import _approved_opinion, _base_v5

    run = _terminal_run(uuid4(), uuid4(), status=ProductionRunStatus.FAILED)
    await uow.production_runs.add(run)
    artifact = _artifact(run, ProductionArtifactStage.PUBLICATION)
    base = _base_v5()
    opinion, context = _approved_opinion(base)
    v6 = augment_publication_with_opinion(base, opinion, context)
    artifact.canonical_blob_id = uuid4()
    production_app.state.production_artifact_store.payloads[artifact.canonical_blob_id] = (
        serialize_publication_document(v6)
    )
    await uow.production_artifacts.append(artifact)

    response = await api.get(f"/api/production/runs/{run.id}/artifacts/publication")

    # A V6 wrapper stays readable: its V5 base is the canonical content and the approved
    # opinion is exposed additively (the composition console depends on this endpoint).
    assert response.status_code == 200
    body = response.json()
    assert body["document_version"] == "6"
    assert body["canonical_content"]["schema_version"] == "5"
    assert body["analyst_opinion"] is not None
    assert body["analyst_opinion"]["blocks"]
    assert body["artifact_id"] == str(artifact.id)


async def test_legacy_synthesis_artifact_keeps_rendered_content(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.FAILED)
    await uow.production_runs.add(run)
    artifact = _artifact(run, ProductionArtifactStage.SYNTHESIS)
    rendered_blob_id = uuid4()
    artifact.rendered_blob_id = rendered_blob_id
    store = production_app.state.production_artifact_store
    store.payloads[rendered_blob_id] = "legacy synthesis text"
    await uow.production_artifacts.append(artifact)

    response = await api.get(f"/api/subjects/{subject_id}/production/artifacts/synthesis")

    assert response.status_code == 200, response.text
    assert response.json()["rendered_content"] == "legacy synthesis text"


async def test_synthesis_artifact_exposes_server_derived_revision_targets(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.FAILED)
    await uow.production_runs.add(run)
    artifact = _artifact(run, ProductionArtifactStage.SYNTHESIS)
    canonical_blob_id = uuid4()
    artifact.canonical_blob_id = canonical_blob_id
    production_app.state.production_artifact_store.payloads[canonical_blob_id] = {
        "title": "Titre initial",
        "lead": [{"text": "Ouverture", "evidence_refs": []}],
        "sections": [
            {
                "heading": "Contexte",
                "paragraphs": [{"text": "Premier fait", "evidence_refs": []}],
            }
        ],
    }
    await uow.production_artifacts.append(artifact)

    response = await api.get(f"/api/subjects/{subject_id}/production/artifacts/synthesis")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["production_run_id"] == str(run.id)
    title_target = next(item for item in payload["revision_targets"] if item["label"] == "Titre")
    assert title_target["operations"] == ["rewrite_title"]
    paragraph = next(
        item
        for item in payload["revision_targets"]
        if item["label"].startswith("Paragraphe · Contexte")
    )
    assert len(paragraph["target"]["stable_ids"][0]) == 64


async def test_synthesis_revision_preview_route_calls_preview_without_revising(
    api: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.application.production_synthesis_revision import (
        TargetedSynthesisRevisionPreview,
    )
    from cti_app.domain.production_editorial_revision import (
        TargetedEditorialRevisionOperation,
        TargetedEditorialRevisionTargetKind,
    )

    subject_id = uuid4()
    base_artifact_id = uuid4()
    calls: list[str] = []
    preview = TargetedSynthesisRevisionPreview(
        base_artifact_id=base_artifact_id,
        base_version=1,
        base_input_hash="a" * 64,
        base_canonical_sha256="b" * 64,
        target_path="synthesis.title",
        stages_preserved=("references", "extraction"),
        stages_invalidated=("publication",),
        stages_conditionally_rebased=("editorial_enrichment",),
        source_extension=False,
        expected_model_calls=1,
        enrichment_rebase="revalidate_anchors_and_evidence; adopt if valid, otherwise stale",
    )

    class PreviewOnlyRevisionService:
        async def preview(self, _request: Any) -> TargetedSynthesisRevisionPreview:
            calls.append("preview")
            return preview

        async def revise(self, _request: Any) -> None:
            calls.append("revise")
            raise AssertionError("The preview route must not call revise")

    service = PreviewOnlyRevisionService()
    monkeypatch.setattr(
        production_api,
        "_production_synthesis_revision_service",
        lambda _request: service,
    )

    response = await api.post(
        f"/api/subjects/{subject_id}/production/artifacts/synthesis/revisions/preview",
        json={
            "base_artifact_id": str(base_artifact_id),
            "base_version": 1,
            "base_input_hash": "a" * 64,
            "base_canonical_sha256": "b" * 64,
            "target": {"kind": TargetedEditorialRevisionTargetKind.TITLE.value},
            "operation": TargetedEditorialRevisionOperation.REWRITE_TITLE.value,
            "instruction": "Correct the synthetic title.",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["base_artifact_id"] == str(base_artifact_id)
    assert response.json()["expected_model_calls"] == 1
    assert calls == ["preview"]


async def test_retry_by_run_changes_only_the_requested_run(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    subject_id = uuid4()
    first = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.FAILED)
    second = _terminal_run(
        first.edition_id, subject_id, status=ProductionRunStatus.FAILED, run_number=2
    )
    await uow.production_runs.add(first)
    await uow.production_runs.add(second)
    (await uow.editions.get(first.edition_id)).state = EditionStatus.OPEN
    await uow.production_artifacts.append(_artifact(first, ProductionArtifactStage.REFERENCES))

    response = await api.post(
        f"/api/production/runs/{first.id}/retry", json={"stage": "references"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["run_id"] == str(first.id)
    assert uow.production_runs.items[first.id].pipeline_generation == 1
    assert uow.production_runs.items[second.id].pipeline_generation == 0
    assert production_app.state.job_service.submitted[-1]["input_parameters"]["run_id"] == str(
        first.id
    )


async def test_a_refused_retry_names_the_stage_that_would_run(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    """The 409 must carry an instruction, not just a machine code.

    An upstream repair stales SYNTHESIS and PUBLICATION, so ASSEMBLY -- the
    stage the run still points at -- can no longer run.  Returning a bare
    ``{"code": ...}`` made the console fall back to "la revue de publication
    n'a pas pu être mise à jour", which tells the analyst nothing and hides the
    one gesture that works.
    """
    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    await uow.production_runs.add(run)
    (await uow.editions.get(run.edition_id)).state = EditionStatus.OPEN
    # Everything downstream of EXTRACTION was invalidated by the repair.
    await uow.production_artifacts.append(_artifact(run, ProductionArtifactStage.REFERENCES))
    await uow.production_artifacts.append(_artifact(run, ProductionArtifactStage.EXTRACTION))
    await uow.production_artifacts.append(
        _artifact(run, ProductionArtifactStage.RELEVANCE_PROJECTION)
    )

    response = await api.post(f"/api/production/runs/{run.id}/retry", json={"stage": "assembly"})

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "retry_prerequisite_missing"
    assert detail["missing_artifact"] == "editorial_enrichment"
    assert detail["requested_stage"] == "assembly"
    # The stage the analyst should actually run, and a message that says so.
    assert detail["retry_stage"] == "synthesis"
    assert "Synthèse" in detail["message"]
    # Nothing was started: a refused retry must not open a generation.
    assert uow.production_runs.items[run.id].pipeline_generation == 0


async def test_retry_assembly_without_enrichment_points_to_enrichment(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    await uow.production_runs.add(run)
    (await uow.editions.get(run.edition_id)).state = EditionStatus.OPEN
    for stage in (
        ProductionArtifactStage.REFERENCES,
        ProductionArtifactStage.EXTRACTION,
        ProductionArtifactStage.RELEVANCE_PROJECTION,
        ProductionArtifactStage.SYNTHESIS,
    ):
        await uow.production_artifacts.append(_artifact(run, stage))

    response = await api.post(f"/api/production/runs/{run.id}/retry", json={"stage": "assembly"})

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "retry_prerequisite_missing"
    assert detail["missing_artifact"] == "editorial_enrichment"
    assert detail["retry_stage"] == "editorial_enrichment"


async def test_the_named_retry_stage_is_the_one_that_succeeds(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    """Following the instruction the refusal gave must actually work."""
    subject_id = uuid4()
    run = _terminal_run(uuid4(), subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    await uow.production_runs.add(run)
    (await uow.editions.get(run.edition_id)).state = EditionStatus.OPEN
    await uow.production_artifacts.append(_artifact(run, ProductionArtifactStage.REFERENCES))
    await uow.production_artifacts.append(_artifact(run, ProductionArtifactStage.EXTRACTION))

    refused = await api.post(f"/api/production/runs/{run.id}/retry", json={"stage": "assembly"})
    stage = refused.json()["detail"]["retry_stage"]
    accepted = await api.post(f"/api/production/runs/{run.id}/retry", json={"stage": stage})

    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["requested_stage"] == "relevance_projection"
    assert uow.production_runs.items[run.id].pipeline_generation == 1


async def test_batch_cancel_marks_every_active_run_and_cancels_exact_jobs(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subjects = [uuid4(), uuid4()]
    for name, subject_id in zip(("A", "B"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    started = await _start_batch(api, edition_id, subjects)
    assert started.status_code == 200, started.text
    batch = next(iter(uow.edition_production_batches.items.values()))
    first_run = uow.production_runs.items[
        uow.edition_production_batch_items.items[0].production_run_id
    ]
    unrelated = _TrackedJob(subject_id=subjects[0], run_id=uuid4())
    jobs.jobs.append(unrelated)

    response = await api.post(f"/api/editions/{edition_id}/production/{batch.id}/cancel")
    repeated = await api.post(f"/api/editions/{edition_id}/production/{batch.id}/cancel")

    assert response.status_code == 200, response.text
    assert repeated.status_code == 200, repeated.text
    assert batch.status == "cancelled"
    assert response.json()["edition_state"] == "open"
    assert response.json()["edition_version"] == 1
    edition = await uow.editions.get(edition_id)
    assert edition.state is EditionStatus.OPEN
    assert edition.version == 1
    assert uow.edition_audit.events == []
    assert all(
        run.status is ProductionRunStatus.CANCELLED for run in uow.production_runs.items.values()
    )
    exact_job = jobs.jobs[0]
    assert str(first_run.id) == exact_job.input_parameters["run_id"]
    assert exact_job.id in jobs.cancelled
    assert unrelated.id not in jobs.cancelled


async def test_batch_cancel_still_works_after_pause(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs
    started = await _start_batch(api, edition_id, [subject_id])
    batch_id = started.json()["batch_id"]

    paused = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/pause")
    cancelled = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/cancel")

    assert paused.status_code == 200
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert all(
        run.status is ProductionRunStatus.CANCELLED for run in uow.production_runs.items.values()
    )


async def test_batch_pause_and_resume_reject_terminal_batches(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    batch_id = started.json()["batch_id"]
    batch = uow.edition_production_batches.items[UUID(batch_id)]
    batch.finish(completed_with_issues=True)

    paused = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/pause")
    resumed = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/resume")

    assert paused.status_code == 409
    assert paused.json()["detail"]["code"] == "production_batch_not_pausable"
    assert resumed.status_code == 409
    assert resumed.json()["detail"]["code"] == "production_batch_not_resumable"


async def test_per_run_retry_is_rejected_while_owning_batch_is_paused(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    edition_id = uuid4()
    subjects = [uuid4(), uuid4()]
    for name, subject_id in zip(("TAG-182", "TAG-183"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    started = await _start_batch(api, edition_id, subjects)
    items = sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    current = uow.production_runs.items[items[0].production_run_id]
    current.mark_needs_review(code="manual_review", message="Needs an operator")
    batch_id = started.json()["batch_id"]

    paused = await api.post(f"/api/editions/{edition_id}/production/{batch_id}/pause")
    retry = await api.post(
        f"/api/production/runs/{current.id}/retry",
        json={"stage": "sources"},
    )

    assert paused.status_code == 200
    assert retry.status_code == 409
    assert retry.json()["detail"]["code"] == "production_batch_paused"


async def test_batch_cancel_preserves_terminal_runs(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subjects = [uuid4(), uuid4(), uuid4()]
    for name, subject_id in zip(("A", "B", "C"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    started = await _start_batch(api, edition_id, subjects)
    assert started.status_code == 200, started.text
    items = sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    terminal = uow.production_runs.items[items[1].production_run_id]
    terminal.mark_ready()

    response = await api.post(
        f"/api/editions/{edition_id}/production/{started.json()['batch_id']}/cancel"
    )

    assert response.status_code == 200, response.text
    assert terminal.status is ProductionRunStatus.READY
    assert uow.production_runs.items[items[0].production_run_id].status is (
        ProductionRunStatus.CANCELLED
    )
    assert uow.production_runs.items[items[2].production_run_id].status is (
        ProductionRunStatus.CANCELLED
    )
    assert response.json()["edition_state"] == "open"
    assert "edition_status" not in response.json()


async def test_batch_cancel_rejects_an_archived_edition(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "A", subject_id)

    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    batch = next(iter(uow.edition_production_batches.items.values()))
    edition = await uow.editions.get(edition_id)
    edition.state = EditionStatus.ARCHIVED
    version = edition.version

    response = await api.post(f"/api/editions/{edition_id}/production/{batch.id}/cancel")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "production_edition_archived"
    assert batch.status == ProductionBatchStatus.RUNNING
    assert edition.state is EditionStatus.ARCHIVED
    assert edition.version == version


async def test_repeated_old_batch_cancel_cannot_affect_newer_batch(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "A", subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    first = await _start_batch(api, edition_id, [subject_id])
    assert first.status_code == 200, first.text
    old_batch_id = first.json()["batch_id"]
    stopped = await api.post(f"/api/editions/{edition_id}/production/{old_batch_id}/cancel")
    assert stopped.status_code == 200, stopped.text

    # A distinct key is what makes this a new wave: replaying the first key
    # would legitimately return the very batch that was just cancelled.
    second = await _start_batch(
        api, edition_id, [subject_id], idempotency_key="production-test-batch-2"
    )
    assert second.status_code == 200, second.text
    new_batch_id = second.json()["batch_id"]
    assert new_batch_id != old_batch_id
    new_run = next(
        run
        for run in uow.production_runs.items.values()
        if run.id
        == next(
            item.production_run_id
            for item in uow.edition_production_batch_items.items
            if str(item.batch_id) == new_batch_id
        )
    )
    audit_count = len(uow.edition_audit.events)

    stale = await api.post(f"/api/editions/{edition_id}/production/{old_batch_id}/cancel")

    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_production_batch"
    assert uow.production_runs.items[new_run.id].status is ProductionRunStatus.RUNNING
    assert len(uow.edition_audit.events) == audit_count


async def test_completed_batch_cannot_be_cancelled(api: AsyncClient, uow: _Uow) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "A", subject_id)

    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    batch = next(iter(uow.edition_production_batches.items.values()))
    batch.finish()

    response = await api.post(f"/api/editions/{edition_id}/production/{batch.id}/cancel")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "production_batch_not_cancellable"
    assert batch.status is ProductionBatchStatus.COMPLETED


async def test_exact_run_cancel_hands_off_to_the_next_batch_subject(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subjects = [uuid4(), uuid4()]
    for name, subject_id in zip(("A", "B"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    started = await _start_batch(api, edition_id, subjects)
    assert started.status_code == 200, started.text
    batch = next(iter(uow.edition_production_batches.items.values()))
    first, second = (
        uow.production_runs.items[item.production_run_id]
        for item in sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    )

    response = await api.post(f"/api/production/runs/{first.id}/cancel")

    assert response.status_code == 200, response.text
    assert uow.production_runs.items[first.id].status is ProductionRunStatus.CANCELLED
    assert uow.production_runs.items[second.id].status is ProductionRunStatus.RUNNING
    assert batch.status is ProductionBatchStatus.RUNNING
    assert [
        job.input_parameters["run_id"]
        for job in jobs.jobs
        if job.input_parameters["run_id"] == str(second.id)
    ] == [str(second.id)]
    assert sum(job.input_parameters["run_id"] == str(first.id) for job in jobs.jobs) == 1


async def test_exact_run_cancel_twice_does_not_repeat_batch_handoff(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subjects = [uuid4(), uuid4(), uuid4()]
    for name, subject_id in zip(("A", "B", "C"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    started = await _start_batch(api, edition_id, subjects)
    assert started.status_code == 200, started.text
    runs = [
        uow.production_runs.items[item.production_run_id]
        for item in sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    ]

    first = await api.post(f"/api/production/runs/{runs[0].id}/cancel")
    repeated = await api.post(f"/api/production/runs/{runs[0].id}/cancel")

    assert first.status_code == 200, first.text
    assert repeated.status_code == 200, repeated.text
    assert sum(job.input_parameters["run_id"] == str(runs[1].id) for job in jobs.jobs) == 1
    assert sum(job.input_parameters["run_id"] == str(runs[2].id) for job in jobs.jobs) == 0


async def test_exact_run_cancel_of_last_subject_closes_batch(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "A", subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    batch = next(iter(uow.edition_production_batches.items.values()))
    run = uow.production_runs.items[uow.edition_production_batch_items.items[0].production_run_id]

    response = await api.post(f"/api/production/runs/{run.id}/cancel")

    assert response.status_code == 200, response.text
    assert uow.production_runs.items[run.id].status is ProductionRunStatus.CANCELLED
    assert batch.status is ProductionBatchStatus.COMPLETED_WITH_ISSUES
    assert batch.phase is ProductionBatchPhase.REVIEW
    assert jobs.jobs[-1].input_parameters["run_id"] == str(run.id)
    assert len(jobs.jobs) == 1


async def test_exact_run_cancel_does_not_dispatch_after_batch_cancel_fence(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edition_id = uuid4()
    subjects = [uuid4(), uuid4()]
    for name, subject_id in zip(("A", "B"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    started = await _start_batch(api, edition_id, subjects)
    assert started.status_code == 200, started.text
    batch = next(iter(uow.edition_production_batches.items.values()))
    first, second = (
        uow.production_runs.items[item.production_run_id]
        for item in sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    )
    dispatcher = production_app.state.job_dispatcher
    dispatcher.dispatched.clear()
    original_cancel_jobs = production_api._cancel_non_terminal_run_jobs

    def uow_factory() -> _Uow:
        return uow

    async def cancel_jobs_then_cancel_batch(
        jobs_arg: Any,
        runs: Sequence[tuple[UUID, UUID]],
        *,
        actor_id: str,
    ) -> None:
        await original_cancel_jobs(jobs_arg, runs, actor_id=actor_id)
        async with uow_factory() as race_uow:
            batch.cancel(now=datetime.now(UTC))
            await race_uow.edition_production_batches.save(batch)
            queued = await race_uow.production_runs.get_for_update(second.id)
            assert queued is not None
            queued.mark_cancelled(now=datetime.now(UTC))
            await race_uow.production_runs.save(queued)
            await race_uow.commit()

    monkeypatch.setattr(
        production_api, "_cancel_non_terminal_run_jobs", cancel_jobs_then_cancel_batch
    )

    response = await api.post(f"/api/production/runs/{first.id}/cancel")

    assert response.status_code == 200, response.text
    assert batch.status is ProductionBatchStatus.CANCELLED
    assert uow.production_runs.items[second.id].status is ProductionRunStatus.CANCELLED
    assert dispatcher.dispatched == []
    assert sum(job.input_parameters["run_id"] == str(second.id) for job in jobs.jobs) == 0


async def test_subject_cancel_marks_run_and_cancels_its_exact_job(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    _select(uow, edition_id, "A", subject_id)
    jobs = _CancelableJobs()
    production_app.state.job_service = jobs

    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    run_id = next(iter(uow.production_runs.items))
    response = await api.post(f"/api/subjects/{subject_id}/production/cancel")

    assert response.status_code == 200, response.text
    assert uow.production_runs.items[run_id].status is ProductionRunStatus.CANCELLED
    assert jobs.cancelled == [jobs.jobs[0].id]


async def test_exact_run_cancel_is_idempotent_and_never_touches_same_subject_history(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id = uuid4()
    subject_id = uuid4()
    old_run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        run_number=1,
    )
    old_run.start_running()
    current_run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        run_number=2,
        status=ProductionRunStatus.FAILED,
    )
    current_run.started_at = old_run.started_at
    current_run.finished_at = datetime.now(UTC)
    await uow.production_runs.add(old_run)
    await uow.production_runs.add(current_run)

    jobs = _CancelableJobs()
    production_app.state.job_service = jobs
    old_job = _TrackedJob(subject_id=subject_id, run_id=old_run.id)
    current_job = _TrackedJob(subject_id=subject_id, run_id=current_run.id)
    jobs.jobs.extend((old_job, current_job))

    response = await api.post(f"/api/production/runs/{old_run.id}/cancel")
    repeated = await api.post(f"/api/production/runs/{old_run.id}/cancel")

    assert response.status_code == 200, response.text
    assert repeated.status_code == 200, repeated.text
    assert response.json() == {
        "action": "cancel",
        "run_id": str(old_run.id),
        "status": "cancelled",
    }
    assert uow.production_runs.items[old_run.id].status is (ProductionRunStatus.CANCELLED)
    assert uow.production_runs.items[current_run.id].status is (ProductionRunStatus.FAILED)
    assert jobs.cancelled == [old_job.id]
    assert current_job.id not in jobs.cancelled


async def test_exact_run_cancel_preserves_existing_artifacts(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = ProductionRun(subject_id=subject_id, edition_id=edition_id)
    run.start_running()
    await uow.production_runs.add(run)
    references = _artifact(run, ProductionArtifactStage.REFERENCES)
    extraction = _artifact(run, ProductionArtifactStage.EXTRACTION)
    await uow.production_artifacts.append(references)
    await uow.production_artifacts.append(extraction)
    production_app.state.job_service = _CancelableJobs()

    response = await api.post(f"/api/production/runs/{run.id}/cancel")

    assert response.status_code == 200, response.text
    assert [artifact.status for artifact in uow.production_artifacts.items] == [
        ProductionArtifactStatus.VERIFIED,
        ProductionArtifactStatus.VERIFIED,
    ]
    assert len(uow.production_artifacts.items) == 2


@pytest.mark.parametrize(
    "terminal_status",
    (
        ProductionRunStatus.READY,
        ProductionRunStatus.FAILED,
        ProductionRunStatus.NEEDS_REVIEW,
    ),
)
async def test_exact_run_cancel_rejects_inactive_terminal_run(
    api: AsyncClient,
    uow: _Uow,
    terminal_status: ProductionRunStatus,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = (
        _ready_run(edition_id, subject_id)
        if terminal_status is ProductionRunStatus.READY
        else _terminal_run(edition_id, subject_id, status=terminal_status)
    )
    await uow.production_runs.add(run)

    response = await api.post(f"/api/production/runs/{run.id}/cancel")

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "production_run_not_cancellable"


def _reconciliation_run(
    edition_id: UUID,
    subject_id: UUID,
    *,
    stage: ProductionStage = ProductionStage.EXTRACTION,
) -> ProductionRun:
    """A run stopped by an ambiguous provider submission, as production leaves it."""
    run = ProductionRun(subject_id=subject_id, edition_id=edition_id)
    run.start_running()
    run.current_stage = stage
    run.mark_needs_review(
        code=PRODUCTION_RECONCILIATION_ERROR_CODE,
        message="Submission state unknown",
        reconciliation=ProductionSubmissionReconciliation(
            production_run_id=run.id,
            model_run_id=uuid4(),
            stage=stage,
            bridge_response_id="bridge-1",
            submission_state=ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
            phase="reconciliation",
        ),
    )
    return run


def test_production_reconciliation_api_fingerprints_bridge_request_id() -> None:
    request_id = "internal-bridge-idempotency-key"
    reconciliation = ProductionSubmissionReconciliation(
        production_run_id=uuid4(),
        model_run_id=uuid4(),
        stage=ProductionStage.EXTRACTION,
        bridge_response_id=None,
        bridge_request_id=request_id,
        submission_state=ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
        phase="reconciliation",
    )

    view = production_api.reconciliation_view(
        reconciliation.production_run_id,
        reconciliation,
        pipeline_generation=1,
    )

    assert view is not None
    expected = f"sha256:{hashlib.sha256(request_id.encode()).hexdigest()[:16]}"
    assert view.bridge_request_id == expected
    assert request_id not in json.dumps(view.model_dump())


@pytest.mark.parametrize("stage", ("extraction", "references"))
async def test_retry_by_subject_is_refused_while_reconciliation_is_pending(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    stage: str,
) -> None:
    """The current stage and every earlier one are equally refused."""
    edition_id, subject_id = uuid4(), uuid4()
    run = _reconciliation_run(edition_id, subject_id)
    await uow.production_runs.add(run)
    (await uow.editions.get(edition_id)).state = EditionStatus.OPEN
    for artifact_stage in ProductionArtifactStage:
        await uow.production_artifacts.append(_artifact(run, artifact_stage))
    jobs = production_app.state.job_service
    dispatcher = production_app.state.job_dispatcher
    jobs.submitted.clear()
    dispatcher.dispatched.clear()

    response = await api.post(f"/api/subjects/{subject_id}/production/retry", json={"stage": stage})

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "production_reconciliation_required"
    persisted = uow.production_runs.items[run.id]
    assert persisted.pipeline_generation == 0
    assert persisted.status is ProductionRunStatus.NEEDS_REVIEW
    assert persisted.reconciliation is not None
    # Nothing was scheduled, so no stage worker and no provider submission.
    assert jobs.submitted == []
    assert dispatcher.dispatched == []
    assert all(
        artifact.status is ProductionArtifactStatus.VERIFIED
        for artifact in uow.production_artifacts.items
    )


async def test_reconciliation_probe_rejects_a_run_without_reconciliation(
    api: AsyncClient, uow: _Uow
) -> None:
    run = _terminal_run(uuid4(), uuid4(), status=ProductionRunStatus.NEEDS_REVIEW)
    await uow.production_runs.add(run)

    response = await api.post(f"/api/production/runs/{run.id}/reconciliation/probe")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "production_reconciliation_not_required"


async def test_reconciliation_probe_404_keeps_the_run_unresolved(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    run = _reconciliation_run(uuid4(), uuid4())
    await uow.production_runs.add(run)
    production_app.state.bridge_capabilities_provider = _Bridge404()

    response = await api.post(f"/api/production/runs/{run.id}/reconciliation/probe")

    assert response.status_code == 200, response.text
    assert response.json() == {"outcome": "undecided", "bridge_status": "not_found"}
    assert uow.production_runs.items[run.id].requires_reconciliation is True


async def test_declare_lost_returns_resumed_without_releasing_when_probe_finds_answer(
    api: AsyncClient, uow: _Uow, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _reconciliation_run(uuid4(), uuid4())
    await uow.production_runs.add(run)

    class _ResumedProbe:
        _last_bridge_status = "completed"

        async def resolve(self, run_id: UUID) -> ReconciliationOutcome:
            assert run_id == run.id
            return ReconciliationOutcome.RESUMED

    monkeypatch.setattr(
        production_api,
        "_production_reconciliation_resolver",
        lambda request: _ResumedProbe(),
    )

    response = await api.post(
        f"/api/production/runs/{run.id}/reconciliation/declare-lost",
        json={"confirm": True, "reason": "Ne pas jeter la réponse retrouvée"},
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "resumed", "bridge_status": "completed"}
    assert uow.production_runs.items[run.id].requires_reconciliation is True


async def test_reconciliation_probe_dispatches_the_resume_when_it_adopts_the_answer(
    api: AsyncClient, uow: _Uow, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _reconciliation_run(uuid4(), uuid4())
    await uow.production_runs.add(run)
    job_id = uuid4()

    class _ResumedProbe:
        _last_bridge_status = "completed"

        async def resolve(self, run_id: UUID) -> ReconciliationOutcome:
            return ReconciliationOutcome.RESUMED

    class _Service:
        async def schedule_resume_after_automatic_adoption(self, run_id: UUID) -> UUID:
            assert run_id == run.id
            return job_id

    monkeypatch.setattr(
        production_api, "_production_reconciliation_resolver", lambda request: _ResumedProbe()
    )
    monkeypatch.setattr(
        production_api, "_production_reconciliation_service", lambda request: _Service()
    )

    response = await api.post(f"/api/production/runs/{run.id}/reconciliation/probe")

    assert response.status_code == 200, response.text
    assert response.json() == {
        "outcome": "resumed",
        "bridge_status": "completed",
        "job_id": str(job_id),
    }


async def test_declare_lost_requires_explicit_confirmation(api: AsyncClient) -> None:
    response = await api.post(
        f"/api/production/runs/{uuid4()}/reconciliation/declare-lost",
        json={"confirm": False},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == ("production_reconciliation_confirmation_required")


async def test_declare_lost_releases_and_audits_the_run(
    api: AsyncClient, uow: _Uow, production_app: FastAPI, tmp_path: Path
) -> None:
    run = _reconciliation_run(uuid4(), uuid4())
    await uow.production_runs.add(run)
    production_app.state.identity_provider = LocalIdentityProvider("analyst-1")
    production_app.state.production_diagnostics = DiagnosticsLog.from_env(tmp_path)

    response = await api.post(
        f"/api/production/runs/{run.id}/reconciliation/declare-lost",
        json={"confirm": True, "reason": "Conversation recherchée dans l'historique"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"outcome": "released", "declared_lost": True}
    assert uow.production_runs.items[run.id].requires_reconciliation is False
    event = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[-1])
    assert event["event"] == "production.reconciliation_declared_lost"
    assert event["run_id"] == str(run.id)
    assert event["subject_id"] == str(run.subject_id)
    assert event["stage"] == run.current_stage.value
    assert event["bridge_run_id"] == "bridge-1"
    assert event["actor_id"] == "analyst-1"
    assert event["reason"] == "Conversation recherchée dans l'historique"


async def test_retry_by_run_is_refused_while_reconciliation_is_pending(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = _reconciliation_run(edition_id, subject_id)
    await uow.production_runs.add(run)
    (await uow.editions.get(edition_id)).state = EditionStatus.OPEN
    for artifact_stage in ProductionArtifactStage:
        await uow.production_artifacts.append(_artifact(run, artifact_stage))
    jobs = production_app.state.job_service
    dispatcher = production_app.state.job_dispatcher
    jobs.submitted.clear()
    dispatcher.dispatched.clear()

    response = await api.post(f"/api/production/runs/{run.id}/retry", json={"stage": "extraction"})

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "production_reconciliation_required"
    assert uow.production_runs.items[run.id].pipeline_generation == 0
    assert jobs.submitted == []
    assert dispatcher.dispatched == []


async def test_reconciliation_barrier_does_not_change_the_ordinary_retry_contract(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    """A NEEDS_REVIEW run without a reconciliation identity still retries."""
    edition_id, subject_id = uuid4(), uuid4()
    run = _terminal_run(edition_id, subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    run.current_stage = ProductionStage.EXTRACTION
    await uow.production_runs.add(run)
    (await uow.editions.get(edition_id)).state = EditionStatus.OPEN
    for artifact_stage in ProductionArtifactStage:
        await uow.production_artifacts.append(_artifact(run, artifact_stage))

    response = await api.post(
        f"/api/subjects/{subject_id}/production/retry", json={"stage": "extraction"}
    )

    assert response.status_code == 200, response.text
    assert uow.production_runs.items[run.id].pipeline_generation == 1


async def test_subject_production_status_exposes_the_owning_batch(
    api: AsyncClient,
    uow: _Uow,
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "TAG-900", subject_id)
    run = _terminal_run(edition_id, subject_id, status=ProductionRunStatus.FAILED)
    run.mark_failed(code="bridge_unreachable", message="The bridge was unreachable")
    await uow.production_runs.add(run)
    await uow.production_input_snapshots.add(
        SimpleNamespace(
            production_run_id=run.id,
            subject_title="TAG-900",
            research_date=None,
        )
    )
    batch = EditionProductionBatch(
        edition_id=edition_id,
        status=ProductionBatchStatus.COMPLETED_WITH_ISSUES,
        phase=ProductionBatchPhase.REVIEW,
    )
    await uow.edition_production_batches.add(batch)
    await uow.edition_production_batch_items.append_many(
        [
            EditionProductionBatchItem(
                batch_id=batch.id,
                subject_id=subject_id,
                production_run_id=run.id,
                position=1,
            )
        ]
    )

    response = await api.get(f"/api/subjects/{subject_id}/production")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["batch_id"] == str(batch.id)
    assert body["recovery_disposition"] == "auto"


async def test_a_cancelled_article_restarts_only_through_a_new_batch(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
) -> None:
    """There is no standalone start: a new run is a new one-subject batch."""
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "TAG-901", subject_id)
    first = await _start_batch(api, edition_id, [subject_id], idempotency_key="first")
    assert first.status_code == 200, first.text
    run = await uow.production_runs.get_current_for_subject(subject_id)
    assert run is not None
    cancelled = await api.post(f"/api/production/runs/{run.id}/cancel")
    assert cancelled.status_code == 200, cancelled.text

    standalone = await api.post(f"/api/subjects/{subject_id}/production", json={})
    restarted = await _start_batch(api, edition_id, [subject_id], idempotency_key="restart")

    assert standalone.status_code == 405
    assert restarted.status_code == 200, restarted.text
    assert restarted.json()["batch_id"] != first.json()["batch_id"]
    assert uow.production_runs.items[run.id].status is ProductionRunStatus.CANCELLED
    current = await uow.production_runs.get_current_for_subject(subject_id)
    assert current is not None
    assert current.run_number == 2
    assert current.status is ProductionRunStatus.RUNNING


async def _cancelled_batch_run(api: AsyncClient, uow: _Uow) -> tuple[UUID, ProductionRun]:
    """One article of an edition batch, cancelled right after it started."""
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "TAG-182", subject_id)
    started = await _start_batch(api, edition_id, [subject_id])
    assert started.status_code == 200, started.text
    run = await uow.production_runs.get_current_for_subject(subject_id)
    assert run is not None
    cancelled = await api.post(f"/api/production/runs/{run.id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    return subject_id, uow.production_runs.items[run.id]


async def test_cancelled_production_status_carries_its_resume_plan(
    api: AsyncClient, uow: _Uow
) -> None:
    """The UI offers a resume, so the status says what one would do."""
    subject_id, run = await _cancelled_batch_run(api, uow)

    response = await api.get(f"/api/subjects/{subject_id}/production")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "cancelled"
    assert body["resume_plan"] == {
        "previous_status": "cancelled",
        "resume_from_stage": "references",
        "reused_artifacts": [],
        # Q1, one Q2 call, relevance classification, Q4, then enrichment.
        "model_calls_expected": 5,
    }
    assert run.status is ProductionRunStatus.CANCELLED


async def test_resume_dispatches_the_first_incomplete_stage_and_logs_its_plan(
    api: AsyncClient,
    uow: _Uow,
    production_app: FastAPI,
    tmp_path: Path,
) -> None:
    subject_id, run = await _cancelled_batch_run(api, uow)
    await uow.production_artifacts.append(_artifact(run, ProductionArtifactStage.REFERENCES))
    production_app.state.identity_provider = LocalIdentityProvider("analyst-1")
    production_app.state.production_diagnostics = DiagnosticsLog.from_env(tmp_path)
    jobs = production_app.state.job_service
    dispatcher = production_app.state.job_dispatcher
    jobs.submitted.clear()
    dispatcher.dispatched.clear()

    response = await api.post(f"/api/subjects/{subject_id}/production/resume")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "production_resume_requested"
    assert body["status"] == "running"
    assert body["resume_plan"]["resume_from_stage"] == "extraction"
    assert body["resume_plan"]["reused_artifacts"] == ["references"]
    resumed = uow.production_runs.items[run.id]
    assert resumed.status is ProductionRunStatus.RUNNING
    assert resumed.current_stage is ProductionStage.EXTRACTION
    # A resume reuses; only a retry invalidates a stage.
    assert resumed.force_recompute_from_stage is None
    assert resumed.pipeline_generation == run.pipeline_generation + 1
    assert [job["kind"] for job in jobs.submitted] == ["production.subject.extraction"]
    assert len(dispatcher.dispatched) == 1

    event = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[-1])
    assert event["event"] == "production.resume.plan"
    assert event["run_id"] == str(run.id)
    assert event["previous_status"] == "cancelled"
    assert event["resume_from_stage"] == "extraction"
    assert event["reused_artifacts"] == ["references"]
    assert event["model_calls_expected"] == 4
    assert event["actor_id"] == "analyst-1"


async def test_resume_is_refused_on_a_run_that_is_not_cancelled(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    run = _terminal_run(edition_id, subject_id, status=ProductionRunStatus.NEEDS_REVIEW)
    await uow.production_runs.add(run)
    jobs = production_app.state.job_service
    jobs.submitted.clear()

    response = await api.post(f"/api/production/runs/{run.id}/resume")

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "production_run_not_resumable"
    assert uow.production_runs.items[run.id].pipeline_generation == 0
    assert jobs.submitted == []


async def test_exact_batch_replay_returns_the_same_batch_and_runs(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id = uuid4()
    subject_a, subject_b = uuid4(), uuid4()
    _select(uow, edition_id, "A", subject_a)
    _select(uow, edition_id, "B", subject_b)

    first = await _start_batch(api, edition_id, [subject_a, subject_b], idempotency_key="K")
    replay = await _start_batch(api, edition_id, [subject_a, subject_b], idempotency_key="K")

    assert first.status_code == replay.status_code == 200, replay.text
    assert replay.json()["batch_id"] == first.json()["batch_id"]
    assert len(uow.edition_production_batches.items) == 1
    assert len(uow.production_runs.items) == 2
    assert len(uow.production_input_snapshots.items) == 2
    assert len(production_app.state.job_service.submitted) == 1


async def test_same_key_with_another_payload_is_an_idempotency_conflict(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_a, subject_b, subject_c = uuid4(), uuid4(), uuid4()
    for name, subject_id in (("A", subject_a), ("B", subject_b), ("C", subject_c)):
        _select(uow, edition_id, name, subject_id)

    first = await _start_batch(api, edition_id, [subject_a, subject_b], idempotency_key="K")
    conflict = await _start_batch(api, edition_id, [subject_a, subject_c], idempotency_key="K")
    reordered = await _start_batch(api, edition_id, [subject_b, subject_a], idempotency_key="K")

    assert first.status_code == 200, first.text
    for response in (conflict, reordered):
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "production_idempotency_conflict"
    assert len(uow.edition_production_batches.items) == 1
    assert len(uow.production_runs.items) == 2


async def test_new_key_while_a_batch_is_active_never_returns_the_old_batch(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_a, subject_b = uuid4(), uuid4()
    _select(uow, edition_id, "A", subject_a)
    _select(uow, edition_id, "B", subject_b)

    first = await _start_batch(api, edition_id, [subject_a], idempotency_key="X")
    second = await _start_batch(api, edition_id, [subject_b], idempotency_key="Y")

    assert first.status_code == 200, first.text
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "production_batch_active"
    assert len(uow.edition_production_batches.items) == 1
    assert {run.subject_id for run in uow.production_runs.items.values()} == {subject_a}


async def test_subject_with_an_active_run_rejects_the_whole_batch(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_a, subject_b = uuid4(), uuid4()
    _select(uow, edition_id, "A", subject_a)
    _select(uow, edition_id, "B", subject_b)
    await uow.production_runs.add(ProductionRun(subject_id=subject_b, edition_id=edition_id))

    response = await _start_batch(api, edition_id, [subject_a, subject_b])

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "production_subject_active",
        "subject_ids": [str(subject_b)],
    }
    assert not uow.edition_production_batches.items
    assert [run.subject_id for run in uow.production_runs.items.values()] == [subject_b]


async def test_one_invalid_subject_creates_no_batch_run_or_snapshot(
    api: AsyncClient, uow: _Uow, production_app: FastAPI
) -> None:
    edition_id = uuid4()
    subject_a, subject_b, subject_c = uuid4(), uuid4(), uuid4()
    _select(uow, edition_id, "A", subject_a)
    _select(uow, edition_id, "B", subject_b)
    _select(uow, edition_id, "C", subject_c)
    uow.subject_discovery_origins.items[:] = [
        origin for origin in uow.subject_discovery_origins.items if origin.subject_id != subject_b
    ]

    response = await _start_batch(api, edition_id, [subject_a, subject_b, subject_c])

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "production_subject_discovery_origin_missing",
        "subject_ids": [str(subject_b)],
    }
    assert not uow.edition_production_batches.items
    assert not uow.edition_production_batch_items.items
    assert not uow.production_runs.items
    assert not uow.production_input_snapshots.items
    assert production_app.state.job_service.submitted == []


async def test_subject_of_another_edition_is_rejected(api: AsyncClient, uow: _Uow) -> None:
    edition_id, other_edition_id = uuid4(), uuid4()
    subject_id = uuid4()
    _select(uow, other_edition_id, "Elsewhere", subject_id)

    response = await _start_batch(api, edition_id, [subject_id])

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "production_subject_edition_mismatch"
    assert not uow.production_runs.items


async def test_payload_order_is_the_batch_order(api: AsyncClient, uow: _Uow) -> None:
    edition_id = uuid4()
    subjects = sorted((uuid4() for _ in range(3)), key=str)
    for name, subject_id in zip(("A", "B", "C"), subjects, strict=True):
        _select(uow, edition_id, name, subject_id)
    requested = [subjects[2], subjects[0], subjects[1]]

    response = await _start_batch(api, edition_id, requested)

    assert response.status_code == 200, response.text
    items = sorted(uow.edition_production_batch_items.items, key=lambda item: item.position)
    assert [item.subject_id for item in items] == requested
    assert [item.position for item in items] == [1, 2, 3]
    running = [r for r in uow.production_runs.items.values() if r.status.value == "running"]
    assert [run.subject_id for run in running] == [requested[0]]


@pytest.mark.parametrize("headers", [{}, {"Idempotency-Key": "  "}])
async def test_batch_requires_an_idempotency_key(
    api: AsyncClient, uow: _Uow, headers: dict[str, str]
) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "A", subject_id)

    response = await api.post(
        f"/api/editions/{edition_id}/production/batches",
        headers=headers,
        json={"subject_ids": [str(subject_id)]},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "production_idempotency_key_required"
    assert not uow.edition_production_batches.items


@pytest.mark.parametrize("payload", [{}, {"subject_ids": []}, {"subject_ids": None}])
async def test_subject_ids_must_be_explicit_and_non_empty(
    api: AsyncClient, uow: _Uow, payload: dict[str, Any]
) -> None:
    """An omitted list never means "every Subject of the edition"."""
    edition_id = uuid4()
    _select(uow, edition_id, "A", uuid4())

    response = await api.post(
        f"/api/editions/{edition_id}/production/batches",
        headers={"Idempotency-Key": "explicit"},
        json=payload,
    )

    assert response.status_code == 422
    assert not uow.edition_production_batches.items
    assert not uow.production_runs.items


async def test_archived_edition_board_stays_readable(api: AsyncClient, uow: _Uow) -> None:
    edition_id, subject_id = uuid4(), uuid4()
    _select(uow, edition_id, "Archived subject", subject_id)
    (await uow.editions.get(edition_id)).state = EditionStatus.ARCHIVED

    board = await api.get(f"/api/editions/{edition_id}/production")
    started = await _start_batch(api, edition_id, [subject_id])

    assert board.status_code == 200, board.text
    subject = board.json()["subjects"][0]
    assert subject["can_start"] is False
    assert subject["blocking_reason"] == "production_edition_archived"
    assert started.status_code == 409
    assert started.json()["detail"]["code"] == "production_edition_archived"


def _finish_current_batch(uow: _Uow) -> None:
    for run in uow.production_runs.items.values():
        if run.status in (ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING):
            if run.status is ProductionRunStatus.QUEUED:
                run.start_running()
            run.mark_ready()
    for batch in uow.edition_production_batches.items.values():
        if batch.status in ("queued", "running", "paused"):
            batch.finish()


async def test_later_waves_create_new_batches_and_new_run_numbers(
    api: AsyncClient, uow: _Uow
) -> None:
    edition_id = uuid4()
    subject_a, subject_b, subject_c = uuid4(), uuid4(), uuid4()
    for name, subject_id in (("A", subject_a), ("B", subject_b), ("C", subject_c)):
        _select(uow, edition_id, name, subject_id)

    first = await _start_batch(api, edition_id, [subject_a, subject_b], idempotency_key="w1")
    _finish_current_batch(uow)
    second = await _start_batch(api, edition_id, [subject_c], idempotency_key="w2")
    _finish_current_batch(uow)
    third = await _start_batch(api, edition_id, [subject_a], idempotency_key="w3")

    assert [first.status_code, second.status_code, third.status_code] == [200, 200, 200]
    assert len({first.json()["batch_id"], second.json()["batch_id"], third.json()["batch_id"]}) == 3
    history = await api.get(f"/api/subjects/{subject_a}/production/runs")
    assert history.status_code == 200, history.text
    assert [run["run_number"] for run in history.json()] == [2, 1]
    assert [run["status"] for run in history.json()] == ["running", "ready"]
    board = await api.get(f"/api/editions/{edition_id}/production")
    statuses = {item["subject_id"]: item["latest_status"] for item in board.json()["subjects"]}
    assert statuses == {
        str(subject_a): "running",
        str(subject_b): "ready",
        str(subject_c): "ready",
    }
    assert len(board.json()["recent_batches"]) == 2


async def test_single_and_multi_subject_starts_use_the_same_batch_primitive(
    api: AsyncClient, uow: _Uow, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[UUID]] = []
    original = production_api.ProductionBatchService.create

    async def spy(self: Any, edition_id: UUID, subject_ids: list[UUID], **kwargs: Any) -> Any:
        calls.append(list(subject_ids))
        return await original(self, edition_id, subject_ids, **kwargs)

    monkeypatch.setattr(production_api.ProductionBatchService, "create", spy)
    edition_id = uuid4()
    subject_a, subject_b, subject_c = uuid4(), uuid4(), uuid4()
    for name, subject_id in (("A", subject_a), ("B", subject_b), ("C", subject_c)):
        _select(uow, edition_id, name, subject_id)

    single = await _start_batch(api, edition_id, [subject_a], idempotency_key="mono")
    _finish_current_batch(uow)
    multi = await _start_batch(api, edition_id, [subject_b, subject_c], idempotency_key="multi")

    assert single.status_code == multi.status_code == 200
    assert calls == [[subject_a], [subject_b, subject_c]]
