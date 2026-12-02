"""Canonical per-session host context for an operator prepare (M24-X1).

``HostSessionContextProvider`` (lot B) is the narrow seam between the 05B1
session service and the host supervisor: a prepare needs the workspace
identity, the handoff reference, the task's path/skill envelope, the session
budgets and the model alias the human chose.  This module is the real
implementation and builds **only from canonical records**:

* ``workspace_id`` — the 0019 ``workspace_bindings`` row for the investigation;
  no host path is ever read or produced;
* ``handoff`` — the persisted ``investigation_handoffs`` content version and
  SHA-256, checked to belong to the same task and investigation;
* ``lease_fence`` — the task row's current monotone fence;
* ``allowed_workspace_paths`` — the task's declared relative paths;
* ``skill_names`` — the ``autowork-*`` entries of the task's required
  capabilities; the supervisor additionally resolves them under its own
  read-only skills root, so this list is an allowlist, never a discovery;
* ``budgets`` — the approved G2 envelope bounds, clamped by server settings;
* ``model`` — the alias the verified human chose at open, validated here.

External model use is a G2 decision: without an approved envelope that allows
it (and outside TLP RED) the provider refuses with a typed session error, so
an operator session can never start under a disclosure policy the human did
not approve.  Nothing here contacts the host: the returned value is data the
adapter maps onto the typed wire contract.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from types import TracebackType
from typing import Protocol, Self, cast
from uuid import UUID

from cti_app.application.agentic_host_sessions import (
    HOST_MAX_ALLOWED_PATHS,
    HOST_MAX_SKILLS,
    HostBudgetV1,
    HostContextFileV1,
    HostContextPackV1,
    HostHandoffRefV1,
    HostSessionContextV1,
)
from cti_app.application.agentic_sessions import SessionError
from cti_app.application.investigation_handoff_brief import render_handoff_brief
from cti_app.application.investigation_persistence import (
    EvidenceObservationRepository,
    InvestigationEnvelopeRepository,
    InvestigationHandoffRepository,
    InvestigationTaskRepository,
    SampleAssociationRepository,
    WorkspaceBindingRepository,
    WorkspaceFileRevisionRepository,
    WorkspaceNoteAnnotationRepository,
)
from cti_app.application.persistence import (
    AnalystInvestigationRepository,
    BlobRepository,
    SampleRepository,
)
from cti_app.application.session_context_pack import (
    SESSION_CONTEXT_MAX_INVENTORY_SAMPLES,
    SESSION_CONTEXT_MAX_OBSERVATIONS,
    ContextObservationOmission,
    ContextSampleInventoryRow,
    ObservationPayloadReader,
    SessionContextPack,
    WorkspaceContentReader,
    build_session_context_pack,
    cited_observation_ids,
    select_linked_notes,
)
from cti_app.config import Settings
from cti_app.domain.agentic_operator import OperatorAdapterKind
from cti_app.domain.entities import Sample
from cti_app.domain.investigation import (
    BudgetDimension,
    EvidenceObservation,
    InvestigationEnvelope,
    SampleQualification,
    TLPLevel,
)
from cti_app.domain.investigation_task import TaskActorKind, TaskStatus
from cti_app.domain.workspace_path_policy import is_model_session_forbidden_workspace_path

# Bounds inherited from the host wire contract (§6) and the session defaults.
DEFAULT_SESSION_WALL_SECONDS = 3600
DEFAULT_MAX_INSTRUCTIONS = 64
MAX_HOST_OUTPUT_BYTES = 256 * 1024 * 1024
_SKILL_NAME_PATTERN = re.compile(r"^autowork-[a-z0-9][a-z0-9-]{0,63}$")
_MODEL_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
_SAMPLE_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ACTIVE_SESSION_TASK_STATUSES = frozenset(
    {TaskStatus.ASSIGNED, TaskStatus.RUNNING, TaskStatus.AWAITING_INPUT}
)
_SAMPLE_QUARANTINE_BUCKETS = frozenset({"samples-quarantine", "network-captures-quarantine"})
_GENERIC_MIME_TYPES = frozenset({"application/octet-stream", "binary/octet-stream"})
_SAMPLE_QUALIFICATION_ORDER: dict[SampleQualification, int] = {
    SampleQualification.CONFIRMED: 0,
    SampleQualification.RELATED: 1,
    SampleQualification.CANDIDATE: 2,
    SampleQualification.UNCERTAIN: 3,
    SampleQualification.REJECTED: 4,
}


class HostSessionContextError(SessionError):
    """A canonical context cannot be built; the session does not start."""

    code = "host_session_context_refused"
    status_code = 409


class HostSessionContextUnavailableError(HostSessionContextError):
    """The investigation has no bound workspace (host actions fail closed)."""

    code = "workspace_binding_missing"


class HostSessionContextForbiddenError(HostSessionContextError):
    """The G2 envelope does not authorize an external operator model."""

    code = "external_model_not_allowed"
    status_code = 403


class HostSessionContextUnitOfWork(Protocol):
    """The canonical stores one context resolution reads."""

    analyst_investigations: AnalystInvestigationRepository
    investigation_tasks: InvestigationTaskRepository
    investigation_handoffs: InvestigationHandoffRepository
    workspace_bindings: WorkspaceBindingRepository
    investigation_envelopes: InvestigationEnvelopeRepository
    workspace_file_revisions: WorkspaceFileRevisionRepository
    workspace_note_annotations: WorkspaceNoteAnnotationRepository
    evidence_observations: EvidenceObservationRepository
    # M25-F15: the bounded investigation inventory reads canonical sample
    # associations and blob descriptors (never sample bytes).  A unit of work
    # without these attributes still prepares; the inventory states that the
    # sample section is unavailable instead of failing closed.
    sample_associations: SampleAssociationRepository
    samples: SampleRepository
    blobs: BlobRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


class CanonicalHostSessionContextProvider:
    """Build the host prepare context from canonical rows only (never a path)."""

    def __init__(
        self,
        *,
        uow_factory: Callable[[], HostSessionContextUnitOfWork],
        settings: Settings,
        clock: Callable[[], datetime] | None = None,
        workspace_content: WorkspaceContentReader | None = None,
        artifact_reader: ObservationPayloadReader | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))
        # M25-F7b: the exact-bytes workspace read and the observation payload
        # read are host/store ports, not canonical writers.  A deployment that
        # does not wire them still prepares; the pack then states the omission.
        self._workspace_content = workspace_content
        self._artifact_reader = artifact_reader

    async def host_session_context(
        self,
        *,
        session_id: UUID,
        investigation_id: UUID,
        task_id: UUID,
        adapter_kind: OperatorAdapterKind,
        handoff_id: UUID,
        requested_model: str | None = None,
    ) -> HostSessionContextV1:
        if not isinstance(adapter_kind, OperatorAdapterKind):
            raise TypeError("adapter_kind must use OperatorAdapterKind")
        model = _model_alias(requested_model)
        async with self._uow_factory() as uow:
            if await uow.analyst_investigations.get(investigation_id) is None:
                raise HostSessionContextError(
                    f"investigation {investigation_id} does not exist",
                    details={"investigation_id": str(investigation_id)},
                )
            task = await uow.investigation_tasks.get(task_id)
            if task is None or task.investigation_id != investigation_id:
                raise HostSessionContextError(
                    f"task {task_id} is not part of investigation {investigation_id}",
                    details={"task_id": str(task_id)},
                )
            if task.assigned_actor_kind is not TaskActorKind.OPERATOR:
                raise HostSessionContextForbiddenError(
                    "an operator session requires a task assigned to an operator",
                    details={"task_id": str(task_id)},
                )
            if task.status not in _ACTIVE_SESSION_TASK_STATUSES:
                raise HostSessionContextError(
                    f"a {task.status.value} task cannot prepare an operator session",
                    details={"task_id": str(task_id), "status": task.status.value},
                )
            handoff = await uow.investigation_handoffs.get(handoff_id)
            if (
                handoff is None
                or handoff.handoff.task_id != str(task_id)
                or handoff.handoff.investigation_id != str(investigation_id)
            ):
                raise HostSessionContextError(
                    f"handoff {handoff_id} is not part of task {task_id}",
                    details={"handoff_id": str(handoff_id)},
                )
            binding = await uow.workspace_bindings.get_for_investigation(investigation_id)
            if binding is None:
                raise HostSessionContextUnavailableError(
                    "the investigation has no bound host workspace",
                    details={"investigation_id": str(investigation_id)},
                )
            envelope = await uow.investigation_envelopes.get(investigation_id)
            _require_external_model(envelope)
            assert envelope is not None  # narrowed by _require_external_model
            # M25-F7b: selection is canonical metadata only.  Content reads
            # (workspace exact bytes, observation payloads) happen after this
            # transaction closes and only after the disclosure gate above.
            revisions = await uow.workspace_file_revisions.list_for_workspace(
                binding.workspace_id
            )
            annotations = await uow.workspace_note_annotations.list_for_investigation(
                investigation_id
            )
            selection = select_linked_notes(
                task_id=task_id, revisions=revisions, annotations=annotations
            )
            citations = cited_observation_ids(handoff=handoff.handoff, task=task)
            observations, observation_omissions = await _resolve_citations(
                uow, citations, investigation_id
            )
            # M25-F15: an inventory of the investigation itself, independent of
            # what the handoff happened to cite.  Only canonical metadata rows
            # and blob descriptors are read here; byte content is never copied.
            inventory_observations = list(
                await uow.evidence_observations.list_for_investigation(investigation_id)
            )
            sample_inventory, sample_inventory_note = await _resolve_sample_inventory(
                uow, investigation_id=investigation_id, subject_id=binding.subject_id
            )
            workspace_id = binding.workspace_id
            handoff_domain = handoff.handoff
            handoff_content = handoff_domain.canonical_bytes.decode("utf-8")
            handoff_brief = render_handoff_brief(handoff_domain)
            lease_fence = task.lease_fence
            allowed_paths = task.allowed_workspace_paths
            capabilities = task.required_capabilities

        try:
            context_pack = await build_session_context_pack(
                workspace_id=workspace_id,
                task=task,
                handoff=handoff_domain,
                selection=selection,
                citations=citations,
                observations=observations,
                observation_omissions=observation_omissions,
                inventory_observations=inventory_observations,
                sample_inventory=sample_inventory,
                sample_inventory_note=sample_inventory_note,
                workspace_content=self._workspace_content,
                artifact_reader=self._artifact_reader,
            )
            return HostSessionContextV1(
                workspace_id=workspace_id,
                handoff=HostHandoffRefV1(
                    handoff_id=handoff_id,
                    version=handoff_domain.version,
                    sha256=handoff_domain.content_sha256,
                ),
                # M25-F6: the operator receives the canonical handoff, not
                # only its reference.  The bytes are the persisted row's
                # canonical form (already validated for D5 exclusions and
                # bounded at 512 KiB); the brief is a bounded readable view
                # of the same payload.  Neither is canonical evidence.
                handoff_content=handoff_content,
                handoff_brief=handoff_brief,
                context_pack=_wire_context_pack(context_pack),
                lease_fence=lease_fence,
                allowed_workspace_paths=_allowed_paths(allowed_paths),
                skill_names=_skill_names(capabilities),
                budgets=_session_budget(envelope, self._settings),
                model=model,
            )
        except ValueError as exc:
            raise HostSessionContextError(
                "the canonical session context is outside the host contract",
                details={"session_id": str(session_id)},
            ) from exc


async def _resolve_citations(
    uow: HostSessionContextUnitOfWork,
    citations: tuple[tuple[str, tuple[str, ...], str | None], ...],
    investigation_id: UUID,
) -> tuple[list[EvidenceObservation], list[ContextObservationOmission]]:
    """Resolve cited ids through canonical rows; never invent an observation.

    A non-UUID reference (a bare hash in a plan's ``start_evidence_refs``), a
    foreign or missing observation, and an id past the pack bound are explicit
    omissions the index renders by reference only.
    """
    observations: list[EvidenceObservation] = []
    omissions: list[ContextObservationOmission] = []
    seen: set[UUID] = set()
    for reference, _cited_by, _expected in citations:
        try:
            observation_id = UUID(reference)
        except ValueError:
            omissions.append(
                ContextObservationOmission(reference=reference, reason="not_an_observation_id")
            )
            continue
        if observation_id in seen:
            continue
        observation = await uow.evidence_observations.get(observation_id)
        if observation is None:
            omissions.append(
                ContextObservationOmission(
                    reference=reference, reason="observation_not_found"
                )
            )
            continue
        if observation.investigation_id != investigation_id:
            omissions.append(
                ContextObservationOmission(
                    reference=reference, reason="observation_not_in_investigation"
                )
            )
            continue
        if len(observations) >= SESSION_CONTEXT_MAX_OBSERVATIONS:
            omissions.append(
                ContextObservationOmission(
                    reference=reference, reason="over_observation_limit"
                )
            )
            continue
        observations.append(observation)
        seen.add(observation_id)
    return observations, omissions


async def _resolve_sample_inventory(
    uow: HostSessionContextUnitOfWork,
    *,
    investigation_id: UUID,
    subject_id: UUID,
) -> tuple[list[ContextSampleInventoryRow], str | None]:
    """Known samples of the investigation: metadata and availability only.

    Associates the investigation's canonical ``sample_associations`` rows with
    the subject's ``samples`` rows and their blob descriptors.  No sample byte
    is read: a descriptor only says whether the quarantine object exists and
    matches the association SHA-256.  A unit of work that does not expose the
    sample stores still prepares; the inventory then states the omission
    instead of failing the session.
    """
    association_repository = cast(
        SampleAssociationRepository | None, getattr(uow, "sample_associations", None)
    )
    sample_repository = cast(SampleRepository | None, getattr(uow, "samples", None))
    blob_repository = cast(BlobRepository | None, getattr(uow, "blobs", None))
    if association_repository is None or sample_repository is None:
        return [], (
            "Sample inventory unavailable: this context unit of work does not expose "
            "the canonical sample stores."
        )
    associations = await association_repository.list_for_investigation(investigation_id)
    if not associations:
        return [], None
    ordered = sorted(
        associations,
        key=lambda association: (
            _SAMPLE_QUALIFICATION_ORDER.get(association.qualification, 9),
            association.sample_sha256,
            str(association.id),
        ),
    )
    samples_by_sha: dict[str, list[Sample]] = {}
    for sample in await sample_repository.list_for_subject(subject_id):
        for candidate in (sample.expected_hash, sample.source_object_id):
            if candidate is None:
                continue
            key = candidate.casefold()
            if _SAMPLE_SHA256.fullmatch(key) is None:
                continue
            bucket = samples_by_sha.setdefault(key, [])
            if sample not in bucket:
                bucket.append(sample)
    for bucket in samples_by_sha.values():
        bucket.sort(key=lambda item: str(item.id))
    rows: list[ContextSampleInventoryRow] = []
    for association in ordered[:SESSION_CONTEXT_MAX_INVENTORY_SAMPLES]:
        sha256 = association.sample_sha256
        matching = samples_by_sha.get(sha256, [])
        state = _enum_value(matching[0].state) if matching else None
        source = (
            (matching[0].source_service or _enum_value(matching[0].origin_kind))
            if matching
            else None
        )
        bytes_state = "not acquired"
        byte_size: int | None = None
        mime_type: str | None = None
        if matching:
            if blob_repository is None:
                bytes_state = "unconfirmed"
            else:
                bytes_state = "not confirmed"
                for sample in matching:
                    record = await blob_repository.get(sample.blob_id)
                    if record is None:
                        continue
                    descriptor = record.descriptor
                    if descriptor.sha256 != sha256:
                        continue
                    if descriptor.logical_bucket not in _SAMPLE_QUARANTINE_BUCKETS:
                        continue
                    bytes_state = "available"
                    byte_size = descriptor.size
                    if descriptor.mime_type.casefold() not in _GENERIC_MIME_TYPES:
                        mime_type = descriptor.mime_type
                    break
        rows.append(
            ContextSampleInventoryRow(
                sha256=sha256,
                association_id=str(association.id),
                origin=association.origin.value,
                qualification=association.qualification.value,
                state=state,
                bytes_state=bytes_state,
                byte_size=byte_size,
                mime_type=mime_type,
                source=source,
            )
        )
    note = None
    if len(ordered) > len(rows):
        note = (
            f"{len(ordered) - len(rows)} further sample association(s) are omitted by the "
            f"sample bound ({SESSION_CONTEXT_MAX_INVENTORY_SAMPLES})."
        )
    return rows, note


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value))


def _wire_context_pack(pack: SessionContextPack) -> HostContextPackV1:
    return HostContextPackV1(
        pack_sha256=pack.pack_sha256,
        files=tuple(
            HostContextFileV1(path=document.path, sha256=document.sha256, content=document.content)
            for document in pack.documents
        ),
    )


def _require_external_model(envelope: InvestigationEnvelope | None) -> None:
    """G2 fail-closed: no approved envelope, no external operator model."""
    if envelope is None:
        raise HostSessionContextForbiddenError(
            "no approved G2 envelope authorizes external model use for this investigation"
        )
    if not envelope.disclosure.external_llm_allowed:
        raise HostSessionContextForbiddenError(
            "the approved G2 envelope does not allow external model use"
        )
    if envelope.disclosure.tlp is TLPLevel.RED:
        raise HostSessionContextForbiddenError(
            "a TLP RED investigation never reaches an external operator model"
        )


def _model_alias(requested_model: str | None) -> str | None:
    if requested_model is None:
        return None
    if not isinstance(requested_model, str):
        raise HostSessionContextError("the requested model alias must be a string")
    normalized = requested_model.strip()
    if not normalized:
        return None
    if _MODEL_ALIAS_PATTERN.fullmatch(normalized) is None:
        raise HostSessionContextError(
            "the requested model alias is outside the host session pattern",
            details={"model": normalized[:128]},
        )
    return normalized


def _allowed_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    model_paths = tuple(
        path for path in paths if not is_model_session_forbidden_workspace_path(path)
    )
    if len(model_paths) > HOST_MAX_ALLOWED_PATHS:
        raise HostSessionContextError(
            "the task declares more workspace paths than the host contract accepts",
            details={"count": str(len(model_paths))},
        )
    return model_paths


def _skill_names(capabilities: tuple[str, ...]) -> tuple[str, ...]:
    """Only the task's ``autowork-*`` capabilities become a skill allowlist."""
    names = sorted({name for name in capabilities if _SKILL_NAME_PATTERN.fullmatch(name)})
    if len(names) > HOST_MAX_SKILLS:
        raise HostSessionContextError(
            "the task declares more skills than the host contract accepts",
            details={"count": str(len(names))},
        )
    return tuple(names)


def _session_budget(envelope: InvestigationEnvelope, settings: Settings) -> HostBudgetV1:
    """Enforce the G2 time bound and the separate host output ceiling."""
    limits: Mapping[BudgetDimension, int] = envelope.budget.limits
    wall_seconds = _positive_limit(
        limits,
        BudgetDimension.TOOL_SECONDS,
        DEFAULT_SESSION_WALL_SECONDS,
        "the G2 envelope grants no operator session time",
    )
    output_ceiling = max(1, settings.m24_max_contribution_bytes)
    max_output_bytes = min(output_ceiling, MAX_HOST_OUTPUT_BYTES)
    return HostBudgetV1(
        wall_seconds=min(max(wall_seconds, 60), 24 * 60 * 60),
        max_output_bytes=max_output_bytes,
        max_instructions=DEFAULT_MAX_INSTRUCTIONS,
    )


def _positive_limit(
    limits: Mapping[BudgetDimension, int],
    dimension: BudgetDimension,
    default: int,
    refusal: str,
) -> int:
    value = limits.get(dimension)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HostSessionContextError(f"the G2 envelope bound {dimension.value} is invalid")
    if value == 0:
        raise HostSessionContextForbiddenError(refusal)
    return value


__all__ = [
    "CanonicalHostSessionContextProvider",
    "HostSessionContextError",
    "HostSessionContextForbiddenError",
    "HostSessionContextUnavailableError",
    "HostSessionContextUnitOfWork",
]
