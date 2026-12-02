"""Bounded task context of a human Bridge consultation (M24.1 F4-D B2/B3).

The task consultation route and the optional ``context_task_id`` of
``POST /plans/request`` send the same dossier.  It is assembled from the
persisted task and its human contributions, then sanitised here -- before the
operator payload guard runs -- so a credential-like field is omitted with an
observable ``task_context_field_omitted_sensitive`` warning instead of failing
the whole consultation.  The announced ``task_context_sha256`` and the
invocation arguments are both the sanitised object.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from cti_app.application.investigation_advisor_tools import (
    TASK_CONTEXT_WARNINGS_ARGUMENT,
    sanitize_advisor_task_context,
)
from cti_app.application.investigation_consultations import (
    MAX_CONSULTATION_RESPONSE_BYTES,
    ConsultationResponseError,
    consultation_ledger,
    read_consultation_response,
)
from cti_app.domain.investigation import canonical_json_bytes
from cti_app.domain.investigation_task import InvestigationTaskV1


class TaskContextError(ValueError):
    """A requested task context cannot be assembled for this investigation."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class TaskContextBundle:
    """The sanitised context, its observable warnings and its announced hash."""

    context: dict[str, Any] | None
    warnings: tuple[dict[str, str], ...] = ()
    sha256: str | None = None


class TaskContextPreviewReferenceV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    identifier: str | None = Field(default=None, max_length=512)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class TaskContextPreviewGroupV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    category: str = Field(min_length=1, max_length=64)
    count: int = Field(ge=0)
    references: tuple[TaskContextPreviewReferenceV1, ...] = ()
    identifiers_masked: int = Field(default=0, ge=0)


class TaskContextPreviewOmissionV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str = Field(min_length=1, max_length=128)
    reason_code: str = Field(min_length=1, max_length=96)
    count: int = Field(default=1, ge=1)
    reason: str = Field(min_length=1, max_length=512)


class TaskContextPreviewV1(BaseModel):
    """Safe display projection of the exact sanitized task-context argument.

    This is deliberately not the final Bridge prompt or its dossier manifest;
    the advisor tool builds those later under its disclosure gates.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["task_context_only"] = "task_context_only"
    task_context_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    included: tuple[TaskContextPreviewGroupV1, ...] = ()
    omitted: tuple[TaskContextPreviewOmissionV1, ...] = ()


class TaskBridgeDossierPreviewReferenceV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    identifier: str = Field(min_length=1, max_length=128)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    alias: str | None = Field(default=None, pattern=r"^E[1-9][0-9]{0,5}$")


class TaskBridgeDossierPreviewOmissionV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    identifier: str | None = Field(default=None, max_length=128)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reason_code: str = Field(min_length=1, max_length=96)
    reason: str = Field(min_length=1, max_length=512)
    count: int = Field(default=1, ge=1)


class TaskBridgeDossierPreviewV1(BaseModel):
    """Safe display projection of the final advisor dossier for one task ask."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["bridge_dossier"] = "bridge_dossier"
    status: Literal["ready", "blocked", "unavailable"]
    task_context_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    dossier_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    included: tuple[TaskContextPreviewGroupV1, ...] = ()
    omitted: tuple[TaskContextPreviewOmissionV1, ...] = ()
    dossier_included: tuple[TaskBridgeDossierPreviewReferenceV1, ...] = ()
    dossier_omitted: tuple[TaskBridgeDossierPreviewOmissionV1, ...] = ()
    blocking_reason: str | None = Field(default=None, max_length=96)


def _preview_omission_field(field: str) -> str:
    """Keep user-controlled nested keys out of omission labels."""
    prefix = "task_context."
    root = field.removeprefix(prefix).split(".", 1)[0]
    allowed = {
        "investigation_id",
        "task_id",
        "task_key",
        "title",
        "question",
        "objective",
        "status",
        "priority",
        "claim_refs",
        "evidence_refs",
        "sample_refs",
        "expected_outputs",
        "result_refs",
        "assigned_actor",
        "human_contributions",
        "previous_consultation",
        "editorial_anchor",
    }
    return f"{prefix}{root}" if field.startswith(prefix) and root in allowed else "task_context"


