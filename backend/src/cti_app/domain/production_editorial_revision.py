"""Typed contract shared by targeted editorial revision operations."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from cti_app.domain.production import ProductionStage
from cti_app.domain.production_editorial_enrichment import EditorialEnrichmentElementKind


class TargetedEditorialRevisionOperation(StrEnum):
    REWRITE_TITLE = "rewrite_title"
    REWRITE_LEAD = "rewrite_lead"
    REWRITE_PARAGRAPH = "rewrite_paragraph"
    INSERT_PARAGRAPH = "insert_paragraph"
    DELETE_PARAGRAPH = "delete_paragraph"
    REWRITE_SECTION = "rewrite_section"
    INSERT_SECTION = "insert_section"
    DELETE_SECTION = "delete_section"
    MERGE_SECTIONS = "merge_sections"
    SPLIT_SECTION = "split_section"
    RENAME_SECTION = "rename_section"
    CREATE_TABLE = "create_table"
    CREATE_BAR_CHART = "create_bar_chart"
    REWRITE_TABLE = "rewrite_table"
    DELETE_TABLE = "delete_table"
    CREATE_DIAGRAM = "create_diagram"
    REWRITE_DIAGRAM = "rewrite_diagram"
    DELETE_DIAGRAM = "delete_diagram"
    CREATE_CHART = "create_chart"
    REWRITE_CHART = "rewrite_chart"
    DELETE_CHART = "delete_chart"
    CREATE_SOURCE_FIGURE = "create_source_figure"
    REWRITE_SOURCE_FIGURE = "rewrite_source_figure"
    REPLACE_SOURCE_FIGURE = "replace_source_figure"
    DELETE_SOURCE_FIGURE = "delete_source_figure"
    UPDATE_VISUAL_CAPTION = "update_visual_caption"
    MOVE_ENRICHMENT_ELEMENT = "move_enrichment_element"
    REORDER_ENRICHMENT_ELEMENTS = "reorder_enrichment_elements"
    SET_TEXT_STYLE = "set_text_style"

    @classmethod
    def paragraph_enrichment_insertion_values(cls) -> frozenset[str]:
        return frozenset(
            operation.value
            for operation in cls
            if operation.paragraph_enrichment_element_kind is not None
        )

    @property
    def paragraph_enrichment_element_kind(self) -> EditorialEnrichmentElementKind | None:
        """Element kind inserted after a paragraph by this operation, if any."""
        if self is TargetedEditorialRevisionOperation.CREATE_TABLE:
            return EditorialEnrichmentElementKind.TABLE
        if self is TargetedEditorialRevisionOperation.CREATE_BAR_CHART:
            return EditorialEnrichmentElementKind.CHART
        if self is TargetedEditorialRevisionOperation.CREATE_DIAGRAM:
            return EditorialEnrichmentElementKind.DIAGRAM
        if self is TargetedEditorialRevisionOperation.CREATE_SOURCE_FIGURE:
            return EditorialEnrichmentElementKind.FIGURE
        return None


class TargetedEditorialRevisionMode(StrEnum):
    EXISTING_EVIDENCE_ONLY = "existing_evidence_only"
    ALLOW_SOURCE_EXTENSION = "allow_source_extension"


class EvidenceUseScope(StrEnum):
    """Permitted subject attribution for one claim in a revision patch."""

    TOOL_CONTEXT = "tool_context"
    ACTOR_ACTIVITY = "actor_activity"


class TargetedEditorialRevisionTargetKind(StrEnum):
    TITLE = "title"
    LEAD = "lead"
    LEAD_PARAGRAPH = "lead_paragraph"
    SECTIONS = "sections"
    SECTION = "section"
    SECTION_PARAGRAPH = "section_paragraph"
    ENRICHMENT_ELEMENT = "enrichment_element"
    ENRICHMENT_ORDER = "enrichment_order"


class TargetedEditorialRevisionPlacementKind(StrEnum):
    AFTER_LEAD = "after_lead"
    AFTER_SECTION = "after_section"
    AFTER_PARAGRAPH = "after_paragraph"
    AFTER_TIMELINE = "after_timeline"


@dataclass(frozen=True, slots=True)
class TargetedEditorialRevisionPlacement:
    kind: TargetedEditorialRevisionPlacementKind
    section_id: str | None = None
    anchor_block_id: UUID | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TargetedEditorialRevisionPlacementKind):
            raise ValueError("targeted_editorial_revision_placement_kind_invalid")
        if self.kind is TargetedEditorialRevisionPlacementKind.AFTER_SECTION:
            if self.section_id is None or _SHA256.fullmatch(self.section_id) is None:
                raise ValueError("targeted_editorial_revision_placement_section_required")
            if self.anchor_block_id is not None:
                raise ValueError("targeted_editorial_revision_placement_anchor_invalid")
        elif self.kind is TargetedEditorialRevisionPlacementKind.AFTER_PARAGRAPH:
            if not isinstance(self.anchor_block_id, UUID) or self.section_id is not None:
                raise ValueError("targeted_editorial_revision_anchor_required")
        elif self.section_id is not None or self.anchor_block_id is not None:
            raise ValueError("targeted_editorial_revision_placement_section_invalid")

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"kind": self.kind.value, "section_id": self.section_id}
        if self.anchor_block_id is not None:
            payload["anchor_block_id"] = str(self.anchor_block_id)
        return payload


class TargetedEditorialRevisionRefusalCode(StrEnum):
    REVISION_NOT_APPLICABLE = "revision_not_applicable"
    SOURCE_EXTENSION_NOT_AVAILABLE_YET = "source_extension_not_available_yet"


class TargetedEditorialRevisionRefusalReason(StrEnum):
    MODEL_OUTPUT_INVALID = "model_output_invalid"
    MODEL_DECLINED = "model_declined"
    SOURCE_EXTRACTION_FAILED = "source_extraction_failed"
    SOURCE_EVIDENCE_MISSING = "source_evidence_missing"
    SOURCE_ADDITION_NOT_READY = "source_addition_not_ready"
    SOURCE_ACCESS_POLICY_BLOCKED = "source_access_policy_blocked"
    REVISION_FENCE_CHANGED = "revision_fence_changed"


class TargetedEditorialRevisionTransportCode(StrEnum):
    TRANSPORT_NOT_SUBMITTED = "targeted_revision_transport_not_submitted"
    RECONCILIATION_REQUIRED = "targeted_revision_reconciliation_required"


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class TargetedEditorialRevisionConflictError(RuntimeError):
    code = "targeted_editorial_revision_conflict"


class TargetedEditorialRevisionTransportError(RuntimeError):
    def __init__(
        self,
        code: TargetedEditorialRevisionTransportCode,
        *,
        request_identity: str,
        model_run_id: UUID | None,
        retryable: bool,
        submission_state: str | None,
    ) -> None:
        if retryable is not (
            code is TargetedEditorialRevisionTransportCode.TRANSPORT_NOT_SUBMITTED
            and submission_state == "not_submitted"
        ):
            raise ValueError("targeted_revision_transport_retryability_unproven")
        super().__init__(code.value)
        self.code = code
        self.request_identity = request_identity
        self.model_run_id = model_run_id
        self.retryable = retryable
        self.submission_state = submission_state

    @property
    def next_safe_action(self) -> str:
        if self.retryable:
            return "Replay the same revision request with the same idempotency identity."
        return "Reconcile this model run before any resubmission."

    def to_json(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "request_identity": self.request_identity,
            "model_run_id": str(self.model_run_id) if self.model_run_id is not None else None,
            "retryable": self.retryable,
            "submission_state": self.submission_state,
            "next_safe_action": self.next_safe_action,
        }


@dataclass(frozen=True, slots=True)
class TargetedEditorialRevisionTarget:
    """A target uses content hashes for stable elements and anchors."""

    kind: TargetedEditorialRevisionTargetKind
    stable_ids: tuple[str, ...] = ()
    parent_id: str | None = None
    anchor_id: str | None = None
    insert_after: bool = False
    element_kind: EditorialEnrichmentElementKind | None = None
    element_key: str | None = None
    placement: TargetedEditorialRevisionPlacement | None = None
    occurrence_ordinal: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TargetedEditorialRevisionTargetKind):
            raise ValueError("targeted_editorial_revision_target_kind_invalid")
        if self.occurrence_ordinal is not None:
            # Optional disambiguator for equal paragraphs in one parent. It is
            # only carried when the content id is not unique so every historical
            # target keeps its exact serialization and `target_id` hash.
            if type(self.occurrence_ordinal) is not int or self.occurrence_ordinal < 0:
                raise ValueError("targeted_editorial_revision_occurrence_ordinal_invalid")
            if self.kind not in {
                TargetedEditorialRevisionTargetKind.LEAD_PARAGRAPH,
                TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH,
            }:
                raise ValueError("targeted_editorial_revision_occurrence_ordinal_invalid")
        if not isinstance(self.stable_ids, tuple) or any(
            not isinstance(value, str) or _SHA256.fullmatch(value) is None
            for value in self.stable_ids
        ):
            raise ValueError("targeted_editorial_revision_target_id_invalid")
        if len(self.stable_ids) != len(set(self.stable_ids)):
            raise ValueError("targeted_editorial_revision_target_duplicate_id")
        if self.insert_after and self.anchor_id is None:
            raise ValueError("targeted_editorial_revision_anchor_required")
        if self.anchor_id is not None and self.kind not in {
            TargetedEditorialRevisionTargetKind.LEAD,
            TargetedEditorialRevisionTargetKind.SECTIONS,
            TargetedEditorialRevisionTargetKind.SECTION,
        }:
            raise ValueError("targeted_editorial_revision_anchor_invalid")
        required_ids = {
            TargetedEditorialRevisionTargetKind.LEAD_PARAGRAPH: 1,
            TargetedEditorialRevisionTargetKind.SECTION: 1,
            TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH: 1,
        }
        expected = required_ids.get(self.kind)
        if expected is not None and len(self.stable_ids) != expected:
            raise ValueError("targeted_editorial_revision_target_id_count_invalid")
        if self.kind is TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH:
            if self.parent_id is None:
                raise ValueError("targeted_editorial_revision_parent_id_required")
        elif self.parent_id is not None:
            raise ValueError("targeted_editorial_revision_parent_id_invalid")
        if (
            self.kind
            in {
                TargetedEditorialRevisionTargetKind.TITLE,
                TargetedEditorialRevisionTargetKind.LEAD,
            }
            and self.stable_ids
        ):
            raise ValueError("targeted_editorial_revision_target_id_invalid")
        if self.kind is TargetedEditorialRevisionTargetKind.SECTIONS and len(
            self.stable_ids
        ) not in {
            0,
            2,
        }:
            raise ValueError("targeted_editorial_revision_target_id_count_invalid")
        for value in (self.parent_id, self.anchor_id):
            if value is not None and (
                not isinstance(value, str) or _SHA256.fullmatch(value) is None
            ):
                raise ValueError("targeted_editorial_revision_target_id_invalid")
        if type(self.insert_after) is not bool:
            raise ValueError("targeted_editorial_revision_insert_after_invalid")
        if self.kind is TargetedEditorialRevisionTargetKind.ENRICHMENT_ELEMENT:
            if (
                not isinstance(self.element_kind, EditorialEnrichmentElementKind)
                or self.stable_ids
                or self.parent_id is not None
                or self.anchor_id is not None
                or self.insert_after
            ):
                raise ValueError("targeted_editorial_revision_enrichment_target_invalid")
            if self.element_key is not None and (
                not self.element_key.strip() or len(self.element_key) > 128
            ):
                raise ValueError("targeted_editorial_revision_enrichment_key_invalid")
        elif self.kind is TargetedEditorialRevisionTargetKind.ENRICHMENT_ORDER:
            if (
                self.stable_ids
                or self.parent_id is not None
                or self.anchor_id is not None
                or self.insert_after
                or self.element_kind is not None
                or self.element_key is not None
            ):
                raise ValueError("targeted_editorial_revision_enrichment_order_target_invalid")
            if (
                self.placement is None
                or self.placement.kind is not TargetedEditorialRevisionPlacementKind.AFTER_PARAGRAPH
            ):
                raise ValueError("targeted_editorial_revision_enrichment_order_placement_invalid")
        elif (
            self.element_kind is not None
            or self.element_key is not None
            or self.placement is not None
        ):
            raise ValueError("targeted_editorial_revision_enrichment_target_invalid")

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind.value,
            "stable_ids": list(self.stable_ids),
            "parent_id": self.parent_id,
            "anchor_id": self.anchor_id,
            "insert_after": self.insert_after,
        }
        if self.kind in {
            TargetedEditorialRevisionTargetKind.ENRICHMENT_ELEMENT,
            TargetedEditorialRevisionTargetKind.ENRICHMENT_ORDER,
        }:
            payload.update(
                {
                    "element_kind": (
                        self.element_kind.value if self.element_kind is not None else None
                    ),
                    "element_key": self.element_key,
                    "placement": self.placement.to_json() if self.placement is not None else None,
                }
            )
        if self.occurrence_ordinal is not None:
            payload["occurrence_ordinal"] = self.occurrence_ordinal
        return payload


@dataclass(frozen=True, slots=True)
class TargetedEditorialRevisionRequest:
    subject_id: UUID
    base_artifact_id: UUID
    base_version: int
    base_input_hash: str
    base_canonical_sha256: str
    target: TargetedEditorialRevisionTarget
    operation: TargetedEditorialRevisionOperation
    instruction: str
    mode: TargetedEditorialRevisionMode
    requester: str
    source_addition_request_id: UUID | None = None
    source_additions_hash: str | None = None
    before_hash: str | None = None


@dataclass(frozen=True, slots=True)
class TargetedEditorialRevisionRefusal:
    code: TargetedEditorialRevisionRefusalCode
    recommended_restart_stage: ProductionStage | None
    reason: str
    refusal_reason: TargetedEditorialRevisionRefusalReason = (
        TargetedEditorialRevisionRefusalReason.MODEL_OUTPUT_INVALID
    )
    next_safe_action: str = "Reformulate the instruction or add supporting evidence."
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code.value,
            "recommended_restart_stage": (
                self.recommended_restart_stage.value
                if self.recommended_restart_stage is not None
                else None
            ),
            "refusal_reason": self.refusal_reason.value,
            "reason": self.reason,
            "next_safe_action": self.next_safe_action,
        }
        if self.details:
            payload["details"] = dict(self.details)
        return payload
