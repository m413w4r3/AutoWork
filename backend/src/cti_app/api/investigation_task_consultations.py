"""Task-scoped Bridge consultations (M24.1 F4-D B3).

A verified human asks Bridge to interpret, critique or propose pivots for one
persisted task.  The route reuses the single ``advisor.consult`` path: it
assembles and sanitises a bounded, non-evidence ``task_context`` from the task
and its human contributions, invokes the advisor tool exactly once with a human
requester and ``context_task_id`` (migration 0028), then projects the persisted
ledger row.  It never writes a task status, a task result, a proof or a
decision. Its read-only preview builds the same final dossier under the same
disclosure gates, and the send request is bound to that preview's SHA-256.

The replay identity covers the incoming request, not the context derived from
the current task: a replay of the same key and body returns the recorded
consultation before any context rebuild or task-state gate, while another body
under the same key stays an ``idempotency_conflict``.

The orchestrator owns ``api/main.py``: this module only exports ``router``.
``application.investigation_task_context`` is shared with the optional
``context_task_id`` on ``POST /plans/request`` so both routes send the same
sanitised dossier.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from cti_app.api.investigation import (
    _composition_factory,
    _http_error,
    _require_verified_human_operator,
    _uow_factory,
)
from cti_app.application.investigation_advisor_tools import ADVISOR_SCHEMA_VERSION
from cti_app.application.investigation_consultations import (
    InvestigationConsultationV1,
    consultation_ledger,
)
from cti_app.application.investigation_persistence import VersionConflictError
from cti_app.application.investigation_state import InvestigationStateVersionConflict
from cti_app.application.investigation_task_context import (
    TaskBridgeDossierPreviewV1,
    TaskContextError,
    build_task_context,
    project_task_context_preview,
    task_context_arguments,
    task_context_preview_reference_values,
)
from cti_app.application.investigation_tools import ToolExecutionContext
from cti_app.application.operator_tool_invocation import (
    OperatorToolInvocationError,
    recorded_request_invocation,
)
from cti_app.domain.investigation import ToolInvocationActorKind, canonical_json_bytes

router = APIRouter(prefix="/api/investigations", tags=["investigation-task-consultations"])

_ADVISOR_TOOL_NAME = "advisor.consult"
_PURPOSE = "Demande humaine d'une consultation Bridge ciblée sur une tâche d'enquête (M24)."


class TaskConsultationRequestV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consultation_type: Literal["interpretation", "critique", "pivot_strategy"]
    question: str = Field(min_length=1, max_length=8_000)
    include_previous_consultation: bool = False
    previous_consultation_id: UUID | None = None
    anchor: str | None = Field(default=None, min_length=1, max_length=128)
    expected_working_state_version: int = Field(ge=1)
    expected_working_state_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_dossier_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class TaskConsultationResponseV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invocation_id: UUID
    invocation_status: str
    context_task_id: UUID
    task_context_sha256: str
    previewed_dossier_sha256: str
    error_code: str | None = None
    consultation: InvestigationConsultationV1


class TaskConsultationContextPreviewRequestV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consultation_type: Literal["interpretation", "critique", "pivot_strategy"]
    question: str = Field(min_length=1, max_length=8_000)
    include_previous_consultation: bool = False
    previous_consultation_id: UUID | None = None
    anchor: str | None = Field(default=None, min_length=1, max_length=128)


def _invocation_idempotency_prefix(investigation_id: UUID, idempotency_key: str) -> str:
    """The operation prefix the invocation service derives for one request key.

    A replay must rebuild the same arguments, so the optional previous
    consultation excludes the invocation produced by this very request.
    """
    digest = hashlib.sha256(f"{investigation_id}\0{idempotency_key}".encode()).hexdigest()
    return f"operator:{digest}:"


def _request_identity(
    task_id: UUID,
    payload: TaskConsultationRequestV1,
    question: str,
) -> dict[str, Any]:
    """The replay identity of one consultation body, independent of task state.

    The working-state version is already part of the invocation digest as the
    CAS precondition. The rebuilt dossier is bound by its expected SHA-256;
    derived task context remains outside the request identity so a replay of
    the same body returns the recorded consultation after task state moves.
    """
    return {
        "route": "investigation_task_consultation",
        "task_id": str(task_id),
        "consultation_type": payload.consultation_type,
        "question": question,
        "include_previous_consultation": payload.include_previous_consultation,
        "previous_consultation_id": (
            str(payload.previous_consultation_id)
            if payload.previous_consultation_id is not None
            else None
        ),
        "anchor": payload.anchor,
        "expected_working_state_sha256": payload.expected_working_state_sha256,
        "expected_dossier_sha256": payload.expected_dossier_sha256,
    }


async def _projected_consultation(
    uow: Any,
    factory: Any,
    investigation_id: UUID,
    task_id: UUID,
    invocation_id: UUID,
) -> InvestigationConsultationV1:
    entries = await consultation_ledger(uow, factory.artifact_store).list_for_investigation(
        investigation_id, context_task_id=task_id
    )
    entry = next((item for item in entries if item.invocation_id == invocation_id), None)
    if entry is None:
        raise _http_error(409, "task_consultation_not_projected")
    return entry


@router.post(
    "/{investigation_id}/tasks/{task_id}/consultations",
    response_model=TaskConsultationResponseV1,
)
async def request_task_consultation(
    investigation_id: UUID,
    task_id: UUID,
    payload: TaskConsultationRequestV1,
    request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
) -> TaskConsultationResponseV1:
    identity = await _require_verified_human_operator(request)
    factory = _composition_factory(request)
    question = payload.question.strip()
    if not question:
        raise _http_error(422, "task_consultation_question_required")
    async with _uow_factory(request)() as uow:
        investigation = await uow.analyst_investigations.get(investigation_id)
        if investigation is None:
            raise _http_error(404, "investigation_not_found")
        task = await uow.investigation_tasks.get(task_id)
        if task is None or task.investigation_id != investigation_id:
            raise _http_error(404, "task_not_found")
        request_identity = _request_identity(task.id, payload, question)
        try:
            recorded = await recorded_request_invocation(
                uow.tool_invocations,
                investigation_id=investigation_id,
                tool_name=_ADVISOR_TOOL_NAME,
                schema_version=ADVISOR_SCHEMA_VERSION,
                purpose=_PURPOSE,
                expected_version=payload.expected_working_state_version,
                idempotency_key=idempotency_key,
                request=request_identity,
            )
        except OperatorToolInvocationError as exc:
            raise _http_error(exc.status_code, exc.code, details=exc.details) from exc
        if recorded is not None:
            # A replay returns the recorded result before any gate on the
            # current task: the request, not the task it referred to, owns it.
            recorded_context = recorded.normalized_parameters.get("task_context")
            if not isinstance(recorded_context, Mapping) or not recorded_context:
                raise _http_error(409, "task_consultation_not_projected")
            consultation = await _projected_consultation(
                uow, factory, investigation_id, task.id, recorded.id
            )
            await uow.commit()
            return TaskConsultationResponseV1(
                invocation_id=recorded.id,
                invocation_status=recorded.status.value,
                context_task_id=task.id,
                task_context_sha256=hashlib.sha256(
                    canonical_json_bytes(recorded_context)
                ).hexdigest(),
                previewed_dossier_sha256=payload.expected_dossier_sha256,
                consultation=consultation,
            )
        if task.is_terminal:
            # A consultation never revives a terminal task; it is only context.
            raise _http_error(422, "task_consultation_task_terminal")
        idempotency_prefix = _invocation_idempotency_prefix(investigation_id, idempotency_key)
        try:
            task_context = await build_task_context(
                uow=uow,
                task=task,
                factory=factory,
                investigation=investigation,
                include_previous_consultation=(
                    payload.include_previous_consultation
                    or payload.previous_consultation_id is not None
                ),
                previous_consultation_id=payload.previous_consultation_id,
                anchor=payload.anchor,
                idempotency_prefix=idempotency_prefix,
            )
        except TaskContextError as exc:
            raise _http_error(422, exc.code) from exc
        if task_context.context is None or task_context.sha256 is None:
            raise _http_error(422, "task_consultation_context_invalid")
        arguments = {
            "consultation_type": payload.consultation_type,
            "question": question,
            "expected_dossier_sha256": payload.expected_dossier_sha256,
            **task_context_arguments(task_context),
        }
        composition = factory.build(uow, investigation_id, operator_mode=True)
        try:
            invocation_result = await composition.operator_tool_invocations.invoke(
                tool_name=_ADVISOR_TOOL_NAME,
                schema_version=ADVISOR_SCHEMA_VERSION,
                arguments=arguments,
                purpose=_PURPOSE,
                expected_version=payload.expected_working_state_version,
                expected_sha256=payload.expected_working_state_sha256,
                idempotency_key=idempotency_key,
                actor_id=identity.actor_id,
                requester_actor_kind=ToolInvocationActorKind.HUMAN,
                context_task_id=task.id,
                request_identity=request_identity,
            )
        except OperatorToolInvocationError as exc:
            raise _http_error(exc.status_code, exc.code, details=exc.details) from exc
        except (VersionConflictError, InvestigationStateVersionConflict) as exc:
            raise _http_error(409, "stale_working_state") from exc
        entry = await _projected_consultation(
            uow, factory, investigation_id, task.id, invocation_result.invocation.id
        )
        await uow.commit()
        return TaskConsultationResponseV1(
            invocation_id=invocation_result.invocation.id,
            invocation_status=invocation_result.invocation.status.value,
            context_task_id=task.id,
            task_context_sha256=task_context.sha256,
            previewed_dossier_sha256=payload.expected_dossier_sha256,
            error_code=invocation_result.error_code,
            consultation=entry,
        )


@router.post(
    "/{investigation_id}/tasks/{task_id}/consultations/preview",
    response_model=TaskBridgeDossierPreviewV1,
)
async def preview_task_consultation_context(
    investigation_id: UUID,
    task_id: UUID,
    payload: TaskConsultationContextPreviewRequestV1,
    request: Request,
) -> TaskBridgeDossierPreviewV1:
    """Project the exact advisor dossier inputs without creating an invocation."""
    await _require_verified_human_operator(request)
    question = payload.question.strip()
    if not question:
        raise _http_error(422, "task_consultation_question_required")
    factory = _composition_factory(request)
    async with _uow_factory(request)() as uow:
        investigation = await uow.analyst_investigations.get(investigation_id)
        if investigation is None:
            raise _http_error(404, "investigation_not_found")
        task = await uow.investigation_tasks.get(task_id)
        if task is None or task.investigation_id != investigation_id:
            raise _http_error(404, "task_not_found")
        if task.is_terminal:
            return TaskBridgeDossierPreviewV1(
                status="blocked",
                blocking_reason="task_consultation_task_terminal",
            )
        try:
            bundle = await build_task_context(
                uow=uow,
                task=task,
                factory=factory,
                investigation=investigation,
                include_previous_consultation=(
                    payload.include_previous_consultation
                    or payload.previous_consultation_id is not None
                ),
                previous_consultation_id=payload.previous_consultation_id,
                anchor=payload.anchor,
            )
        except TaskContextError as exc:
            raise _http_error(422, exc.code) from exc
        composition = factory.build(uow, investigation_id, operator_mode=True)
        advisor_tool = getattr(composition, "advisor_tool", None)
        if advisor_tool is None or not callable(getattr(advisor_tool, "preview_dossier", None)):
            task_preview = project_task_context_preview(bundle, mask_all_references=True)
            return TaskBridgeDossierPreviewV1(
                status="unavailable",
                task_context_sha256=task_preview.task_context_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                blocking_reason="advisor_tool_unavailable",
            )
        invocation_service = getattr(composition, "operator_tool_invocations", None)
        envelope_repository = getattr(uow, "investigation_envelopes", None)
        envelope_getter = getattr(envelope_repository, "get", None)
        envelope = await envelope_getter(investigation_id) if callable(envelope_getter) else None
        if envelope is None:
            task_preview = project_task_context_preview(bundle, mask_all_references=True)
            return TaskBridgeDossierPreviewV1(
                status="unavailable",
                task_context_sha256=task_preview.task_context_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                blocking_reason="advisor_envelope_unavailable",
            )
        restricted_reference_resolver = getattr(
            advisor_tool, "restricted_task_context_reference_values", None
        )
        if not callable(restricted_reference_resolver):
            task_preview = project_task_context_preview(bundle, mask_all_references=True)
            return TaskBridgeDossierPreviewV1(
                status="unavailable",
                task_context_sha256=task_preview.task_context_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                blocking_reason="advisor_sample_disclosure_policy_unavailable",
            )
        try:
            restricted_references = await restricted_reference_resolver(
                investigation_id,
                investigation.subject_id,
                envelope,
                task_context_preview_reference_values(bundle),
            )
        except Exception:
            task_preview = project_task_context_preview(bundle, mask_all_references=True)
            return TaskBridgeDossierPreviewV1(
                status="blocked",
                task_context_sha256=task_preview.task_context_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                blocking_reason="sample_disclosure_policy_unavailable",
            )
        task_preview = project_task_context_preview(
            bundle, restricted_references=restricted_references
        )
        snapshot = await factory.article_snapshots.resolve(investigation.synthesis_artifact_id)
        disclosure_check = getattr(invocation_service, "bridge_advisor_disclosure_allowed", None)
        if not callable(disclosure_check):
            return TaskBridgeDossierPreviewV1(
                status="unavailable",
                task_context_sha256=task_preview.task_context_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                blocking_reason="advisor_disclosure_policy_unavailable",
            )
        try:
            disclosure_allowed = await disclosure_check(snapshot, envelope)
        except Exception:
            return TaskBridgeDossierPreviewV1(
                status="unavailable",
                task_context_sha256=task_preview.task_context_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                blocking_reason="advisor_disclosure_policy_unavailable",
            )
        if not disclosure_allowed:
            return TaskBridgeDossierPreviewV1(
                status="blocked",
                task_context_sha256=task_preview.task_context_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                blocking_reason="external_llm_disclosure_denied",
            )
        budget = envelope.budget
        arguments = {
            "consultation_type": payload.consultation_type,
            "question": question,
            **task_context_arguments(bundle),
        }
        tool_context = ToolExecutionContext(
            investigation_id=investigation_id,
            envelope=envelope,
            budget=budget,
            idempotency_key=f"task-preview:{uuid4().hex}",
            available_capabilities=frozenset(getattr(composition, "available_capabilities", ())),
            unavailable_tool_reasons=getattr(composition, "unavailable_tool_reasons", {}),
        )
        result = await advisor_tool.preview_dossier(arguments, tool_context)
        output = result.output
        dossier_preview = output.get("dossier_preview")
        dossier_sha256 = output.get("dossier_sha256")
        if (
            isinstance(dossier_preview, Mapping)
            and isinstance(dossier_sha256, str)
            and len(dossier_sha256) == 64
        ):
            return TaskBridgeDossierPreviewV1(
                status="ready",
                task_context_sha256=task_preview.task_context_sha256,
                dossier_sha256=dossier_sha256,
                included=task_preview.included,
                omitted=task_preview.omitted,
                dossier_included=tuple(dossier_preview.get("included", ())),
                dossier_omitted=tuple(dossier_preview.get("omitted", ())),
            )
        status = (
            "blocked"
            if result.status.value in {"policy_denied", "failed"}
            or output.get("advisor_status")
            in {
                "disclosure_restricted",
                "g2_bridge_budget_exhausted",
                "policy_denied",
                "refused",
                "technical_blocked",
            }
            else "unavailable"
        )
        raw_reason = output.get("failure_reason", output.get("advisor_status", result.error_code))
        blocking_reason = (
            raw_reason
            if isinstance(raw_reason, str)
            and len(raw_reason) <= 96
            and raw_reason.replace("_", "").isalnum()
            else result.error_code
        )
        return TaskBridgeDossierPreviewV1(
            status=status,
            task_context_sha256=task_preview.task_context_sha256,
            included=task_preview.included,
            omitted=task_preview.omitted,
            blocking_reason=blocking_reason,
        )


__all__ = ["router"]