def task_context_preview_reference_values(bundle: TaskContextBundle) -> tuple[str, ...]:
    """Collect only identifier and digest fields needed for preview redaction."""
    context = bundle.context or {}
    values: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str):
            values.append(value)

    for field in ("claim_refs", "evidence_refs", "sample_refs"):
        refs = context.get(field)
        if isinstance(refs, (tuple, list)):
            for value in refs:
                add(value)
    for field, keys in (
        (
            "result_refs",
            ("id", "revision_id", "source_id", "sha256", "file_sha256", "content_sha256"),
        ),
        ("human_contributions", ("id", "file_sha256")),
        ("previous_consultation", ("invocation_id", "output_sha256")),
        ("editorial_anchor", ("anchor", "text_sha256")),
    ):
        entries = context.get(field)
        if isinstance(entries, dict):
            entries = (entries,)
        if not isinstance(entries, (tuple, list)):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                for key in keys:
                    add(entry.get(key))
    return tuple(dict.fromkeys(values))


def project_task_context_preview(
    bundle: TaskContextBundle,
    *,
    restricted_references: Collection[str] = (),
    mask_all_references: bool = False,
) -> TaskContextPreviewV1:
    """Project context refs while hiding sample aliases and restricted identifiers."""
    context = bundle.context or {}
    included: list[TaskContextPreviewGroupV1] = []
    restricted_values = {item.casefold() for item in restricted_references}
    restricted_omission_counts: dict[str, int] = {}
    raw_sample_refs = context.get("sample_refs")
    sample_aliases = (
        {item for item in raw_sample_refs if isinstance(item, str)}
        if isinstance(raw_sample_refs, (tuple, list))
        else set()
    )

    def add_string_refs(field: str, *, mask_identifiers: bool = False) -> None:
        value = context.get(field)
        if not isinstance(value, (tuple, list)) or not value:
            return
        references = (
            ()
            if mask_identifiers
            else tuple(
                TaskContextPreviewReferenceV1(identifier=item)
                for item in value
                if isinstance(item, str)
            )
        )
        included.append(
            TaskContextPreviewGroupV1(
                category=field,
                count=len(value),
                references=references,
                identifiers_masked=len(value) if mask_identifiers else 0,
            )
        )

    add_string_refs("claim_refs")
    add_string_refs("evidence_refs")
    # Sample refs may be aliases or hashes covered by a sample-level
    # restriction. The generic task-context builder does not resolve that
    # policy, so never echo these values in a human-facing projection.
    add_string_refs("sample_refs", mask_identifiers=True)
    expected_outputs = context.get("expected_outputs")
    if isinstance(expected_outputs, (tuple, list)) and expected_outputs:
        included.append(
            TaskContextPreviewGroupV1(category="expected_outputs", count=len(expected_outputs))
        )

    result_refs = context.get("result_refs")
    if isinstance(result_refs, (tuple, list)) and result_refs:
        result_references: list[TaskContextPreviewReferenceV1] = []
        masked_result_refs = 0
        for item in result_refs:
            if not isinstance(item, dict):
                continue
            sample_kind = isinstance(item.get("kind"), str) and item["kind"].casefold() in {
                "sample",
                "sample_ref",
                "sample_reference",
            }
            sample_alias_match = any(
                item.get(key) in sample_aliases
                for key in (
                    "id",
                    "revision_id",
                    "source_id",
                    "sha256",
                    "file_sha256",
                    "content_sha256",
                )
                if isinstance(item.get(key), str)
            )
            restricted_match = any(
                isinstance(item.get(key), str) and item[key].casefold() in restricted_values
                for key in (
                    "id",
                    "revision_id",
                    "source_id",
                    "sha256",
                    "file_sha256",
                    "content_sha256",
                )
            )
            if sample_kind or sample_alias_match or restricted_match or mask_all_references:
                masked_result_refs += 1
                result_references.append(TaskContextPreviewReferenceV1())
                if restricted_match:
                    restricted_omission_counts["result_refs"] = (
                        restricted_omission_counts.get("result_refs", 0) + 1
                    )
                continue
            result_references.append(
                TaskContextPreviewReferenceV1(
                    identifier=next(
                        (
                            item[key]
                            for key in ("id", "revision_id", "source_id")
                            if isinstance(item.get(key), str)
                        ),
                        None,
                    ),
                    sha256=next(
                        (
                            item[key]
                            for key in ("sha256", "file_sha256", "content_sha256")
                            if isinstance(item.get(key), str)
                            and len(item[key]) == 64
                            and all(char in "0123456789abcdef" for char in item[key])
                        ),
                        None,
                    ),
                )
            )
        included.append(
            TaskContextPreviewGroupV1(
                category="result_refs",
                count=len(result_refs),
                references=tuple(result_references),
                identifiers_masked=masked_result_refs,
            )
        )

    contributions = context.get("human_contributions")
    if isinstance(contributions, (tuple, list)) and contributions:
        included.append(
            TaskContextPreviewGroupV1(
                category="human_contributions",
                count=len(contributions),
                references=tuple(
                    TaskContextPreviewReferenceV1(
                        identifier=item.get("id") if isinstance(item.get("id"), str) else None,
                        sha256=(
                            item.get("file_sha256")
                            if isinstance(item.get("file_sha256"), str)
                            else None
                        ),
                    )
                    for item in contributions
                    if isinstance(item, dict)
                ),
            )
        )

    previous = context.get("previous_consultation")
    if isinstance(previous, dict):
        included.append(
            TaskContextPreviewGroupV1(
                category="previous_consultation",
                count=1,
                references=(
                    TaskContextPreviewReferenceV1(
                        identifier=(
                            previous.get("invocation_id")
                            if isinstance(previous.get("invocation_id"), str)
                            else None
                        ),
                        sha256=(
                            previous.get("output_sha256")
                            if isinstance(previous.get("output_sha256"), str)
                            else None
                        ),
                    ),
                ),
            )
        )

    anchor = context.get("editorial_anchor")
    if isinstance(anchor, dict):
        included.append(
            TaskContextPreviewGroupV1(
                category="editorial_anchor",
                count=1,
                references=(
                    TaskContextPreviewReferenceV1(
                        identifier=(
                            anchor.get("anchor") if isinstance(anchor.get("anchor"), str) else None
                        ),
                        sha256=(
                            anchor.get("text_sha256")
                            if isinstance(anchor.get("text_sha256"), str)
                            else None
                        ),
                    ),
                ),
            )
        )

    omission_counts: dict[tuple[str, str, str], int] = {}
    for warning in bundle.warnings:
        if not all(isinstance(warning.get(key), str) for key in ("field", "code", "detail_safe")):
            continue
        key = (
            _preview_omission_field(warning["field"]),
            warning["code"],
            warning["detail_safe"],
        )
        omission_counts[key] = omission_counts.get(key, 0) + 1
    restricted_reason = (
        "Identifiant ou SHA-256 masqué, car la référence est liée à un échantillon dont "
        "la divulgation est restreinte par G2/TLP ou la licence."
    )
    for category, count in restricted_omission_counts.items():
        key = (
            _preview_omission_field(f"task_context.{category}"),
            "sample_disclosure_restricted",
            restricted_reason,
        )
        omission_counts[key] = omission_counts.get(key, 0) + count
    safe_included: list[TaskContextPreviewGroupV1] = []
    for group in included:
        safe_references: list[TaskContextPreviewReferenceV1] = []
        identifiers_masked = group.identifiers_masked
        for reference in group.references:
            restricted_match = any(
                isinstance(value, str) and value.casefold() in restricted_values
                for value in (reference.identifier, reference.sha256)
            )
            sample_alias_match = (
                reference.identifier in sample_aliases or reference.sha256 in sample_aliases
            )
            if restricted_match:
                restricted_omission_counts[group.category] = (
                    restricted_omission_counts.get(group.category, 0) + 1
                )
            if restricted_match or sample_alias_match or mask_all_references:
                safe_references.append(TaskContextPreviewReferenceV1())
                identifiers_masked += 1
            else:
                safe_references.append(reference)
        safe_included.append(
            TaskContextPreviewGroupV1(
                category=group.category,
                count=group.count,
                references=tuple(safe_references),
                identifiers_masked=identifiers_masked,
            )
        )
    # References emitted by non-string groups (for example contributions and
    # result refs) are also subject to the canonical restriction result.
    for category, count in restricted_omission_counts.items():
        key = (
            _preview_omission_field(f"task_context.{category}"),
            "sample_disclosure_restricted",
            restricted_reason,
        )
        omission_counts[key] = max(omission_counts.get(key, 0), count)
    omitted = tuple(
        TaskContextPreviewOmissionV1(
            field=field,
            reason_code=reason_code,
            count=count,
            reason=reason,
        )
        for (field, reason_code, reason), count in sorted(omission_counts.items())
    )
    return TaskContextPreviewV1(
        task_context_sha256=bundle.sha256,
        included=tuple(safe_included),
        omitted=omitted,
    )


