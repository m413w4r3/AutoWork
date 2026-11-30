"""Compact working-context brief rendered from a canonical investigation handoff.

M25-F6: a live operator session received only ``handoff_id``/``version``/
``sha256`` and honestly reported that no substantive CTI question or handoff
content existed.  The persisted ``investigation_handoffs`` row is the sole
authority for that content (ADR-0011 D1/D5); this module renders the exact,
already-authorized payload into a bounded Markdown document that the session
supervisor writes into the operator's working directory next to the canonical
JSON bytes.

The rendering reads no other store and adds no fact.  It is working context,
never canonical evidence, and the handoff domain validator has already refused
credentials, signed URLs, raw transcripts, sample bytes and absolute host paths
from the payload, so the brief cannot introduce them.  The canonical JSON file
stays the hash-anchored artifact (``content_sha256``); this brief is the
readable view of the same bytes.
"""

from __future__ import annotations

from cti_app.domain.investigation_handoff import (
    HandoffWorkItem,
    InvestigationHandoffV1,
)

HANDOFF_BRIEF_MAX_BYTES = 128 * 1024

_AUTHORITY_NOTE = (
    "This file is working context delivered with an operator session. It is not "
    "canonical evidence; the persisted investigation handoff row remains the only "
    "authority for this content."
)


def render_handoff_brief(handoff: InvestigationHandoffV1) -> str:
    """Render the canonical payload as a compact, readable Markdown brief.

    Deterministic: the same canonical handoff always renders the same text.
    The output is bounded by :data:`HANDOFF_BRIEF_MAX_BYTES`; an oversized
    render is cut with an explicit marker that points at ``handoff.json``.
    """
    sha256 = handoff.content_sha256
    lines: list[str] = [
        f"# Investigation handoff (version {handoff.version})",
        "",
        f"> {_AUTHORITY_NOTE}",
        ">",
        f"> Content SHA-256: `{sha256}`",
        "",
        f"- Schema: `{handoff.schema_version}`",
        f"- Handoff: `{handoff.handoff_id}`",
        f"- Investigation: `{handoff.investigation_id}`",
        f"- Task: `{handoff.task_id}`",
        f"- Created: `{handoff.created_at.isoformat()}`",
        f"- From: `{handoff.from_actor.kind.value}:{handoff.from_actor.actor_id}`",
        f"- To: `{handoff.to_actor.kind.value}:{handoff.to_actor.actor_id}`",
        "",
        "## Task",
        "",
        f"- Status: `{handoff.task.status.value}` (status_version {handoff.task.status_version})",
    ]
    if handoff.task.assigned_actor_kind is not None:
        lines.append(
            "- Assigned to: "
            f"`{handoff.task.assigned_actor_kind.value}:{handoff.task.assigned_actor_id}`"
        )
    lines.extend(
        [
            "",
            "### Question",
            "",
            _paragraph(handoff.task.question),
            "",
            "### Objective",
            "",
            _paragraph(handoff.task.objective),
        ]
    )
    if handoff.task.expected_outputs:
        lines.extend(["", "### Expected outputs (conclusion criteria)", ""])
        lines.extend(
            "- " + _paragraph(item).replace("\n", "\n  ") for item in handoff.task.expected_outputs
        )
    lines.append("")

    if handoff.plan is not None:
        lines.extend(
            [
                "## Plan",
                "",
                f"- Version: `{handoff.plan.plan_version_id}` v{handoff.plan.plan_version}",
                f"- SHA-256: `{handoff.plan.plan_sha256}`",
                "",
            ]
        )

    lines.extend(
        [
            "## Work state",
            "",
            "### Hypotheses (open unknowns)",
            "",
            *_work_items(handoff.work.hypotheses),
            "### Attempts",
            "",
            *_work_items(handoff.work.attempts),
            "### Established results",
            "",
            *_work_items(handoff.work.established_results),
            "### Partial results",
            "",
            *_work_items(handoff.work.partial_results),
            "### Negative results",
            "",
            *_work_items(handoff.work.negative_results),
            "### Limits",
            "",
            *_work_items(handoff.work.limits),
        ]
    )

    lines.extend(
        [
            "## Evidence references",
            "",
            "References are identifiers and SHA-256 values only; a handoff never "
            "carries sample bytes. Availability follows the canonical store receipt "
            "named here, not a copy inside this file.",
            "",
            "### Observations",
            "",
            *_observation_refs(handoff),
            "",
            "### Findings",
            "",
            *_finding_refs(handoff),
            "",
            "### Human decisions",
            "",
            *_decision_refs(handoff),
            "",
            "### Bridge consultations",
            "",
            *_consultation_refs(handoff),
            "",
        ]
    )

    lines.extend(["## Workspace file references", ""])
    if handoff.files:
        lines.extend(
            f"- `{item.file_relpath}` revision `{item.workspace_revision_id}` "
            f"sha256 `{item.file_sha256}` observed_at `{item.observed_at.isoformat()}`"
            for item in handoff.files
        )
    else:
        lines.append("- None recorded.")
    lines.append("")

    lines.extend(
        [
            "## Next action",
            "",
            _paragraph(handoff.next_action),
            "",
            "## Freshness references",
            "",
        ]
    )
    if handoff.freshness_refs:
        lines.extend(
            f"- `{ref.kind.value}:{ref.id}` = "
            + (f"sha256 `{ref.sha256}`" if ref.sha256 is not None else f"version {ref.version}")
            for ref in handoff.freshness_refs
        )
    else:
        lines.append("- None recorded.")

    text = "\n".join(lines).rstrip() + "\n"
    encoded = text.encode("utf-8")
    if len(encoded) <= HANDOFF_BRIEF_MAX_BYTES:
        return text
    marker = (
        f"\n\n[Brief truncated at {HANDOFF_BRIEF_MAX_BYTES} bytes; read handoff.json "
        "for the complete canonical handoff.]\n"
    )
    budget = HANDOFF_BRIEF_MAX_BYTES - len(marker.encode("utf-8"))
    head = encoded[: max(budget, 0)].decode("utf-8", errors="ignore").rstrip()
    return head + marker


