"""Service orchestrating subject production workflow."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from cti_app.application.collection_errors import CollectionNotAllowedError
from cti_app.application.persistence import (
    ActiveSubjectProductionRunConflictError,
    ProductionUnitOfWork,
    ProductionUnitOfWorkFactory,
)
from cti_app.application.production_batch_repointing import _repoint_batch_item
from cti_app.application.production_pacing import ProductionPacingPolicy
from cti_app.application.production_recovery import ProductionRecoveryPolicyV1
from cti_app.application.production_resume import (
    ProductionResumePlan,
    plan_production_resume,
    resolve_retry_stage,
)
from cti_app.application.production_review_recovery import prepare_batch_for_recovery
from cti_app.application.subject_lineage import resolve_subject_discovery_lineage
from cti_app.domain.editions import Edition, EditionStatus
from cti_app.domain.production import (
    EditionProductionBatch,
    EditionProductionBatchItem,
    ProductionArtifactStatus,
    ProductionBatchPhase,
    ProductionBatchStatus,
    ProductionInputSnapshot,
    ProductionInputSource,
    ProductionReconciliationRequiredError,
    ProductionRun,
    ProductionRunStatus,
    ProductionStage,
    production_batch_request_fingerprint,
    source_role_rank,
)
from cti_app.domain.production_pipeline import (
    downstream_artifacts_from_pipeline_stage,
    prerequisite_artifact_for,
    production_artifact_stages,
    production_stages,
)
from cti_app.domain.production_routing import RoutingStatus
from cti_app.domain.publication_kind import PublicationKind


class ProductionRunNotFoundError(LookupError):
    pass


class RetryPrerequisiteMissingError(ValueError):
    """The requested stage cannot run: its input artifact is not current.

    Carries the stage that *would* run, so the caller can offer the analyst the
    gesture that unblocks the article instead of a dead end.  ``runnable_stage``
    is ``None`` only when nothing in the pipeline can start -- a run with no
    archived source, typically.
    """

    code = "retry_prerequisite_missing"

    def __init__(
        self,
        *,
        requested_stage: ProductionStage,
        missing_artifact: str | None,
        runnable_stage: ProductionStage | None,
    ) -> None:
        self.requested_stage = requested_stage
        self.missing_artifact = missing_artifact
        self.runnable_stage = runnable_stage
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class SubjectProductionRetryResult:
    run: ProductionRun
    staled_artifacts: list[str]
    previous_status: ProductionRunStatus
    previous_stage: ProductionStage
    old_generation: int

    def __iter__(self) -> Iterator[ProductionRun | list[str]]:
        """Keep the former ``run, staled`` unpacking contract for callers."""
        yield self.run
        yield self.staled_artifacts


@dataclass(frozen=True, slots=True)
class SubjectProductionResumeResult:
    run: ProductionRun
    plan: ProductionResumePlan
    old_generation: int
    batch_id: UUID | None


@dataclass(frozen=True, slots=True)
class SubjectProductionCancellationResult:
    run: ProductionRun
    batch_id: UUID | None
    changed: bool


async def _lock_open_edition(uow: ProductionUnitOfWork, edition_id: UUID) -> Edition:
    """Serialize a production mutation against the edition archive use case."""
    edition = await uow.editions.get_for_update(edition_id)
    if edition is None:
        raise ValueError("edition_not_found")
    if edition.state is EditionStatus.ARCHIVED:
        raise ValueError("production_edition_archived")
    return edition


class EditionProductionBatchNotFoundError(LookupError):
    pass


class EditionProductionBatchOwnershipError(ValueError):
    pass


class ProductionBatchConflictError(ValueError):
    def __init__(self, code: str, *, subject_ids: Sequence[UUID] = ()) -> None:
        self.code = code
        self.subject_ids = tuple(subject_ids)
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ProductionBatchCreateResult:
    batch: EditionProductionBatch
    created: bool

    def __iter__(self) -> Iterator[EditionProductionBatch | bool]:
        yield self.batch
        yield self.created


class StaleEditionProductionBatchError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class EditionProductionCancellationResult:
    edition: Edition
    batch: EditionProductionBatch
    cancelled_runs: tuple[tuple[UUID, UUID], ...]
    changed: bool


@dataclass(frozen=True, slots=True)
class EditionProductionBatchControlResult:
    edition: Edition
    batch: EditionProductionBatch
    changed: bool


async def capture_production_input_snapshot(
    uow: ProductionUnitOfWork,
    *,
    production_run_id: UUID,
    subject_id: UUID,
    edition_id: UUID,
    research_date: date,
    captured_at: datetime,
) -> ProductionInputSnapshot:
    """Capture the active discovery lineage and its exact candidate members."""
    lineage = await resolve_subject_discovery_lineage(uow, subject_id, edition_id)
    subject = lineage.subject

    edition = await uow.editions.get(subject.edition_id)
    if edition is None:
        raise ValueError("production_snapshot_edition_missing")
    languages = edition.languages
    if not languages:
        raise ValueError("production_snapshot_publication_language_missing")
    publication_language = languages[0]
    if not isinstance(publication_language, str) or not publication_language.strip():
        raise ValueError("production_snapshot_publication_language_missing")

    by_url: dict[str, tuple[tuple[object, ...], ProductionInputSource]] = {}
    actor_values: dict[str, str] = {}
    for candidate in lineage.members:
        for value in (
            candidate.actor_or_campaign,
            *candidate.evidence.actors,
            *candidate.evidence.campaigns,
        ):
            cleaned = str(value).strip()
            if cleaned and cleaned.casefold() not in {"unknown", "n/a", "n-a", "none"}:
                actor_values.setdefault(cleaned.casefold(), cleaned)
        for source in candidate.evidence.sources:
            captured = ProductionInputSource(
                discovery_candidate_id=candidate.id,
                source_candidate_id=source.id,
                canonical_url=source.canonical_url,
                role=source.role,
                title=source.title,
                publisher=source.publisher,
                published_at=source.published_at,
                tlp=source.tlp,
                sensitivity=source.sensitivity,
                external_llm_allowed=source.external_llm_allowed,
                discovery_batch_id=candidate.discovery_batch_id,
            )
            rank = (
                source_role_rank(source.role),
                source.title.casefold(),
                source.publisher.casefold(),
                source.published_at or date.max,
                str(candidate.id),
                str(source.id),
            )
            previous = by_url.get(captured.canonical_url)
            if previous is None or rank < previous[0]:
                by_url[captured.canonical_url] = (rank, captured)

    core_sources = tuple(
        item[1] for item in sorted(by_url.values(), key=lambda value: value[1].canonical_url)
    )
    return ProductionInputSnapshot(
        production_run_id=production_run_id,
        edition_id=subject.edition_id,
        subject_id=subject.id,
        subject_version=subject.version,
        subject_title=subject.title,
        subject_tlp=subject.tlp,
        selection_decision_id=lineage.origin.selection_decision_id,
        origin_discovery_subject_id=lineage.origin_discovery_subject_id,
        canonical_discovery_subject_id=lineage.canonical_discovery_subject_id,
        discovery_snapshot_id=lineage.snapshot.id,
        discovery_snapshot_version=lineage.snapshot.version,
        member_candidate_ids=tuple(candidate.id for candidate in lineage.members),
        discovery_summary=lineage.discovery_subject.candidate.summary,
        actor_or_campaign=" · ".join(actor_values.values()),
        period_start=edition.period_start,
        period_end=edition.period_end,
        publication_language=publication_language,
        research_date=research_date,
        core_sources=core_sources,
        captured_at=captured_at,
    )


async def capture_snapshot_for_new_run(
    uow: ProductionUnitOfWork,
    *,
    run: ProductionRun,
) -> ProductionInputSnapshot:
    """Capture current inputs, preserving the prior research boundary if safe."""
    if run.research_date is None:
        raise ValueError("production_run_research_date_missing")
    current = await capture_production_input_snapshot(
        uow,
        production_run_id=run.id,
        subject_id=run.subject_id,
        edition_id=run.edition_id,
        research_date=run.research_date,
        captured_at=run.created_at,
    )

    previous_run = await uow.production_runs.get_latest_terminal_for_edition_subject(
        run.edition_id, run.subject_id
    )
    if previous_run is None:
        return current
    previous = await uow.production_input_snapshots.get_by_run(previous_run.id)
    if previous is None or previous.reuse_basis_hash != current.reuse_basis_hash:
        return current

    run.research_date = previous.research_date
    return await capture_production_input_snapshot(
        uow,
        production_run_id=run.id,
        subject_id=run.subject_id,
        edition_id=run.edition_id,
        research_date=run.research_date,
        captured_at=run.created_at,
    )


_ACTIVE_RUN_STATUSES = frozenset({ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING})


async def _lock_subject_run_creation(
    uow: ProductionUnitOfWork, subject_id: UUID
) -> ProductionRun | None:
    """Serialize run creation for a subject and return its active run, if any."""
    await uow.production_runs.lock_creation_for_subject(subject_id)
    current = await uow.production_runs.get_current_for_subject(subject_id)
    return current if current is not None and current.status in _ACTIVE_RUN_STATUSES else None


async def _prepare_production_run(
    uow: ProductionUnitOfWork,
    *,
    edition_id: UUID,
    subject_id: UUID,
    created_at: datetime,
) -> tuple[ProductionRun, ProductionInputSnapshot]:
    """Validate eligibility and freeze the input of a new run, without writing.

    A Subject is eligible when it exists in the edition and carries its
    SubjectDiscoveryOrigin.  The caller holds the Edition lock and the
    subject creation lock, and persists run and snapshot together.
    """
    subject = await uow.subjects.get(subject_id)
    if subject is None:
        raise ProductionBatchConflictError(
            "production_subject_not_found", subject_ids=(subject_id,)
        )
    if subject.edition_id != edition_id:
        raise ProductionBatchConflictError(
            "production_subject_edition_mismatch", subject_ids=(subject_id,)
        )
    origin = await uow.subject_discovery_origins.get_by_subject(subject_id)
    if origin is None or origin.subject_id != subject_id or origin.edition_id != edition_id:
        raise ProductionBatchConflictError(
            "production_subject_discovery_origin_missing", subject_ids=(subject_id,)
        )
    run = ProductionRun(
        subject_id=subject_id,
        edition_id=edition_id,
        run_number=await uow.production_runs.allocate_next_run_number(subject_id),
        research_date=created_at.date(),
        created_at=created_at,
        updated_at=created_at,
    )
    try:
        snapshot = await capture_snapshot_for_new_run(uow, run=run)
    except CollectionNotAllowedError as exc:
        raise ProductionBatchConflictError(
            "production_subject_lineage_unavailable", subject_ids=(subject_id,)
        ) from exc
    return run, snapshot


class SubjectProductionService:
    def __init__(
        self,
        uow_factory: ProductionUnitOfWorkFactory,
        pacing: ProductionPacingPolicy | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._pacing = pacing or ProductionPacingPolicy.zero()

    async def resume_after_routing_decision(
        self,
        run_id: UUID,
        *,
        expected_decision_id: UUID,
        expected_decision_hash: str,
        expected_pipeline_generation: int,
        expected_run_version: int,
    ) -> ProductionRun:
        """Resume a routing-blocked run without invalidating its source decision fences."""
        async with self._uow_factory() as uow:
            initial = await uow.production_runs.get(run_id)
            if initial is None:
                raise ProductionRunNotFoundError(str(run_id))
            if uow.editions is not None:
                get_edition_for_update = getattr(uow.editions, "get_for_update", None)
                edition = (
                    await get_edition_for_update(initial.edition_id)
                    if callable(get_edition_for_update)
                    else await uow.editions.get(initial.edition_id)
                )
                if edition is None:
                    raise ValueError("edition_not_found")
                if edition.state is EditionStatus.ARCHIVED:
                    raise ValueError("production_edition_archived")
                await prepare_batch_for_recovery(uow, initial, reopen=True)

            get_for_update = getattr(uow.production_runs, "get_for_update", None)
            run = (
                await get_for_update(run_id)
                if callable(get_for_update)
                else await uow.production_runs.get(run_id)
            )
            if run is None:
                raise ProductionRunNotFoundError(str(run_id))
            if (
                run.version != expected_run_version
                or run.pipeline_generation != expected_pipeline_generation
            ):
                raise ValueError("production_routing_resume_stale")
            route = await uow.production_routing_decisions.get(expected_decision_id)
            if (
                run.routing_decision_id != expected_decision_id
                or route is None
                or route.production_run_id != run.id
                or route.pipeline_generation != run.pipeline_generation
                or route.decision_hash != expected_decision_hash
                or route.status is not RoutingStatus.DECIDED
                or route.publication_kind is None
            ):
                raise ValueError("production_routing_resume_stale")
            run.resume_after_routing_decision(expected_decision_id=expected_decision_id)
            await uow.production_runs.save(run)
            await uow.commit()
            return run

    async def create_run(
        self,
        subject_id: UUID,
        edition_id: UUID,
        *,
        replaced_run_id: UUID | None = None,
    ) -> tuple[ProductionRun, bool]:
        """Create a manual replacement run for the repair restart path.

        Operator-initiated production always goes through
        ``ProductionBatchService.create``; both share the same eligibility
        checks and snapshot capture.  Returns the run and whether this call
        created it: an already active run is returned unchanged so two
        concurrent restarts yield one logical run and one logical job. When
        replacing a terminal run, reopen its review batch and repoint the item
        in the same transaction as the replacement run.
        """
        try:
            async with self._uow_factory() as uow:
                await _lock_open_edition(uow, edition_id)
                existing = await _lock_subject_run_creation(uow, subject_id)
                if existing is not None:
                    return existing, False
                if replaced_run_id is not None:
                    replaced = await uow.production_runs.get_current_for_subject(subject_id)
                    if replaced is None or replaced.id != replaced_run_id:
                        raise ValueError("production_run_superseded")
                    if replaced.edition_id != edition_id:
                        raise ValueError("production_run_edition_changed")
                    await prepare_batch_for_recovery(uow, replaced, reopen=True)
                run, snapshot = await _prepare_production_run(
                    uow,
                    edition_id=edition_id,
                    subject_id=subject_id,
                    created_at=datetime.now(UTC),
                )
                await uow.production_runs.add(run)
                await uow.production_input_snapshots.add(snapshot)
                if replaced_run_id is not None:
                    await _repoint_batch_item(uow, replaced_run_id, run.id)
                await uow.commit()
                return run, True
        except ActiveSubjectProductionRunConflictError:
            # The partial unique index is a final race-safety net.  Reload the
            # committed winner so an extremely narrow race remains idempotent.
            async with self._uow_factory() as uow:
                winner = await uow.production_runs.get_current_for_subject(subject_id)
                if winner is not None and winner.status in _ACTIVE_RUN_STATUSES:
                    return winner, False
            raise

    async def start_run(self, run_id: UUID) -> ProductionRun:
        async with self._uow_factory() as uow:
            initial_run = await uow.production_runs.get(run_id)
            if not initial_run:
                raise ValueError(f"Production run {run_id} not found")
            await _lock_open_edition(uow, initial_run.edition_id)

            run = await uow.production_runs.get_for_update(run_id)
            if not run:
                raise ValueError(f"Production run {run_id} not found")
            if run.edition_id != initial_run.edition_id:
                raise ValueError("production_run_edition_changed")

            if run.status is ProductionRunStatus.CANCELLED:
                await uow.commit()
                return run
            if run.status is not ProductionRunStatus.RUNNING:
                run.start_running(now=datetime.now(UTC))
                await uow.production_runs.save(run)
            await uow.commit()
            return run

    async def advance_stage(self, run_id: UUID) -> ProductionRun:
        async with self._uow_factory() as uow:
            run = await uow.production_runs.get_for_update(run_id)
            if not run:
                raise ValueError(f"Production run {run_id} not found")
            route = (
                await uow.production_routing_decisions.get(run.routing_decision_id)
                if run.routing_decision_id is not None
                and getattr(uow, "production_routing_decisions", None) is not None
                else None
            )
            publication_kind = (
                route.publication_kind
                if route is not None and route.status is RoutingStatus.DECIDED
                else None
            )
            run.advance_stage(
                publication_kind=publication_kind,
                now=datetime.now(UTC),
            )
            await uow.production_runs.save(run)
            await uow.commit()
            return run

    async def mark_ready(self, run_id: UUID) -> ProductionRun:
        """Mark production run as ready (assembly complete + QA passed)."""
        async with self._uow_factory() as uow:
            run = await uow.production_runs.get_for_update(run_id)
            if not run:
                raise ValueError(f"Production run {run_id} not found")

            run.mark_ready(now=datetime.now(UTC))
            await uow.production_runs.save(run)
            await uow.commit()
            return run

    async def mark_needs_review(
        self,
        run_id: UUID,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> ProductionRun:
        async with self._uow_factory() as uow:
            run = await uow.production_runs.get_for_update(run_id)
            if not run:
                raise ValueError(f"Production run {run_id} not found")

            run.mark_needs_review(
                code=code, message=message, details=details, now=datetime.now(UTC)
            )
            await uow.production_runs.save(run)
            await uow.commit()
            return run

    async def mark_failed(
        self,
        run_id: UUID,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> ProductionRun:
        async with self._uow_factory() as uow:
            run = await uow.production_runs.get_for_update(run_id)
            if not run:
                raise ValueError(f"Production run {run_id} not found")

            run.mark_failed(code=code, message=message, details=details, now=datetime.now(UTC))
            await uow.production_runs.save(run)
            await uow.commit()
            return run

    async def cancel_run(self, run_id: UUID) -> ProductionRun:
        return (await self.cancel_run_with_result(run_id)).run

    async def cancel_run_with_result(self, run_id: UUID) -> SubjectProductionCancellationResult:
        async with self._uow_factory() as uow:
            initial_run = await uow.production_runs.get(run_id)
            if not initial_run:
                raise ProductionRunNotFoundError(str(run_id))
            await _lock_open_edition(uow, initial_run.edition_id)

            run = await uow.production_runs.get_for_update(run_id)
            if not run:
                raise ProductionRunNotFoundError(str(run_id))
            if run.edition_id != initial_run.edition_id:
                raise ValueError("production_run_edition_changed")

            was_cancelled = run.status is ProductionRunStatus.CANCELLED
            run.mark_cancelled(now=datetime.now(UTC))
            if not was_cancelled:
                await uow.production_runs.save(run)
            get_by_run = getattr(uow.edition_production_batch_items, "get_by_run", None)
            item = await get_by_run(run_id) if get_by_run is not None else None
            await uow.commit()
            return SubjectProductionCancellationResult(
                run=run,
                batch_id=item.batch_id if item is not None else None,
                changed=not was_cancelled,
            )

    async def resume_cancelled_run(self, run_id: UUID) -> SubjectProductionResumeResult:
        """Continue a cancelled run at its first stage without a live artifact.

        Cancellation preserves everything the run produced, so this reopens the
        exact same run rather than starting a rival one: no new edition entry,
        no duplicated artifact, no orphan.  The lock order is the one every
        other recovery gesture takes — Edition, then batch, then run.
        """
        async with self._uow_factory() as uow:
            initial_run = await uow.production_runs.get(run_id)
            if not initial_run:
                raise ProductionRunNotFoundError(str(run_id))
            if initial_run.status is not ProductionRunStatus.CANCELLED:
                raise ValueError("production_run_not_resumable")

            batch_id: UUID | None = None
            editions = getattr(uow, "editions", None)
            if editions is not None:
                get_edition_for_update = getattr(editions, "get_for_update", None)
                edition = (
                    await get_edition_for_update(initial_run.edition_id)
                    if get_edition_for_update is not None
                    else await editions.get(initial_run.edition_id)
                )
                if edition is None:
                    raise ValueError("edition_not_found")
                if edition.state is EditionStatus.ARCHIVED:
                    raise ValueError("production_edition_archived")

                # A cancelled article of an edition batch is resumed inside its
                # own batch: that batch is the dispatch fence and the
                # serialization point, exactly as for a Review-time retry.
                batch = await prepare_batch_for_recovery(uow, initial_run, reopen=True)
                if batch is not None:
                    batch_id = batch.id

            run = await uow.production_runs.get_for_update(run_id)
            if not run:
                raise ProductionRunNotFoundError(str(run_id))
            if run.edition_id != initial_run.edition_id:
                raise ValueError("production_run_edition_changed")
            if run.status is not ProductionRunStatus.CANCELLED:
                raise ValueError("production_run_not_resumable")

            route = (
                await uow.production_routing_decisions.get(run.routing_decision_id)
                if run.routing_decision_id is not None
                and getattr(uow, "production_routing_decisions", None) is not None
                else None
            )
            publication_kind = (
                route.publication_kind
                if route is not None and route.status is RoutingStatus.DECIDED
                else None
            )

            plan = plan_production_resume(
                run,
                artifacts=await self._current_artifacts(uow, run_id),
                archived_source_count=await self._archived_source_count(uow, run.subject_id),
                publication_kind=publication_kind,
            )
            old_generation = run.pipeline_generation
            run.resume_after_cancellation(plan.resume_from_stage, now=datetime.now(UTC))
            await uow.production_runs.save(run)
            await uow.commit()
            return SubjectProductionResumeResult(
                run=run,
                plan=plan,
                old_generation=old_generation,
                batch_id=batch_id,
            )

    @staticmethod
    async def _current_artifacts(uow: ProductionUnitOfWork, run_id: UUID) -> dict[str, Any]:
        artifacts = getattr(uow, "production_artifacts", None)
        if artifacts is None:
            return {}
        current: dict[str, Any] = {}
        for artifact_stage in production_artifact_stages():
            current[artifact_stage.value] = await artifacts.get_current(
                run_id, artifact_stage.value
            )
        return current

    @staticmethod
    async def _archived_source_count(uow: ProductionUnitOfWork, subject_id: UUID) -> int:
        collections = getattr(uow, "source_collections", None)
        if collections is None:
            return 0
        sources = await collections.list_for_subject(subject_id)
        return sum(
            1
            for source in sources
            if getattr(source.state, "value", source.state)
            in {"archived", "extracted", "completed"}
        )

    async def retry_from_stage(
        self,
        run_id: UUID,
        stage: ProductionStage,
        *,
        force_recompute: bool = True,
        automatic: bool = False,
        verified_no_answer: bool = False,
    ) -> SubjectProductionRetryResult:
        async with self._uow_factory() as uow:
            # A user retry must acquire locks in the same order as edition
            # archival: Edition first, then ProductionRun.  The initial
            # read only discovers the edition that owns the run.
            initial_run = await uow.production_runs.get(run_id)
            if not initial_run:
                raise ProductionRunNotFoundError(str(run_id))

            editions = getattr(uow, "editions", None)
            if editions is not None:
                get_edition_for_update = getattr(editions, "get_for_update", None)
                edition = (
                    await get_edition_for_update(initial_run.edition_id)
                    if get_edition_for_update is not None
                    else await editions.get(initial_run.edition_id)
                )
                if edition is None:
                    raise ValueError("edition_not_found")
                if edition.state is EditionStatus.ARCHIVED:
                    raise ValueError("production_edition_archived")

                # Reject a run that obviously cannot be retried before touching
                # the batch: reopening a finished batch for a cancelled or
                # already running article would be a pure side effect.  The
                # authoritative check stays under the run lock below.
                if initial_run.status is ProductionRunStatus.CANCELLED:
                    raise ValueError("production_run_cancelled")
                if initial_run.status in (
                    ProductionRunStatus.QUEUED,
                    ProductionRunStatus.RUNNING,
                ):
                    raise ValueError("retry_not_allowed_while_running")
                # An unresolved provider submission owns its own recovery use
                # case.  Refuse before the batch is touched so a rejected retry
                # never reopens a finished batch as a side effect; the domain
                # repeats the fence under the run lock.
                if initial_run.requires_reconciliation:
                    raise ProductionReconciliationRequiredError
                if verified_no_answer and (
                    not automatic or initial_run.error_code != "bridge_run_unavailable"
                ):
                    raise ValueError("verified_reemission_requires_released_bridge_run")

                item = await uow.edition_production_batch_items.get_by_run(run_id)
                if automatic:
                    if item is None:
                        raise ValueError("automatic_recovery_not_allowed")
                    if verified_no_answer:
                        if not ProductionRecoveryPolicyV1.is_auto_recoverable(
                            initial_run.error_code
                        ):
                            raise ValueError("automatic_recovery_not_allowed")
                        if not ProductionRecoveryPolicyV1.is_verified_reemission_stage(
                            initial_run.current_stage
                        ):
                            raise ValueError("verified_reemission_stage_not_stateless")
                        if (
                            item.verified_reemission_count
                            >= ProductionRecoveryPolicyV1.VERIFIED_REEMISSION_LIMIT
                        ):
                            raise ValueError("verified_reemission_limit_reached")
                    elif not ProductionRecoveryPolicyV1.eligible(item, initial_run):
                        raise ValueError("automatic_recovery_not_allowed")

                # Edition, then batch, then run: a Review-time retry usually
                # targets a batch that already finished with issues, and the
                # dispatch fences only ever let a dispatchable batch move a
                # subject forward.  This reopens exactly that batch, and
                # refuses cancelled, superseded or busy ones.  A batch still
                # running its initial pass is no exception: one subject at a
                # time is the batch's serialization invariant, and a manual
                # retry must not be the one gesture that breaks it.
                recovery_batch = await prepare_batch_for_recovery(uow, initial_run, reopen=True)
                result = await self._retry_from_stage_in_uow(
                    uow,
                    run_id,
                    stage,
                    expected_edition_id=initial_run.edition_id,
                    force_recompute=force_recompute,
                )
                if automatic and item is not None:
                    if verified_no_answer:
                        item.verified_reemission_count += 1
                    else:
                        item.auto_recovery_count += 1
                    save_item = getattr(uow.edition_production_batch_items, "save", None)
                    if save_item is not None:
                        await save_item(item)
                    if recovery_batch is not None:
                        if recovery_batch.phase is ProductionBatchPhase.INITIAL:
                            recovery_batch.enter_recovery()
                        recovery_batch.schedule_next_dispatch(
                            datetime.now(UTC)
                            + timedelta(
                                milliseconds=self._pacing.subject_delay_ms(
                                    sequence_index=self._pacing.cooldown_every_n_subjects
                                )
                            )
                        )
                        await uow.edition_production_batches.save(recovery_batch)
            else:
                # Lightweight non-database callers predating the Edition port
                # still use the shared transaction core.  The real production
                # UoW always exposes ``editions`` and therefore takes the
                # protected path above.
                result = await self._retry_from_stage_in_uow(
                    uow, run_id, stage, force_recompute=force_recompute
                )
            await uow.commit()
            return result

    async def _retry_from_stage_in_uow(
        self,
        uow: ProductionUnitOfWork,
        run_id: UUID,
        stage: ProductionStage,
        *,
        expected_edition_id: UUID | None = None,
        force_recompute: bool = True,
    ) -> SubjectProductionRetryResult:
        """Shared transaction core for manual and automatic business retries."""
        run = await uow.production_runs.get_for_update(run_id)
        if not run:
            raise ProductionRunNotFoundError(str(run_id))
        if expected_edition_id is not None and run.edition_id != expected_edition_id:
            raise ValueError("production_run_edition_changed")

        if run.status is ProductionRunStatus.CANCELLED:
            raise ValueError("production_run_cancelled")
        if run.status in (ProductionRunStatus.QUEUED, ProductionRunStatus.RUNNING):
            raise ValueError("retry_not_allowed_while_running")
        route = (
            await uow.production_routing_decisions.get(run.routing_decision_id)
            if run.routing_decision_id is not None
            and getattr(uow, "production_routing_decisions", None) is not None
            else None
        )
        publication_kind = (
            route.publication_kind
            if route is not None and route.status is RoutingStatus.DECIDED
            else None
        )
        if stage not in production_stages(publication_kind):
            raise ValueError("retry_stage_not_in_pipeline")
        if stage is ProductionStage.REFERENCES:
            sources = await uow.source_collections.list_for_subject(run.subject_id)
            source_ready = any(
                source.state.value in {"archived", "extracted", "completed"} for source in sources
            )
            if not source_ready:
                raise RetryPrerequisiteMissingError(
                    requested_stage=stage,
                    missing_artifact=None,
                    runnable_stage=ProductionStage.SOURCES,
                )
        prerequisite = prerequisite_artifact_for(stage, publication_kind=publication_kind)
        if prerequisite is not None:
            artifacts = getattr(uow, "production_artifacts", None)
            artifact = (
                await artifacts.get_current(run_id, prerequisite.value)
                if artifacts is not None
                else None
            )
            if artifact is None:
                # Name the stage that can actually run.  The analyst asked for
                # the wrong one because the Review offered it; a bare refusal
                # would leave the article with no working gesture at all.
                live = (
                    [
                        item.stage.value
                        for item in await artifacts.list_for_run(run_id)
                        if item.status is not ProductionArtifactStatus.STALE
                    ]
                    if artifacts is not None
                    else []
                )
                raise RetryPrerequisiteMissingError(
                    requested_stage=stage,
                    missing_artifact=prerequisite.value,
                    runnable_stage=resolve_retry_stage(
                        live, current_stage=stage, publication_kind=publication_kind
                    ),
                )

        previous_status = run.status
        previous_stage = run.current_stage
        old_generation = run.pipeline_generation
        run.retry_from_stage(
            stage,
            now=datetime.now(UTC),
            force_recompute=force_recompute,
        )
        artifacts = getattr(uow, "production_artifacts", None)
        stale_stages = {stage.value}
        stale_stages.update(
            item.value
            for item in downstream_artifacts_from_pipeline_stage(
                stage, publication_kind=publication_kind
            )
        )
        if artifacts is None:
            staled = []
        else:
            mark_stages_stale = getattr(artifacts, "mark_stages_stale", None)
            if callable(mark_stages_stale):
                staled = await mark_stages_stale(run_id, stale_stages)
            else:
                # Older in-memory repository adapters expose only the
                # contiguous article-path operation. It is equivalent only
                # before routing or for ARTICLE; a brief must retain the
                # route-specific set above.
                mark_from_stage_stale = getattr(artifacts, "mark_from_stage_stale", None)
                if not callable(mark_from_stage_stale) or publication_kind not in (
                    None,
                    PublicationKind.ARTICLE,
                ):
                    raise AttributeError("production_artifacts.mark_stages_stale is required")
                staled = await mark_from_stage_stale(run_id, stage.value)

        await uow.production_runs.save(run)
        return SubjectProductionRetryResult(
            run=run,
            staled_artifacts=staled,
            previous_status=previous_status,
            previous_stage=previous_stage,
            old_generation=old_generation,
        )


_TERMINAL_STATUSES = {
    ProductionRunStatus.READY,
    ProductionRunStatus.NEEDS_REVIEW,
    ProductionRunStatus.FAILED,
    ProductionRunStatus.CANCELLED,
}


class ProductionBatchService:
    def __init__(
        self,
        uow_factory: ProductionUnitOfWorkFactory,
        pacing: ProductionPacingPolicy | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._pacing = pacing or ProductionPacingPolicy.zero()

    async def create(
        self,
        edition_id: UUID,
        subject_ids: list[UUID],
        *,
        idempotency_key: str,
        actor_id: str = "system",
        correlation_id: str = "-",
    ) -> ProductionBatchCreateResult:
        """Atomically create the batch, runs, snapshots and ordered items."""
        if not idempotency_key.strip():
            raise ProductionBatchConflictError("production_idempotency_key_required")
        if not subject_ids:
            raise ProductionBatchConflictError("production_subject_ids_required")
        if len(set(subject_ids)) != len(subject_ids):
            raise ProductionBatchConflictError("production_subject_ids_duplicate")
        fingerprint = production_batch_request_fingerprint(edition_id, subject_ids)
        async with self._uow_factory() as uow:
            edition = await uow.editions.get_for_update(edition_id)
            if edition is None:
                raise ProductionBatchConflictError("edition_not_found")
            if edition.state is EditionStatus.ARCHIVED:
                raise ProductionBatchConflictError("production_edition_archived")

            existing = await uow.edition_production_batches.get_by_idempotency_key(
                edition_id, idempotency_key
            )
            if existing is not None:
                if existing.request_fingerprint != fingerprint:
                    raise ProductionBatchConflictError("production_idempotency_conflict")
                return ProductionBatchCreateResult(existing, False)

            if await uow.edition_production_batches.get_active_for_edition(edition_id):
                raise ProductionBatchConflictError("production_batch_active")

            # Every validation and snapshot capture happens before the first
            # business write: one invalid Subject leaves no batch and no run.
            created_at = datetime.now(UTC)
            prepared: list[tuple[ProductionRun, ProductionInputSnapshot]] = []
            active_subjects: list[UUID] = []
            for subject_id in subject_ids:
                if await _lock_subject_run_creation(uow, subject_id) is not None:
                    active_subjects.append(subject_id)
                    continue
                prepared.append(
                    await _prepare_production_run(
                        uow,
                        edition_id=edition_id,
                        subject_id=subject_id,
                        created_at=created_at,
                    )
                )
            if active_subjects:
                raise ProductionBatchConflictError(
                    "production_subject_active", subject_ids=active_subjects
                )

            batch = EditionProductionBatch(
                edition_id=edition_id,
                status=ProductionBatchStatus.QUEUED,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                actor_id=actor_id,
                correlation_id=correlation_id,
                phase=ProductionBatchPhase.INITIAL,
                created_at=created_at,
            )
            # The payload order is the dispatch order; it is never re-sorted.
            items = [
                EditionProductionBatchItem(
                    batch_id=batch.id,
                    subject_id=run.subject_id,
                    production_run_id=run.id,
                    position=position,
                )
                for position, (run, _snapshot) in enumerate(prepared, start=1)
            ]
            await uow.edition_production_batches.add(batch)
            for run, snapshot in prepared:
                await uow.production_runs.add(run)
                await uow.production_input_snapshots.add(snapshot)
            await uow.edition_production_batch_items.append_many(items)
            await uow.commit()
            return ProductionBatchCreateResult(batch, True)

    async def cancel_batch_with_result(
        self,
        edition_id: UUID,
        batch_id: UUID,
        *,
        actor_id: str = "system",
        correlation_id: str = "-",
    ) -> EditionProductionCancellationResult:
        """Cancel one active batch and return its exact affected runs.

        The owning Edition is the serialization point for production start,
        handoff, and cancellation.  The exact batch is then re-read under
        lock, so an old batch ID cannot cancel a newer active batch.
        """
        async with self._uow_factory() as uow:
            editions = getattr(uow, "editions", None)
            if editions is None:
                raise ValueError("edition_repository_missing")

            edition = await editions.get_for_update(edition_id)
            if edition is None:
                raise EditionProductionBatchNotFoundError(str(edition_id))
            if edition.state is EditionStatus.ARCHIVED:
                raise ValueError("production_edition_archived")

            batch = await uow.edition_production_batches.get_for_update(batch_id)
            if batch is None:
                raise EditionProductionBatchNotFoundError(str(batch_id))
            if batch.edition_id != edition_id:
                raise EditionProductionBatchOwnershipError(
                    "Production batch does not belong to this edition"
                )

            active = await uow.edition_production_batches.get_active_for_edition(edition_id)
            if active is not None and active.id != batch.id:
                raise StaleEditionProductionBatchError(
                    "A newer production batch is active for this edition"
                )

            # A repeated request for the same current cancelled batch is an
            # idempotent success.  It must not repair or mutate anything else,
            # especially not a later batch.
            if batch.status is ProductionBatchStatus.CANCELLED:
                await uow.commit()
                return EditionProductionCancellationResult(
                    edition=edition,
                    batch=batch,
                    cancelled_runs=(),
                    changed=False,
                )

            # Check terminal status before touching any batch or run state.
            if batch.status in {
                ProductionBatchStatus.COMPLETED,
                ProductionBatchStatus.COMPLETED_WITH_ISSUES,
            }:
                batch.cancel()

            now = datetime.now(UTC)
            batch.cancel(now=now)
            await uow.edition_production_batches.save(batch)

            cancelled_runs: list[tuple[UUID, UUID]] = []
            items = await uow.edition_production_batch_items.list_for_batch(batch.id)
            for item in items:
                run = await uow.production_runs.get_for_update(item.production_run_id)
                if run is None:
                    raise ValueError("production_batch_run_missing")
                if run.edition_id != edition_id or run.subject_id != item.subject_id:
                    raise EditionProductionBatchOwnershipError(
                        "Production run does not belong to this batch"
                    )
                if run.status in {
                    ProductionRunStatus.QUEUED,
                    ProductionRunStatus.RUNNING,
                }:
                    run.mark_cancelled(now=now)
                    await uow.production_runs.save(run)
                    cancelled_runs.append((run.id, run.subject_id))

            await uow.commit()
            return EditionProductionCancellationResult(
                edition=edition,
                batch=batch,
                cancelled_runs=tuple(cancelled_runs),
                changed=True,
            )

    async def pause_batch_with_result(
        self,
        edition_id: UUID,
        batch_id: UUID,
        *,
        actor_id: str,
    ) -> EditionProductionBatchControlResult:
        async with self._uow_factory() as uow:
            edition = await uow.editions.get_for_update(edition_id)
            if edition is None:
                raise EditionProductionBatchNotFoundError(str(edition_id))
            if edition.state is EditionStatus.ARCHIVED:
                raise ValueError("production_edition_archived")

            batch = await uow.edition_production_batches.get_for_update(batch_id)
            if batch is None:
                raise EditionProductionBatchNotFoundError(str(batch_id))
            if batch.edition_id != edition_id:
                raise EditionProductionBatchOwnershipError(
                    "Production batch does not belong to this edition"
                )
            active = await uow.edition_production_batches.get_active_for_edition(edition_id)
            if active is not None and active.id != batch.id:
                raise StaleEditionProductionBatchError(
                    "A newer production batch is active for this edition"
                )

            changed = batch.pause(actor_id=actor_id)
            if changed:
                await uow.edition_production_batches.save(batch)
            await uow.commit()
            return EditionProductionBatchControlResult(edition, batch, changed)

    async def resume_batch_with_result(
        self,
        edition_id: UUID,
        batch_id: UUID,
    ) -> EditionProductionBatchControlResult:
        async with self._uow_factory() as uow:
            edition = await uow.editions.get_for_update(edition_id)
            if edition is None:
                raise EditionProductionBatchNotFoundError(str(edition_id))
            if edition.state is EditionStatus.ARCHIVED:
                raise ValueError("production_edition_archived")

            batch = await uow.edition_production_batches.get_for_update(batch_id)
            if batch is None:
                raise EditionProductionBatchNotFoundError(str(batch_id))
            if batch.edition_id != edition_id:
                raise EditionProductionBatchOwnershipError(
                    "Production batch does not belong to this edition"
                )
            active = await uow.edition_production_batches.get_active_for_edition(edition_id)
            if active is not None and active.id != batch.id:
                raise StaleEditionProductionBatchError(
                    "A newer production batch is active for this edition"
                )

            changed = batch.resume()
            if changed:
                await uow.edition_production_batches.save(batch)
            await uow.commit()
            return EditionProductionBatchControlResult(edition, batch, changed)

    async def _get_batch_for_update_in_lock_order(
        self,
        uow: ProductionUnitOfWork,
        batch_id: UUID,
    ) -> EditionProductionBatch:
        """Acquire Edition then batch, matching production cancellation."""
        probe = await uow.edition_production_batches.get(batch_id)
        if probe is None:
            raise ValueError(f"Batch {batch_id} not found")

        editions = getattr(uow, "editions", None)
        if editions is not None:
            edition = await editions.get_for_update(probe.edition_id)
            if edition is None:
                raise ValueError("edition_not_found")
            if edition.state is EditionStatus.ARCHIVED:
                raise ValueError("production_edition_archived")

        batch = await uow.edition_production_batches.get_for_update(batch_id)
        if batch is None:
            raise ValueError(f"Batch {batch_id} not found")
        return batch

    async def _start_next_in_uow(
        self,
        uow: ProductionUnitOfWork,
        batch: EditionProductionBatch,
        *,
        pace_subject: bool = False,
    ) -> ProductionRun | None:
        """Move the first queued subject of a batch to RUNNING.

        Runs inside the caller's transaction so the batch stays locked for the
        whole decision; the caller commits and dispatches afterwards.
        """
        items = await uow.edition_production_batch_items.list_for_batch(batch.id)
        if batch.status is ProductionBatchStatus.PAUSED:
            return None
        if batch.status is ProductionBatchStatus.CANCELLED:
            for item in items:
                run = await uow.production_runs.get_for_update(item.production_run_id)
                if run is not None and run.status is ProductionRunStatus.QUEUED:
                    run.mark_cancelled(now=datetime.now(UTC))
                    await uow.production_runs.save(run)
            return None
        for item in items:
            run = await uow.production_runs.get_for_update(item.production_run_id)
            if run is None:
                continue
            if run.status is ProductionRunStatus.RUNNING:
                # Already in flight: never dispatch a second job for it.
                return None
            if run.status is ProductionRunStatus.QUEUED:
                started_at = datetime.now(UTC)
                run.start_running(now=started_at)
                await uow.production_runs.save(run)
                if batch.status is ProductionBatchStatus.QUEUED:
                    batch.start(now=started_at)
                if pace_subject:
                    batch.schedule_next_dispatch(
                        started_at
                        + timedelta(
                            milliseconds=self._pacing.subject_delay_ms(sequence_index=item.position)
                        )
                    )
                if batch.status is ProductionBatchStatus.RUNNING:
                    await uow.edition_production_batches.save(batch)
                return run
        return None

    async def start_next(self, batch_id: UUID) -> ProductionRun | None:
        async with self._uow_factory() as uow:
            batch = await self._get_batch_for_update_in_lock_order(uow, batch_id)
            run = await self._start_next_in_uow(uow, batch)
            await uow.commit()
            return run

    async def on_subject_terminal(
        self,
        batch_id: UUID,
        run_id: UUID,
        *,
        actor_id: str = "system",
        correlation_id: str = "-",
    ) -> ProductionRun | None:
        """Hand the batch over after a subject reached a terminal state.

        Returns the run that was started, or None when the batch is finished.
        The caller dispatches the job outside this transaction.
        """
        async with self._uow_factory() as uow:
            batch = await self._get_batch_for_update_in_lock_order(uow, batch_id)

            item_for_run = await uow.edition_production_batch_items.get_by_run(run_id)
            if item_for_run is None or item_for_run.batch_id != batch.id:
                await uow.commit()
                return None

            started = await self._start_next_in_uow(uow, batch, pace_subject=True)
            if started is not None:
                await uow.commit()
                return started
            if batch.status is ProductionBatchStatus.CANCELLED:
                await uow.commit()
                return None

            items = await uow.edition_production_batch_items.list_for_batch(batch_id)
            all_runs = [await uow.production_runs.get(item.production_run_id) for item in items]
            active = next(
                (
                    run
                    for run in all_runs
                    if run is not None and run.status is ProductionRunStatus.RUNNING
                ),
                None,
            )
            if active is not None:
                await uow.commit()
                return active
            all_terminal = all(
                run is not None and run.status in _TERMINAL_STATUSES for run in all_runs
            )
            if all_terminal and batch.status in {
                ProductionBatchStatus.QUEUED,
                ProductionBatchStatus.RUNNING,
            }:
                recovery = (
                    await self._retry_next_recovery_in_uow(uow, batch, items)
                    if batch.phase is not ProductionBatchPhase.REVIEW
                    else None
                )
                if recovery is not None:
                    await uow.commit()
                    return recovery
                await self._finish_batch_in_uow(
                    uow,
                    batch,
                    items,
                )
            await uow.commit()
            return None

    async def _retry_next_recovery_in_uow(
        self,
        uow: ProductionUnitOfWork,
        batch: EditionProductionBatch,
        items: Sequence[EditionProductionBatchItem],
    ) -> ProductionRun | None:
        """Retry the first eligible terminal item, in editorial order."""
        for item in sorted(items, key=lambda candidate: candidate.position):
            run = await uow.production_runs.get(item.production_run_id)
            if run is None or not ProductionRecoveryPolicyV1.eligible(item, run):
                continue
            try:
                retried = await SubjectProductionService(
                    self._uow_factory
                )._retry_from_stage_in_uow(uow, run.id, run.current_stage, force_recompute=False)
            except ValueError as exc:
                # A policy-approved error can still lack the prerequisite
                # needed for its stage. It is not an automatic recovery case
                # in that state; leave it for manual review and continue.
                if str(exc) == "retry_prerequisite_missing":
                    continue
                raise
            item.auto_recovery_count += 1
            save_item = getattr(uow.edition_production_batch_items, "save", None)
            if save_item is not None:
                await save_item(item)
            if batch.phase is ProductionBatchPhase.INITIAL:
                batch.enter_recovery()
            # Une reprise automatique suit toujours un échec : elle mérite le
            # palier de repos long, jamais le simple jitter.
            batch.schedule_next_dispatch(
                datetime.now(UTC)
                + timedelta(
                    milliseconds=self._pacing.subject_delay_ms(
                        sequence_index=self._pacing.cooldown_every_n_subjects
                    )
                )
            )
            await uow.edition_production_batches.save(batch)
            return retried.run
        return None

    async def _finish_batch_in_uow(
        self,
        uow: ProductionUnitOfWork,
        batch: EditionProductionBatch,
        items: Sequence[EditionProductionBatchItem],
    ) -> None:
        runs = [await uow.production_runs.get(item.production_run_id) for item in items]
        has_non_ready = any(
            run is not None and run.status is not ProductionRunStatus.READY for run in runs
        )
        now = datetime.now(UTC)
        batch.enter_review()
        batch.finish(completed_with_issues=has_non_ready, now=now)
        await uow.edition_production_batches.save(batch)

    async def clear_next_dispatch(self, run_id: UUID) -> None:
        """Clear the persisted subject schedule when its worker starts."""
        async with self._uow_factory() as uow:
            item = await uow.edition_production_batch_items.get_by_run(run_id)
            if item is None:
                return
            batch = await self._get_batch_for_update_in_lock_order(uow, item.batch_id)
            batch.clear_next_dispatch()
            await uow.edition_production_batches.save(batch)
            await uow.commit()

    async def next_dispatch_delay_ms(self, batch_id: UUID) -> int:
        async with self._uow_factory() as uow:
            batch = await uow.edition_production_batches.get(batch_id)
            return self._pacing.delay_until(batch.next_dispatch_at if batch is not None else None)