def _task_contributions(contributions: Any, task_id: Any) -> list[dict[str, str]]:
    rows = [
        {
            "id": str(item.id),
            "category": item.category.value,
            "file_relpath": item.file_relpath,
            "file_sha256": item.file_sha256,
            "origin": item.origin.value,
            "import_status": item.import_status.value,
        }
        for item in contributions
        if item.task_id == task_id
    ]
    # The invocation payload is idempotent: keep the list order deterministic.
    return sorted(rows, key=lambda row: (row["id"],))


async def _editorial_anchor(
    factory: Any,
    investigation: Any,
    anchor: str,
) -> dict[str, str]:
    """Resolve one canonical publication anchor to its bounded excerpt.

    The article snapshot exposes the renderable anchors with a bounded excerpt;
    ``text_sha256`` identifies the exact excerpt transmitted to Bridge.
    """
    snapshot = await factory.article_snapshots.resolve(investigation.synthesis_artifact_id)
    entry = next(
        (item for item in snapshot.article.publication_anchors if item.anchor == anchor),
        None,
    )
    if entry is None:
        raise TaskContextError("task_consultation_anchor_invalid")
    excerpt = entry.excerpt
    return {
        "anchor": entry.anchor,
        "excerpt": excerpt,
        "text_sha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
    }