def _paragraph(value: str) -> str:
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    return text or "(not recorded)"


def _work_items(items: tuple[HandoffWorkItem, ...]) -> list[str]:
    if not items:
        return ["- None recorded.", ""]
    lines: list[str] = []
    for item in items:
        text = _paragraph(item.text)
        lines.append("- " + text.replace("\n", "\n  "))
        if item.refs:
            refs = ", ".join(f"{ref.kind.value}:{ref.id}" for ref in item.refs)
            lines.append(f"  - refs: {refs}")
    lines.append("")
    return lines


def _observation_refs(handoff: InvestigationHandoffV1) -> list[str]:
    refs = handoff.refs.observations
    if not refs:
        return ["- None recorded."]
    return [f"- `{ref.id}` sha256 `{ref.sha256}`" for ref in refs]


def _finding_refs(handoff: InvestigationHandoffV1) -> list[str]:
    refs = handoff.refs.findings
    if not refs:
        return ["- None recorded."]
    return [f"- `{ref.version_id}` version {ref.version}" for ref in refs]


def _decision_refs(handoff: InvestigationHandoffV1) -> list[str]:
    refs = handoff.refs.decisions
    if not refs:
        return ["- None recorded."]
    return [f"- `{ref.analyst_decision_id}`" for ref in refs]


def _consultation_refs(handoff: InvestigationHandoffV1) -> list[str]:
    refs = handoff.refs.consultations
    if not refs:
        return ["- None recorded."]
    return [
        f"- `{ref.invocation_id}` type `{ref.consultation_type}` "
        f"output_sha256 `{ref.output_sha256}`"
        for ref in refs
    ]


__all__ = ["HANDOFF_BRIEF_MAX_BYTES", "render_handoff_brief"]