async def assemble_task_context(
    *,
    uow: Any,
    task: InvestigationTaskV1,
    factory: Any,
    investigation: Any,
    include_previous_consultation: bool = False,
    previous_consultation_id: UUID | None = None,
    anchor: str | None = None,
    idempotency_prefix: str | None = None,
) -> dict[str, Any]:
    """Assemble the bounded non-evidence context of one human task request."""
    contributions = await uow.work_contributions.list_for_investigation(task.investigation_id)
    context: dict[str, Any] = {
        "investigation_id": str(task.investigation_id),
        "task_id": str(task.id),
        "task_key": task.task_key,
        "title": task.title,
        "question": task.question,
        "objective": task.objective,
        "status": task.status.value,
        "priority": task.priority.value,
        "claim_refs": list(task.claim_refs),
        "evidence_refs": list(task.evidence_refs),
        "sample_refs": list(task.sample_refs),
        "expected_outputs": list(task.expected_outputs),
        "result_refs": [dict(item) for item in task.result_refs],
        "human_contributions": _task_contributions(contributions, task.id),
    }
    if task.assigned_actor_kind is not None:
        context["assigned_actor"] = {
            "kind": task.assigned_actor_kind.value,
            "actor_id": task.assigned_actor_id,
        }
    if include_previous_consultation or previous_consultation_id is not None:
        entries = await consultation_ledger(uow, factory.artifact_store).list_for_investigation(
            task.investigation_id, context_task_id=task.id
        )
        prior = [
            entry
            for entry in entries
            if idempotency_prefix is None or not entry.operation_key.startswith(idempotency_prefix)
        ]
        selected = (
            next(
                (entry for entry in prior if entry.invocation_id == previous_consultation_id),
                None,
            )
            if previous_consultation_id is not None
            else (prior[-1] if prior else None)
        )
        if previous_consultation_id is not None and selected is None:
            raise TaskContextError("task_consultation_previous_not_found")
        if selected is not None:
            previous: dict[str, Any] = {
                "invocation_id": str(selected.invocation_id),
                "type": selected.consultation_type,
                "question": selected.question,
                "output_sha256": selected.output_sha256,
                "parse_status": selected.parse_status.value,
                "advisory_only": selected.advisory_only,
                "is_evidence": False,
            }
            if selected.response_observation_id is not None and selected.readable:
                try:
                    response = await read_consultation_response(
                        investigation_id=task.investigation_id,
                        invocation_id=selected.invocation_id,
                        invocations=uow.tool_invocations,
                        observations=uow.evidence_observations,
                        artifact_store=factory.artifact_store,
                        max_text_bytes=MAX_CONSULTATION_RESPONSE_BYTES,
                    )
                except ConsultationResponseError as exc:
                    if previous_consultation_id is not None:
                        raise TaskContextError(
                            "task_consultation_previous_response_unavailable"
                        ) from exc
                else:
                    previous["response_text"] = response.text
                    previous["response_text_truncated"] = response.text_truncated
            elif previous_consultation_id is not None:
                raise TaskContextError("task_consultation_previous_response_unavailable")
            context["previous_consultation"] = previous
    if anchor is not None:
        context["editorial_anchor"] = await _editorial_anchor(factory, investigation, anchor)
    return context


async def build_task_context(
    *,
    uow: Any,
    task: InvestigationTaskV1,
    factory: Any,
    investigation: Any,
    include_previous_consultation: bool = False,
    previous_consultation_id: UUID | None = None,
    anchor: str | None = None,
    idempotency_prefix: str | None = None,
) -> TaskContextBundle:
    """Assemble and sanitise the task context the invocation will carry."""
    raw = await assemble_task_context(
        uow=uow,
        task=task,
        factory=factory,
        investigation=investigation,
        include_previous_consultation=include_previous_consultation,
        previous_consultation_id=previous_consultation_id,
        anchor=anchor,
        idempotency_prefix=idempotency_prefix,
    )
    warnings: list[dict[str, str]] = []
    context = sanitize_advisor_task_context(
        raw, investigation_id=task.investigation_id, warnings=warnings
    )
    return TaskContextBundle(
        context=context,
        warnings=tuple(warnings),
        sha256=(
            hashlib.sha256(canonical_json_bytes(context)).hexdigest()
            if context is not None
            else None
        ),
    )


def task_context_arguments(bundle: TaskContextBundle) -> dict[str, Any]:
    """The invocation arguments carrying the sanitised context, if any."""
    if bundle.context is None:
        return {}
    arguments: dict[str, Any] = {"task_context": bundle.context}
    if bundle.warnings:
        arguments[TASK_CONTEXT_WARNINGS_ARGUMENT] = [dict(item) for item in bundle.warnings]
    return arguments


__all__ = [
    "TaskBridgeDossierPreviewOmissionV1",
    "TaskBridgeDossierPreviewReferenceV1",
    "TaskBridgeDossierPreviewV1",
    "TaskContextBundle",
    "TaskContextError",
    "TaskContextPreviewV1",
    "assemble_task_context",
    "build_task_context",
    "project_task_context_preview",
    "task_context_arguments",
]
