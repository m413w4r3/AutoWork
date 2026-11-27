"""Registry serialization, pinned projection, and block target resolution."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID

from cti_app.application.editorial_legacy_read_only import EditorialLegacyReadOnlyReason
from cti_app.application.editorial_synthesis import targets as synthesis_targets
from cti_app.domain.editorial_enrichment_patch import enrichment_order_group_hash
from cti_app.domain.editorial_workspace import (
    BlockRegistryEntry,
    EditorialBlockKind,
    EditorialBlockMissingError,
    EditorialIdentityAmbiguousError,
    EditorialRegistryConflictError,
    EditorialRevisionStatus,
    EditorialSourceStage,
    EditorialTransition,
    EditorialWorkspaceError,
    canonical_content_sha256,
    validate_block_registry,
)
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
)
from cti_app.domain.production_editorial_enrichment import (
    EditorialEnrichmentElementKind,
    EditorialEnrichmentV1,
    EnrichmentElementRef,
    EnrichmentOrderEntry,
    EnrichmentPlacementKind,
    EnrichmentPlacementV1,
    EnrichmentTableKind,
    editorial_enrichment_from_json,
    enrichment_order_rank_from_entries,
)
from cti_app.domain.production_editorial_revision import (
    TargetedEditorialRevisionOperation,
    TargetedEditorialRevisionPlacement,
    TargetedEditorialRevisionPlacementKind,
    TargetedEditorialRevisionTarget,
    TargetedEditorialRevisionTargetKind,
)
from cti_app.domain.publication import is_overview_section
from cti_app.domain.publication_kind import PublicationKind

# Compatibility seam for callers of the former canonical resolver.
build_targeted_revision_target_catalog = synthesis_targets.build_targeted_revision_target_catalog

# Bounded inspector projection: an oversized diagram is omitted rather than
# truncated so the workshop never renders a partial comparison.
_MAX_PROJECTED_DIAGRAM_NODES = 64
_MAX_PROJECTED_DIAGRAM_EDGES = 96
_MAX_PROJECTED_DIAGRAM_GROUPS = 16


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshotRecord:
    snapshot_id: UUID
    subject_id: UUID
    production_run_id: UUID
    synthesis_artifact_id: UUID
    synthesis_version: int
    synthesis_input_hash: str
    synthesis_canonical_sha256: str
    enrichment_artifact_id: UUID | None
    enrichment_version: int | None
    enrichment_input_hash: str | None
    enrichment_canonical_sha256: str | None
    publication_artifact_id: UUID | None
    publication_version: int | None
    publication_input_hash: str | None
    publication_canonical_sha256: str | None
    pipeline_generation: int
    routing_decision_id: UUID | None
    routing_decision_hash: str | None
    publication_kind: PublicationKind | None
    workspace_pin_hash: str
    registry_hash: str
    block_registry: tuple[BlockRegistryEntry, ...]
    retired_block_ids: tuple[UUID, ...] = ()
    parent_snapshot_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class WorkspaceOccurrenceResolution:
    record: WorkspaceSnapshotRecord
    entry: BlockRegistryEntry | None
    binding_state: Literal["valid", "stale", "ambiguous"]
    artifact_id: UUID | None
    artifact_version: int | None
    canonical_sha256: str | None
    # Current-context write policy; populated by the workspace service for callers
    # (for example adoption) that must refuse writes without recomputing it.
    read_only_reason: EditorialLegacyReadOnlyReason | None = None


@dataclass(frozen=True, slots=True)
class ResolvedWorkspaceTarget:
    block_id: UUID
    path: str
    before_hash: str
    operation: str
    target: TargetedEditorialRevisionTarget
    legacy_target_id: str | None

    @property
    def target_id(self) -> str:
        """Content id of the exact typed target the resolver just built.

        Equal to `legacy_target_id` for historical unique targets; for a
        duplicate paragraph it carries the occurrence ordinal instead of the
        missing legacy catalog id.
        """
        return canonical_content_sha256(self.target.to_json())


@dataclass(frozen=True, slots=True)
class ResolvedParagraphAnchor:
    block_id: UUID
    structural_pointer: str
    canonical_position: int
    paragraph_kind: Literal["lead", "section"]
    section_index: int | None
    paragraph_index: int


def resolve_paragraph_anchor(
    record: WorkspaceSnapshotRecord,
    block_id: UUID,
    *,
    synthesis: Mapping[str, Any] | None = None,
) -> ResolvedParagraphAnchor:
    """Resolve a registered paragraph occurrence against one exact workspace pin."""
    occurrence = resolve_occurrence(record, block_id)
    entry = occurrence.entry
    if (
        entry is None
        or occurrence.binding_state != "valid"
        or entry.source_stage is not EditorialSourceStage.SYNTHESIS
    ):
        raise EditorialWorkspaceError("editorial_anchor_stale")

    tokens = _pointer_tokens(entry.structural_pointer)
    try:
        if entry.kind.value == "lead_paragraph" and len(tokens) == 2 and tokens[0] == "lead":
            paragraph_index = int(tokens[1])
            paragraph_kind: Literal["lead", "section"] = "lead"
            section_index = None
        elif (
            entry.kind.value == "paragraph"
            and len(tokens) == 4
            and tokens[0] == "sections"
            and tokens[2] == "paragraphs"
        ):
            section_index = int(tokens[1])
            paragraph_index = int(tokens[3])
            paragraph_kind = "section"
        else:
            raise ValueError("invalid paragraph pointer")
        if paragraph_index < 0 or (section_index is not None and section_index < 0):
            raise ValueError("invalid paragraph pointer")
        if synthesis is not None:
            value = read_pointer(synthesis, entry.structural_pointer)
            if canonical_content_sha256(value) != entry.content_sha256:
                raise ValueError("paragraph content does not match the pinned registry")
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise EditorialWorkspaceError("editorial_anchor_stale") from exc

    return ResolvedParagraphAnchor(
        block_id=entry.block_id,
        structural_pointer=entry.structural_pointer,
        canonical_position=entry.position,
        paragraph_kind=paragraph_kind,
        section_index=section_index,
        paragraph_index=paragraph_index,
    )


def resolve_canonical_target(
    payload: Mapping[str, Any],
    target: TargetedEditorialRevisionTarget,
    operation: TargetedEditorialRevisionOperation,
) -> synthesis_targets.ResolvedTarget:
    return synthesis_targets.resolve_target(payload, target, operation)


def resolve_occurrence(
    record: WorkspaceSnapshotRecord, occurrence_id: UUID
) -> WorkspaceOccurrenceResolution:
    """Resolve current ownership and continuity for one registry occurrence."""
    entry = next((item for item in record.block_registry if item.block_id == occurrence_id), None)
    if entry is None:
        return WorkspaceOccurrenceResolution(
            record=record,
            entry=None,
            binding_state="stale",
            artifact_id=None,
            artifact_version=None,
            canonical_sha256=None,
        )

    if entry.source_stage is EditorialSourceStage.EDITORIAL_ENRICHMENT:
        artifact_id = record.enrichment_artifact_id
        artifact_version = record.enrichment_version
        canonical_sha256 = record.enrichment_canonical_sha256
    else:
        artifact_id = record.synthesis_artifact_id
        artifact_version = record.synthesis_version
        canonical_sha256 = record.synthesis_canonical_sha256

    if artifact_id is None or artifact_version is None or canonical_sha256 is None:
        binding_state: Literal["valid", "stale", "ambiguous"] = "stale"
    elif entry.revision_status is EditorialRevisionStatus.READY:
        binding_state = "valid"
    elif entry.revision_status is EditorialRevisionStatus.NEEDS_REVIEW:
        binding_state = "ambiguous"
    else:
        binding_state = "stale"
    return WorkspaceOccurrenceResolution(
        record=record,
        entry=entry,
        binding_state=binding_state,
        artifact_id=artifact_id,
        artifact_version=artifact_version,
        canonical_sha256=canonical_sha256,
    )


def serialize_registry(entries: Sequence[BlockRegistryEntry]) -> list[dict[str, object]]:
    return [entry.to_json() for entry in entries]


def registry_hash(entries: Sequence[BlockRegistryEntry]) -> str:
    return canonical_content_sha256(serialize_registry(entries))


def registry_from_json(raw: Sequence[Mapping[str, Any]]) -> tuple[BlockRegistryEntry, ...]:
    entries: list[BlockRegistryEntry] = []
    for item in raw:
        try:
            entries.append(
                BlockRegistryEntry(
                    block_id=UUID(str(item["block_id"])),
                    kind=EditorialBlockKind(str(item["kind"])),
                    parent_block_id=(
                        UUID(str(item["parent_block_id"]))
                        if item.get("parent_block_id") is not None
                        else None
                    ),
                    position=int(item["position"]),
                    content_sha256=str(item["content_sha256"]),
                    source_stage=EditorialSourceStage(str(item["source_stage"])),
                    structural_pointer=str(item["structural_pointer"]),
                    transition=EditorialTransition(str(item.get("transition", "bootstrap"))),
                    revision_status=EditorialRevisionStatus(
                        str(item.get("revision_status", "ready"))
                    ),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EditorialRegistryConflictError("editorial_registry_conflict") from exc
    ids = [entry.block_id for entry in entries]
    if len(ids) != len(set(ids)):
        raise EditorialRegistryConflictError("editorial_registry_conflict")
    validate_block_registry(entries)
    return tuple(entries)


def _pointer_tokens(pointer: str) -> list[str]:
    if not pointer.startswith("/"):
        raise EditorialRegistryConflictError("editorial_registry_conflict")
    return [token.replace("~1", "/").replace("~0", "~") for token in pointer[1:].split("/")]


def read_pointer(content: Any, pointer: str) -> Any:
    current = content
    for token in _pointer_tokens(pointer):
        if isinstance(current, list):
            current = current[int(token)]
        elif isinstance(current, Mapping):
            current = current[token]
        else:
            raise EditorialRegistryConflictError("editorial_registry_conflict")
    return current


def _entry_target_identity(
    entry: BlockRegistryEntry,
    canonical_content: Mapping[str, Any],
) -> tuple[tuple[str, ...], str | None]:
    """Return the exact target identity advertised by the full canonical payload.

    Prepare, adoption and Bridge all resolve a typed target against the full
    synthesis. Reducing the payload to the selected occurrence here would rewrite
    a section's ``parent_id`` into the hash of a one-paragraph section, so a
    paragraph target could never be resolved once persisted.
    """
    if entry.kind is EditorialBlockKind.TITLE:
        return (), None
    if entry.kind is EditorialBlockKind.LEAD_PARAGRAPH:
        return (entry.content_sha256,), None
    try:
        tokens = _pointer_tokens(entry.structural_pointer)
        section = read_pointer(canonical_content, f"/sections/{tokens[1]}")
        if entry.kind is EditorialBlockKind.SECTION_HEADING:
            return (canonical_content_sha256(section),), None
        if entry.kind is EditorialBlockKind.PARAGRAPH:
            return (entry.content_sha256,), canonical_content_sha256(section)
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous") from exc
    raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")


def _entry_occurrence_ordinal(
    entry: BlockRegistryEntry,
    canonical_content: Mapping[str, Any],
) -> int | None:
    """Rank of this paragraph among equal paragraphs of the same parent.

    `None` when the content id is unique in its parent, so historical targets
    and their `target_id` hashes stay byte-identical.
    """
    if entry.kind is EditorialBlockKind.LEAD_PARAGRAPH:
        tokens = _pointer_tokens(entry.structural_pointer)
        if len(tokens) != 2:
            raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
        raw_container = canonical_content.get("lead")
        container: Sequence[Any] = raw_container if isinstance(raw_container, list) else ()
        raw_index = tokens[1]
    elif entry.kind is EditorialBlockKind.PARAGRAPH:
        tokens = _pointer_tokens(entry.structural_pointer)
        try:
            if len(tokens) != 4 or tokens[2] != "paragraphs":
                raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
            raw_container = read_pointer(canonical_content, f"/sections/{tokens[1]}/paragraphs")
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous") from exc
        if not isinstance(raw_container, list):
            raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
        container = raw_container
        raw_index = tokens[3]
    else:
        return None
    try:
        pointer_index = int(raw_index)
        matches = [
            index
            for index, paragraph in enumerate(container)
            if isinstance(paragraph, Mapping)
            and canonical_content_sha256(paragraph) == entry.content_sha256
        ]
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous") from exc
    if len(matches) <= 1:
        return None
    if pointer_index not in matches:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
    return matches.index(pointer_index)


def _target_for_entry(
    entry: BlockRegistryEntry,
    canonical_content: Mapping[str, Any],
) -> tuple[TargetedEditorialRevisionTarget, tuple[str, ...], str | None]:
    expected_kind = {
        "title": TargetedEditorialRevisionTargetKind.TITLE.value,
        "lead_paragraph": TargetedEditorialRevisionTargetKind.LEAD_PARAGRAPH.value,
        "section_heading": TargetedEditorialRevisionTargetKind.SECTION.value,
        "paragraph": TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH.value,
    }.get(entry.kind)
    if expected_kind is None:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
    expected_stable_ids, expected_parent_id = _entry_target_identity(entry, canonical_content)
    expected_ordinal = _entry_occurrence_ordinal(entry, canonical_content)
    catalog = build_targeted_revision_target_catalog(
        ProductionArtifactStage.SYNTHESIS.value,
        canonical_content,
    )
    matching: list[dict[str, Any]] = []
    for option in catalog:
        raw_target = option.get("target")
        if not isinstance(raw_target, Mapping) or raw_target.get("kind") != expected_kind:
            continue
        stable_ids = raw_target.get("stable_ids", [])
        if not isinstance(stable_ids, list):
            continue
        if tuple(str(item) for item in stable_ids) != expected_stable_ids:
            continue
        parent_id = raw_target.get("parent_id")
        if (str(parent_id) if parent_id is not None else None) != expected_parent_id:
            continue
        raw_ordinal = raw_target.get("occurrence_ordinal")
        if type(raw_ordinal) is not int:
            if raw_ordinal is not None:
                continue
            parsed_ordinal: int | None = None
        else:
            if raw_ordinal < 0:
                continue
            parsed_ordinal = raw_ordinal
        if parsed_ordinal != expected_ordinal:
            continue
        matching.append(option)
    if len(matching) != 1:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
    option = matching[0]
    target_data = cast(Mapping[str, Any], option["target"])
    target_ordinal = target_data.get("occurrence_ordinal")
    resolved_target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind(str(target_data["kind"])),
        stable_ids=tuple(str(item) for item in target_data.get("stable_ids", [])),
        parent_id=(str(target_data["parent_id"]) if target_data.get("parent_id") else None),
        anchor_id=(str(target_data["anchor_id"]) if target_data.get("anchor_id") else None),
        insert_after=bool(target_data.get("insert_after", False)),
        occurrence_ordinal=target_ordinal if type(target_ordinal) is int else None,
    )
    operations = tuple(str(item) for item in option.get("operations", []))
    legacy_matches = [
        candidate
        for candidate in catalog
        if _is_legacy_catalog_target_for_entry(
            candidate.get("target"), entry, canonical_content, expected_kind
        )
    ]
    legacy_target_id: str | None = None
    if len(legacy_matches) == 1:
        raw_legacy_target_id = legacy_matches[0].get("id")
        if isinstance(raw_legacy_target_id, str):
            legacy_target_id = raw_legacy_target_id
    return resolved_target, operations, legacy_target_id


def _is_legacy_catalog_target_for_entry(
    raw_target: object,
    entry: BlockRegistryEntry,
    canonical_content: Mapping[str, Any],
    expected_kind: str | None,
) -> bool:
    if expected_kind is None or not isinstance(raw_target, Mapping):
        return False
    if raw_target.get("kind") != expected_kind:
        return False

    stable_ids = raw_target.get("stable_ids", [])
    parent_id = raw_target.get("parent_id")
    tokens = _pointer_tokens(entry.structural_pointer)
    if entry.kind is EditorialBlockKind.TITLE:
        expected_stable_ids: list[str] = []
        expected_parent_id = None
    elif entry.kind is EditorialBlockKind.LEAD_PARAGRAPH:
        expected_stable_ids = [entry.content_sha256]
        expected_parent_id = None
    elif entry.kind is EditorialBlockKind.SECTION_HEADING:
        section = read_pointer(canonical_content, f"/sections/{tokens[1]}")
        expected_stable_ids = [canonical_content_sha256(section)]
        expected_parent_id = None
    elif entry.kind is EditorialBlockKind.PARAGRAPH:
        section = read_pointer(canonical_content, f"/sections/{tokens[1]}")
        expected_stable_ids = [entry.content_sha256]
        expected_parent_id = canonical_content_sha256(section)
    else:
        return False

    return stable_ids == expected_stable_ids and parent_id == expected_parent_id


_ENRICHMENT_ELEMENT_OPERATIONS: dict[EditorialEnrichmentElementKind, tuple[str, ...]] = {
    EditorialEnrichmentElementKind.TABLE: (
        TargetedEditorialRevisionOperation.REWRITE_TABLE.value,
        TargetedEditorialRevisionOperation.DELETE_TABLE.value,
        TargetedEditorialRevisionOperation.UPDATE_VISUAL_CAPTION.value,
        TargetedEditorialRevisionOperation.MOVE_ENRICHMENT_ELEMENT.value,
    ),
    EditorialEnrichmentElementKind.CHART: (
        TargetedEditorialRevisionOperation.REWRITE_CHART.value,
        TargetedEditorialRevisionOperation.DELETE_CHART.value,
        TargetedEditorialRevisionOperation.UPDATE_VISUAL_CAPTION.value,
        TargetedEditorialRevisionOperation.MOVE_ENRICHMENT_ELEMENT.value,
    ),
    EditorialEnrichmentElementKind.DIAGRAM: (
        TargetedEditorialRevisionOperation.REWRITE_DIAGRAM.value,
        TargetedEditorialRevisionOperation.DELETE_DIAGRAM.value,
        TargetedEditorialRevisionOperation.UPDATE_VISUAL_CAPTION.value,
        TargetedEditorialRevisionOperation.MOVE_ENRICHMENT_ELEMENT.value,
    ),
    EditorialEnrichmentElementKind.FIGURE: (
        TargetedEditorialRevisionOperation.REPLACE_SOURCE_FIGURE.value,
        TargetedEditorialRevisionOperation.DELETE_SOURCE_FIGURE.value,
        TargetedEditorialRevisionOperation.UPDATE_VISUAL_CAPTION.value,
        TargetedEditorialRevisionOperation.MOVE_ENRICHMENT_ELEMENT.value,
    ),
}


def enrichment_element_kind(entry: BlockRegistryEntry) -> EditorialEnrichmentElementKind | None:
    """Typed element family for one enrichment occurrence, when it has one."""
    if entry.source_stage is not EditorialSourceStage.EDITORIAL_ENRICHMENT:
        return None
    try:
        return EditorialEnrichmentElementKind(entry.kind.value)
    except ValueError:
        return None


def allowed_operations(
    entry: BlockRegistryEntry,
    canonical_content: Mapping[str, Any],
    *,
    allow_manual_paragraph_insertion: bool = False,
    allow_manual_paragraph_deletion: bool = False,
    allow_table_insertion: bool = False,
    allow_bar_chart_insertion: bool = False,
    allow_diagram_insertion: bool = False,
    allow_figure_insertion: bool = False,
    allow_enrichment_reorder: bool = False,
) -> tuple[str, ...]:
    enrichment_kind = enrichment_element_kind(entry)
    if enrichment_kind is not None:
        operations = _ENRICHMENT_ELEMENT_OPERATIONS.get(enrichment_kind, ())
        if allow_enrichment_reorder:
            operations = (
                *operations,
                TargetedEditorialRevisionOperation.REORDER_ENRICHMENT_ELEMENTS.value,
            )
        return operations
    if entry.source_stage != "synthesis":
        return ()
    try:
        _, operations, _legacy_target_id = _target_for_entry(entry, canonical_content)
    except EditorialIdentityAmbiguousError:
        # Duplicate content has no unique typed target: advertise no text write
        # instead of a control the resolver would refuse. Insertions stay
        # available below because they anchor on the block id.
        operations = ()
    manual_delete_available = (
        TargetedEditorialRevisionOperation.DELETE_PARAGRAPH.value in operations
    )
    if entry.kind in {EditorialBlockKind.LEAD_PARAGRAPH, EditorialBlockKind.PARAGRAPH}:
        operations = tuple(
            operation
            for operation in operations
            if operation
            not in {
                TargetedEditorialRevisionOperation.INSERT_PARAGRAPH.value,
                TargetedEditorialRevisionOperation.DELETE_PARAGRAPH.value,
            }
        )
        if (
            TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH.value in operations
            and TargetedEditorialRevisionOperation.SET_TEXT_STYLE.value not in operations
        ):
            operations = (*operations, TargetedEditorialRevisionOperation.SET_TEXT_STYLE.value)
        if allow_manual_paragraph_deletion and manual_delete_available:
            delete_index = (
                operations.index(TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH.value) + 1
                if TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH.value in operations
                else len(operations)
            )
            operations = (
                *operations[:delete_index],
                TargetedEditorialRevisionOperation.DELETE_PARAGRAPH.value,
                *operations[delete_index:],
            )
    if allow_manual_paragraph_insertion and entry.kind in {
        EditorialBlockKind.LEAD_PARAGRAPH,
        EditorialBlockKind.PARAGRAPH,
    }:
        try:
            _manual_insert_target(entry, canonical_content, "after")
        except (EditorialBlockMissingError, EditorialIdentityAmbiguousError):
            pass
        else:
            operations = (*operations, TargetedEditorialRevisionOperation.INSERT_PARAGRAPH.value)
    if (
        allow_manual_paragraph_insertion
        and entry.kind is EditorialBlockKind.SECTION_HEADING
        and TargetedEditorialRevisionOperation.INSERT_PARAGRAPH.value not in operations
    ):
        try:
            _manual_insert_target(entry, canonical_content, "end")
        except (EditorialBlockMissingError, EditorialIdentityAmbiguousError):
            pass
        else:
            operations = (*operations, TargetedEditorialRevisionOperation.INSERT_PARAGRAPH.value)
    if allow_table_insertion and entry.kind in {
        EditorialBlockKind.LEAD_PARAGRAPH,
        EditorialBlockKind.PARAGRAPH,
    }:
        operations = (*operations, TargetedEditorialRevisionOperation.CREATE_TABLE.value)
    if allow_bar_chart_insertion and entry.kind in {
        EditorialBlockKind.LEAD_PARAGRAPH,
        EditorialBlockKind.PARAGRAPH,
    }:
        operations = (*operations, TargetedEditorialRevisionOperation.CREATE_BAR_CHART.value)
    if allow_diagram_insertion and entry.kind in {
        EditorialBlockKind.LEAD_PARAGRAPH,
        EditorialBlockKind.PARAGRAPH,
    }:
        operations = (*operations, TargetedEditorialRevisionOperation.CREATE_DIAGRAM.value)
    if allow_figure_insertion and entry.kind in {
        EditorialBlockKind.LEAD_PARAGRAPH,
        EditorialBlockKind.PARAGRAPH,
    }:
        operations = (*operations, TargetedEditorialRevisionOperation.CREATE_SOURCE_FIGURE.value)
    return operations


def revision_target_path(entry: BlockRegistryEntry) -> str:
    """Resolve the canonical revision path for one registered synthesis block."""
    return f"synthesis{entry.structural_pointer}"


def table_insertion_preparation_ready(
    *,
    record: WorkspaceSnapshotRecord,
    entry: BlockRegistryEntry,
    synthesis_artifact: ProductionArtifact | None,
    synthesis_read_sha256: str | None,
    enrichment_artifact: ProductionArtifact | None,
    enrichment_read_sha256: str | None,
    anchor_registered: bool,
) -> bool:
    """Return whether a table can be prepared against these verified pins."""
    if (
        not anchor_registered
        or entry not in record.block_registry
        or entry.source_stage is not EditorialSourceStage.SYNTHESIS
        or entry.kind not in {EditorialBlockKind.PARAGRAPH, EditorialBlockKind.LEAD_PARAGRAPH}
        or entry.revision_status is not EditorialRevisionStatus.READY
        or synthesis_artifact is None
        or synthesis_artifact.stage is not ProductionArtifactStage.SYNTHESIS
        or synthesis_artifact.status is not ProductionArtifactStatus.VERIFIED
        or synthesis_artifact.canonical_blob_id is None
        or synthesis_artifact.id != record.synthesis_artifact_id
        or synthesis_artifact.version != record.synthesis_version
        or synthesis_artifact.input_hash != record.synthesis_input_hash
        or synthesis_artifact.production_run_id != record.production_run_id
        or synthesis_artifact.subject_id != record.subject_id
        or synthesis_read_sha256 != record.synthesis_canonical_sha256
        or enrichment_artifact is None
        or enrichment_artifact.stage is not ProductionArtifactStage.EDITORIAL_ENRICHMENT
        or enrichment_artifact.status is not ProductionArtifactStatus.VERIFIED
        or enrichment_artifact.canonical_blob_id is None
        or enrichment_artifact.id != record.enrichment_artifact_id
        or enrichment_artifact.version != record.enrichment_version
        or enrichment_artifact.input_hash != record.enrichment_input_hash
        or enrichment_artifact.production_run_id != record.production_run_id
        or enrichment_artifact.subject_id != record.subject_id
        or enrichment_read_sha256 != record.enrichment_canonical_sha256
    ):
        return False
    return True


def bar_chart_insertion_preparation_ready(**kwargs: Any) -> bool:
    """A bar chart shares the same verified anchor and enrichment pins as table insertion."""
    return table_insertion_preparation_ready(**kwargs)


def diagram_insertion_preparation_ready(**kwargs: Any) -> bool:
    """A diagram shares the verified paragraph anchor and enrichment pins."""
    return table_insertion_preparation_ready(**kwargs)


def resolve_workspace_target(
    *,
    entry: BlockRegistryEntry,
    canonical_content: Mapping[str, Any],
    operation: str,
    insert_position: str | None = None,
) -> ResolvedWorkspaceTarget:
    if entry.revision_status is EditorialRevisionStatus.NEEDS_REVIEW:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
    if entry.source_stage is not EditorialSourceStage.SYNTHESIS:
        raise EditorialBlockMissingError("editorial_block_missing")
    try:
        typed_operation = TargetedEditorialRevisionOperation(operation)
        target, operations, legacy_target_id = _target_for_entry(entry, canonical_content)
    except (TypeError, ValueError) as exc:
        raise EditorialBlockMissingError("editorial_block_missing") from exc
    paragraph_enrichment_element_kind = typed_operation.paragraph_enrichment_element_kind
    if typed_operation is TargetedEditorialRevisionOperation.INSERT_PARAGRAPH:
        if insert_position not in {"before", "after", "end"}:
            raise EditorialBlockMissingError("editorial_block_missing")
        target, resolved = _manual_insert_target(entry, canonical_content, insert_position)
        return ResolvedWorkspaceTarget(
            entry.block_id,
            revision_target_path(entry),
            resolved.before_hash,
            operation,
            target,
            canonical_content_sha256(target.to_json()),
        )
    if typed_operation is TargetedEditorialRevisionOperation.SET_TEXT_STYLE:
        if entry.kind not in {
            EditorialBlockKind.LEAD_PARAGRAPH,
            EditorialBlockKind.PARAGRAPH,
        }:
            raise EditorialBlockMissingError("editorial_block_missing")
        try:
            resolved = resolve_canonical_target(
                canonical_content,
                target,
                TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
            )
        except ValueError as exc:
            if "ambiguous" in str(exc):
                raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous") from exc
            raise EditorialBlockMissingError("editorial_block_missing") from exc
        return ResolvedWorkspaceTarget(
            entry.block_id,
            revision_target_path(entry),
            resolved.before_hash,
            operation,
            target,
            legacy_target_id,
        )
    if operation not in operations:
        if paragraph_enrichment_element_kind is not None and entry.kind in {
            EditorialBlockKind.LEAD_PARAGRAPH,
            EditorialBlockKind.PARAGRAPH,
        }:
            operations = (*operations, typed_operation.value)
        else:
            raise EditorialBlockMissingError("editorial_block_missing")
    if paragraph_enrichment_element_kind is not None:
        table_target = TargetedEditorialRevisionTarget(
            kind=TargetedEditorialRevisionTargetKind.ENRICHMENT_ELEMENT,
            element_kind=paragraph_enrichment_element_kind,
            placement=TargetedEditorialRevisionPlacement(
                kind=TargetedEditorialRevisionPlacementKind.AFTER_PARAGRAPH,
                anchor_block_id=entry.block_id,
            ),
        )
        return ResolvedWorkspaceTarget(
            entry.block_id,
            revision_target_path(entry),
            entry.content_sha256,
            operation,
            table_target,
            canonical_content_sha256(table_target.to_json()),
        )
    try:
        resolved = resolve_canonical_target(canonical_content, target, typed_operation)
    except ValueError as exc:
        if "ambiguous" in str(exc):
            raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous") from exc
        raise EditorialBlockMissingError("editorial_block_missing") from exc
    path = revision_target_path(entry)
    return ResolvedWorkspaceTarget(
        entry.block_id,
        path,
        resolved.before_hash,
        operation,
        target,
        legacy_target_id,
    )


def _manual_insert_target(
    entry: BlockRegistryEntry,
    canonical_content: Mapping[str, Any],
    position: str,
) -> tuple[TargetedEditorialRevisionTarget, Any]:
    """Resolve a registered paragraph anchor or lead/section container for insertion."""
    try:
        paragraph_target, _operations, _legacy_target_id = _target_for_entry(
            entry, canonical_content
        )
    except EditorialIdentityAmbiguousError:
        raise
    except ValueError as exc:
        raise EditorialBlockMissingError("editorial_block_missing") from exc

    if position in {"before", "after"}:
        if entry.kind is EditorialBlockKind.LEAD_PARAGRAPH:
            if paragraph_target.kind is not TargetedEditorialRevisionTargetKind.LEAD_PARAGRAPH:
                raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
            target = TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.LEAD,
                anchor_id=paragraph_target.stable_ids[0],
                insert_after=position == "after",
            )
        elif entry.kind is EditorialBlockKind.PARAGRAPH:
            if (
                paragraph_target.kind is not TargetedEditorialRevisionTargetKind.SECTION_PARAGRAPH
                or paragraph_target.parent_id is None
            ):
                raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
            target = TargetedEditorialRevisionTarget(
                kind=TargetedEditorialRevisionTargetKind.SECTION,
                stable_ids=(paragraph_target.parent_id,),
                anchor_id=paragraph_target.stable_ids[0],
                insert_after=position == "after",
            )
        else:
            raise EditorialBlockMissingError("editorial_block_missing")
    elif position == "end":
        if entry.kind is EditorialBlockKind.LEAD_PARAGRAPH:
            target = TargetedEditorialRevisionTarget(kind=TargetedEditorialRevisionTargetKind.LEAD)
        elif (
            entry.kind is EditorialBlockKind.SECTION_HEADING
            and paragraph_target.kind is TargetedEditorialRevisionTargetKind.SECTION
        ):
            target = paragraph_target
        else:
            raise EditorialBlockMissingError("editorial_block_missing")
    else:
        raise EditorialBlockMissingError("editorial_block_missing")

    try:
        resolved = resolve_canonical_target(
            canonical_content,
            target,
            TargetedEditorialRevisionOperation.INSERT_PARAGRAPH,
        )
    except ValueError as exc:
        if "ambiguous" in str(exc):
            raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous") from exc
        raise EditorialBlockMissingError("editorial_block_missing") from exc
    return target, resolved


def _enrichment_element_key(item: object, entry: BlockRegistryEntry) -> str:
    if isinstance(item, Mapping):
        for field_name in ("element_key", "key"):
            value = item.get(field_name)
            if isinstance(value, str) and value.strip():
                return value
    return entry.structural_pointer


def _enrichment_payload(enrichment: Mapping[str, Any]) -> EditorialEnrichmentV1:
    try:
        return editorial_enrichment_from_json(dict(enrichment))
    except (TypeError, ValueError) as exc:
        raise EditorialRegistryConflictError("editorial_registry_conflict") from exc


def resolve_enrichment_element_target(
    *,
    entry: BlockRegistryEntry,
    enrichment: Mapping[str, Any],
    operation: str,
) -> ResolvedWorkspaceTarget:
    """Resolve one enrichment element occurrence and its content CAS fence.

    The returned target has no placement: caption/rewrite/delete keep the base
    placement, and move is the only variant that carries a new anchor, which
    the caller supplies from its own typed patch.
    """
    kind = enrichment_element_kind(entry)
    if kind is None:
        raise EditorialBlockMissingError("editorial_block_missing")
    if entry.revision_status is EditorialRevisionStatus.NEEDS_REVIEW:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
    if operation not in _ENRICHMENT_ELEMENT_OPERATIONS[kind]:
        raise EditorialBlockMissingError("editorial_block_missing")
    item = read_pointer(enrichment, entry.structural_pointer)
    if not isinstance(item, Mapping):
        raise EditorialRegistryConflictError("editorial_registry_conflict")
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.ENRICHMENT_ELEMENT,
        element_kind=kind,
        element_key=_enrichment_element_key(item, entry),
    )
    return ResolvedWorkspaceTarget(
        entry.block_id,
        revision_target_path(entry),
        entry.content_sha256,
        operation,
        target,
        canonical_content_sha256(target.to_json()),
    )


def resolve_enrichment_order_target(
    *,
    entry: BlockRegistryEntry,
    enrichment: Mapping[str, Any],
    operation: str,
) -> ResolvedWorkspaceTarget:
    """Resolve the paragraph anchor of one reorder group and its group CAS fence."""
    if entry.source_stage is not EditorialSourceStage.SYNTHESIS or entry.kind not in {
        EditorialBlockKind.PARAGRAPH,
        EditorialBlockKind.LEAD_PARAGRAPH,
    }:
        raise EditorialBlockMissingError("editorial_block_missing")
    if entry.revision_status is EditorialRevisionStatus.NEEDS_REVIEW:
        raise EditorialIdentityAmbiguousError("editorial_identity_ambiguous")
    if operation != TargetedEditorialRevisionOperation.REORDER_ENRICHMENT_ELEMENTS.value:
        raise EditorialBlockMissingError("editorial_block_missing")
    target = TargetedEditorialRevisionTarget(
        kind=TargetedEditorialRevisionTargetKind.ENRICHMENT_ORDER,
        placement=TargetedEditorialRevisionPlacement(
            kind=TargetedEditorialRevisionPlacementKind.AFTER_PARAGRAPH,
            anchor_block_id=entry.block_id,
        ),
    )
    placement = EnrichmentPlacementV1(
        EnrichmentPlacementKind.AFTER_PARAGRAPH,
        anchor_block_id=entry.block_id,
    )
    before_hash = enrichment_order_group_hash(_enrichment_payload(enrichment), placement)
    return ResolvedWorkspaceTarget(
        entry.block_id,
        revision_target_path(entry),
        before_hash,
        operation,
        target,
        canonical_content_sha256(target.to_json()),
    )


def _enrichment_placement(
    placement_kind: str, placement: Mapping[str, Any]
) -> EnrichmentPlacementV1:
    """Typed placement for the shared ordering function; raises when malformed."""
    kind = EnrichmentPlacementKind(placement_kind)
    if kind is EnrichmentPlacementKind.AFTER_SECTION:
        section_index = int(placement["section_index"])
    else:
        section_index = None
    anchor_block_id = (
        UUID(str(placement["anchor_block_id"]))
        if kind is EnrichmentPlacementKind.AFTER_PARAGRAPH
        else None
    )
    return EnrichmentPlacementV1(
        kind=kind,
        section_index=section_index,
        anchor_block_id=anchor_block_id,
    )


def _after_lead_boundary(
    *,
    synthesis_entries: Sequence[BlockRegistryEntry],
    synthesis: Mapping[str, Any],
    publication_kind: PublicationKind | None,
) -> int:
    """Insertion index for ``after_lead`` elements in the workshop projection.

    The brief publication builder merges every overview section into the lead,
    so a brief places ``after_lead`` elements after the last merged overview
    section. Other publication kinds keep the historical boundary before the
    first section heading.
    """
    legacy_boundary = next(
        (index for index, entry in enumerate(synthesis_entries) if entry.kind == "section_heading"),
        len(synthesis_entries),
    )
    if publication_kind is not PublicationKind.BRIEF:
        return legacy_boundary
    sections = synthesis.get("sections")
    if not isinstance(sections, list):
        return legacy_boundary
    last_overview_index: int | None = None
    for section_index, section in enumerate(sections):
        if not isinstance(section, Mapping):
            continue
        if is_overview_section(section.get("kind"), section.get("heading")):
            last_overview_index = section_index
    if last_overview_index is None:
        return legacy_boundary
    overview_prefix = f"/sections/{last_overview_index}/"
    overview_entry_indices = [
        index
        for index, entry in enumerate(synthesis_entries)
        if entry.structural_pointer.startswith(overview_prefix)
    ]
    return max(overview_entry_indices) + 1 if overview_entry_indices else legacy_boundary


def project_blocks(
    *,
    entries: Sequence[BlockRegistryEntry],
    synthesis: Mapping[str, Any],
    enrichment: Mapping[str, Any] | None,
    record: WorkspaceSnapshotRecord | None = None,
    synthesis_artifact: ProductionArtifact | None = None,
    synthesis_read_sha256: str | None = None,
    enrichment_artifact: ProductionArtifact | None = None,
    enrichment_read_sha256: str | None = None,
    needs_review_ids: frozenset[UUID] = frozenset(),
    allow_operations: bool = True,
    allow_manual_paragraph_insertion: bool = False,
    allow_manual_paragraph_deletion: bool = False,
    allow_figure_insertion: bool = False,
    catalog_figure_ids: Mapping[UUID, str] | None = None,
    catalog_figure_captions: Mapping[UUID, str | None] | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    blocks: list[dict[str, object]] = []
    enrichments: list[dict[str, object]] = []
    outline: list[dict[str, object]] = []
    heading_children: dict[UUID, list[UUID]] = {}
    for entry in entries:
        binding_state: str | None = None
        if record is not None:
            resolved = resolve_occurrence(record, entry.block_id)
            if resolved.entry is None:
                raise EditorialRegistryConflictError("editorial_registry_conflict")
            entry = resolved.entry
            binding_state = resolved.binding_state
        source = synthesis if entry.source_stage is EditorialSourceStage.SYNTHESIS else enrichment
        if source is None:
            raise EditorialRegistryConflictError("editorial_registry_conflict")
        value = read_pointer(source, entry.structural_pointer)
        if canonical_content_sha256(value) != entry.content_sha256:
            raise EditorialRegistryConflictError("editorial_registry_conflict")
        if entry.kind in {"title", "section_heading"}:
            text_value = str(value)
        elif isinstance(value, Mapping):
            text_value = str(
                value.get("text")
                or value.get("caption")
                or value.get("title")
                or value.get("label")
                or value.get("name")
                or entry.kind.replace("_", " ").title()
            )
        else:
            text_value = str(value)
        evidence_refs = _project_evidence_refs(value)
        structured_table = (
            _project_structured_table(value)
            if entry.kind is EditorialBlockKind.TABLE
            and entry.source_stage is EditorialSourceStage.EDITORIAL_ENRICHMENT
            else None
        )
        structured_chart = (
            _project_structured_chart(value)
            if entry.kind is EditorialBlockKind.CHART
            and entry.source_stage is EditorialSourceStage.EDITORIAL_ENRICHMENT
            else None
        )
        structured_figure = (
            _project_structured_figure(
                value,
                catalog_figure_ids=catalog_figure_ids,
                catalog_figure_captions=catalog_figure_captions,
            )
            if entry.kind is EditorialBlockKind.FIGURE
            and entry.source_stage is EditorialSourceStage.EDITORIAL_ENRICHMENT
            else None
        )
        structured_diagram = (
            _project_structured_diagram(value)
            if entry.kind is EditorialBlockKind.DIAGRAM
            and entry.source_stage is EditorialSourceStage.EDITORIAL_ENRICHMENT
            else None
        )
        operations = (
            allowed_operations(
                entry,
                synthesis,
                allow_manual_paragraph_insertion=allow_manual_paragraph_insertion,
                allow_manual_paragraph_deletion=allow_manual_paragraph_deletion,
                allow_table_insertion=(
                    record is not None
                    and table_insertion_preparation_ready(
                        record=record,
                        entry=entry,
                        synthesis_artifact=synthesis_artifact,
                        synthesis_read_sha256=synthesis_read_sha256,
                        enrichment_artifact=enrichment_artifact,
                        enrichment_read_sha256=enrichment_read_sha256,
                        anchor_registered=True,
                    )
                ),
                allow_bar_chart_insertion=(
                    record is not None
                    and bar_chart_insertion_preparation_ready(
                        record=record,
                        entry=entry,
                        synthesis_artifact=synthesis_artifact,
                        synthesis_read_sha256=synthesis_read_sha256,
                        enrichment_artifact=enrichment_artifact,
                        enrichment_read_sha256=enrichment_read_sha256,
                        anchor_registered=True,
                    )
                ),
                allow_diagram_insertion=(
                    record is not None
                    and diagram_insertion_preparation_ready(
                        record=record,
                        entry=entry,
                        synthesis_artifact=synthesis_artifact,
                        synthesis_read_sha256=synthesis_read_sha256,
                        enrichment_artifact=enrichment_artifact,
                        enrichment_read_sha256=enrichment_read_sha256,
                        anchor_registered=True,
                    )
                ),
                allow_figure_insertion=(
                    allow_figure_insertion
                    and record is not None
                    and table_insertion_preparation_ready(
                        record=record,
                        entry=entry,
                        synthesis_artifact=synthesis_artifact,
                        synthesis_read_sha256=synthesis_read_sha256,
                        enrichment_artifact=enrichment_artifact,
                        enrichment_read_sha256=enrichment_read_sha256,
                        anchor_registered=True,
                    )
                    and entry.source_stage is EditorialSourceStage.SYNTHESIS
                    and entry.kind
                    in {
                        EditorialBlockKind.PARAGRAPH,
                        EditorialBlockKind.LEAD_PARAGRAPH,
                    }
                ),
            )
            if allow_operations and entry.revision_status is EditorialRevisionStatus.READY
            else ()
        )
        legacy_target_id: str | None = None
        if entry.source_stage is EditorialSourceStage.SYNTHESIS:
            try:
                _target, _operations, legacy_target_id = _target_for_entry(entry, synthesis)
            except EditorialIdentityAmbiguousError:
                legacy_target_id = None
        before_hash = entry.content_sha256
        if operations and entry.source_stage is EditorialSourceStage.SYNTHESIS:
            try:
                before_hash = resolve_workspace_target(
                    entry=entry,
                    canonical_content=synthesis,
                    operation=operations[0],
                ).before_hash
            except EditorialIdentityAmbiguousError:
                # Duplicate content elsewhere in the occurrence makes the target
                # ambiguous on the full payload: do not advertise a dead control.
                operations = ()
        block: dict[str, object] = {
            "block_id": str(entry.block_id),
            "kind": entry.kind,
            "parent_block_id": (
                str(entry.parent_block_id) if entry.parent_block_id is not None else None
            ),
            "position": entry.position,
            "text": text_value,
            "evidence_refs": evidence_refs,
            "table": structured_table,
            "chart": structured_chart,
            "figure": structured_figure,
            "diagram": structured_diagram,
            "revision_target": {
                "block_id": str(entry.block_id),
                "legacy_target_id": legacy_target_id,
            },
            "before_hash": before_hash,
            "allowed_operations": list(operations),
            "revision_status": (
                "needs_review"
                if binding_state == "ambiguous"
                or entry.revision_status is EditorialRevisionStatus.NEEDS_REVIEW
                or entry.block_id in needs_review_ids
                else "stale"
                if binding_state == "stale"
                else "ready"
            ),
        }
        blocks.append(block)
        if entry.kind == "section_heading":
            outline.append(
                {
                    "block_id": str(entry.block_id),
                    "label": text_value,
                    "children": [],
                }
            )
        elif entry.parent_block_id is not None:
            heading_children.setdefault(entry.parent_block_id, []).append(entry.block_id)
        if entry.source_stage is EditorialSourceStage.EDITORIAL_ENRICHMENT:
            enrichments.append(block)
    for node in outline:
        heading_id = UUID(str(node["block_id"]))
        node["children"] = [str(item) for item in heading_children.get(heading_id, [])]
    synthesis_entries = [entry for entry in entries if entry.source_stage == "synthesis"]
    enrichment_entries = [
        entry for entry in entries if entry.source_stage == "editorial_enrichment"
    ]
    block_by_id = {UUID(str(block["block_id"])): block for block in blocks}
    synthesis_blocks = [block_by_id[entry.block_id] for entry in synthesis_entries]
    enrichment_blocks_by_id = {UUID(str(block["block_id"])): block for block in enrichments}
    insertions: dict[int, list[tuple[int, EnrichmentElementRef, str, dict[str, object]]]] = {}
    stale_enrichments: list[tuple[int, str, dict[str, object]]] = []
    order_entries: list[EnrichmentOrderEntry] = []
    placement_by_block: dict[UUID, EnrichmentPlacementV1] = {}
    ref_by_block: dict[UUID, EnrichmentElementRef] = {}
    entry_by_block = {entry.block_id: entry for entry in enrichment_entries}
    section_count = len(synthesis.get("sections", []))
    for entry in enrichment_entries:
        if enrichment is None:
            raise EditorialRegistryConflictError("editorial_registry_conflict")
        item = read_pointer(enrichment, entry.structural_pointer)
        if not isinstance(item, Mapping):
            raise EditorialRegistryConflictError("editorial_registry_conflict")
        placement = item.get("placement")
        if not isinstance(placement, Mapping) or not isinstance(placement.get("kind"), str):
            raise EditorialRegistryConflictError("editorial_registry_conflict")
        placement_kind = str(placement["kind"])
        try:
            typed_placement = _enrichment_placement(placement_kind, placement)
        except (KeyError, TypeError, ValueError):
            typed_placement = None
        section_index: int | None = None
        stale_anchor = False
        if placement_kind == "after_lead":
            boundary = _after_lead_boundary(
                synthesis_entries=synthesis_entries,
                synthesis=synthesis,
                publication_kind=record.publication_kind if record is not None else None,
            )
            placement_rank = 0
        elif placement_kind == "after_section":
            try:
                section_index = int(placement["section_index"])
            except (KeyError, TypeError, ValueError) as exc:
                raise EditorialRegistryConflictError("editorial_registry_conflict") from exc
            section_prefix = f"/sections/{section_index}/"
            matches = [
                index
                for index, candidate in enumerate(synthesis_entries)
                if candidate.structural_pointer.startswith(section_prefix)
            ]
            if not matches:
                raise EditorialWorkspaceError("editorial_anchor_stale")
            boundary = max(matches) + 1
            placement_rank = section_index + 1
        elif placement_kind == "after_paragraph":
            try:
                anchor_block_id = UUID(str(placement["anchor_block_id"]))
                resolved_anchor = (
                    resolve_paragraph_anchor(record, anchor_block_id, synthesis=synthesis)
                    if record is not None
                    else None
                )
            except (KeyError, TypeError, ValueError, EditorialWorkspaceError):
                resolved_anchor = None
            anchor_index = (
                next(
                    (
                        index
                        for index, synthesis_entry in enumerate(synthesis_entries)
                        if synthesis_entry.block_id == resolved_anchor.block_id
                    ),
                    None,
                )
                if resolved_anchor is not None
                else None
            )
            if anchor_index is None:
                stale_anchor = True
            else:
                boundary = anchor_index + 1
                placement_rank = 0
        elif placement_kind in {"after_timeline", "end"}:
            boundary = len(synthesis_entries)
            placement_rank = section_count + (1 if placement_kind == "after_timeline" else 2)
        else:
            raise EditorialRegistryConflictError("editorial_registry_conflict")
        element_key = _enrichment_element_key(item, entry)
        enrichment_block = enrichment_blocks_by_id[entry.block_id]
        enrichment_block["element_kind"] = entry.kind.value
        enrichment_block["element_key"] = element_key
        enrichment_block["caption"] = (
            item.get("caption") if isinstance(item.get("caption"), str) else None
        )
        if stale_anchor:
            enrichment_block["revision_status"] = "stale"
            enrichment_block["allowed_operations"] = []
            enrichment_block["order"] = None
            stale_enrichments.append((entry.position, element_key, enrichment_block))
            continue
        if typed_placement is None:
            raise EditorialRegistryConflictError("editorial_registry_conflict")
        element_kind = EditorialEnrichmentElementKind(entry.kind.value)
        element_ref = EnrichmentElementRef(element_kind, element_key)
        placement_by_block[entry.block_id] = typed_placement
        ref_by_block[entry.block_id] = element_ref
        order_entries.append(
            EnrichmentOrderEntry(
                kind=element_kind,
                key=element_key,
                placement=typed_placement,
                family_index=entry.position,
                group_order=(item["group_order"] if type(item.get("group_order")) is int else None),
            )
        )
        insertions.setdefault(boundary, []).append(
            (placement_rank, element_ref, element_key, enrichment_block)
        )

    order_rank = enrichment_order_rank_from_entries(order_entries)
    group_sizes: dict[EnrichmentPlacementV1, int] = {}
    for placement in placement_by_block.values():
        group_sizes[placement] = group_sizes.get(placement, 0) + 1
    for block_id, element_ref in ref_by_block.items():
        block = enrichment_blocks_by_id[block_id]
        if element_ref in order_rank:
            block["order"] = order_rank[element_ref]
        entry = entry_by_block[block_id]
        placement = placement_by_block[block_id]
        if (
            allow_operations
            and entry.revision_status is EditorialRevisionStatus.READY
            # Only the after_paragraph placement group is addressable by the
            # reorder request (a paragraph anchor); advertising it elsewhere
            # would offer an operation the resolver cannot target.
            and placement.kind is EnrichmentPlacementKind.AFTER_PARAGRAPH
            and group_sizes[placement] >= 2
        ):
            block_operations = block.get("allowed_operations")
            if isinstance(block_operations, list):
                block_operations.append(
                    TargetedEditorialRevisionOperation.REORDER_ENRICHMENT_ELEMENTS.value
                )

    ordered_blocks: list[dict[str, object]] = []
    ordered_enrichments: list[dict[str, object]] = []
    for boundary in range(len(synthesis_blocks) + 1):
        attached = sorted(
            insertions.get(boundary, []),
            key=lambda item: (item[0], order_rank[item[1]], item[2]),
        )
        for _rank, _element_ref, _key, block in attached:
            ordered_blocks.append(block)
            ordered_enrichments.append(block)
        if boundary < len(synthesis_blocks):
            ordered_blocks.append(synthesis_blocks[boundary])
    ordered_enrichments.extend(
        block for _position, _element_key, block in sorted(stale_enrichments)
    )
    blocks = ordered_blocks
    enrichments = ordered_enrichments
    return blocks, enrichments, outline


def _project_structured_table(value: Any) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    title = value.get("title")
    columns = value.get("columns")
    rows = value.get("rows")
    placement = value.get("placement")
    key = value.get("key")
    table_kind = value.get("kind")
    if (
        not isinstance(key, str)
        or not isinstance(table_kind, str)
        or table_kind not in {kind.value for kind in EnrichmentTableKind}
        or not isinstance(title, str)
        or not isinstance(columns, list)
        or not isinstance(rows, list)
        or not isinstance(placement, Mapping)
        or not isinstance(placement.get("kind"), str)
    ):
        return None
    placement_kind = placement["kind"]
    if placement_kind not in {
        "after_paragraph",
        "after_lead",
        "after_timeline",
        "after_section",
        "end",
    }:
        return None
    projected_columns = [
        {"key": column["key"], "label": column["label"]}
        for column in columns
        if isinstance(column, Mapping)
        and isinstance(column.get("key"), str)
        and isinstance(column.get("label"), str)
    ]
    projected_rows = [
        {
            "cells": list(row["cells"]),
            "evidence_refs": _project_evidence_refs(row),
        }
        for row in rows
        if isinstance(row, Mapping)
        and isinstance(row.get("cells"), list)
        and all(isinstance(cell, str) for cell in row["cells"])
    ]
    if len(projected_columns) != len(columns) or len(projected_rows) != len(rows):
        return None
    anchor_block_id = placement.get("anchor_block_id")
    if anchor_block_id is not None and not isinstance(anchor_block_id, str):
        anchor_block_id = None
    if placement_kind == "after_paragraph" and anchor_block_id is None:
        return None
    return {
        "key": key,
        "kind": table_kind,
        "title": title,
        "caption": value.get("caption") if isinstance(value.get("caption"), str) else None,
        "columns": projected_columns,
        "rows": projected_rows,
        "evidence_refs": _project_evidence_refs(value),
        "anchor_block_id": anchor_block_id,
        "placement": placement_kind,
    }


def _project_structured_chart(value: Any) -> dict[str, object] | None:
    if not isinstance(value, Mapping) or value.get("kind") != "bar":
        return None
    points = value.get("points")
    placement = value.get("placement")
    if not isinstance(points, list) or not isinstance(placement, Mapping):
        return None
    projected_points: list[dict[str, object]] = []
    for point in points:
        if not isinstance(point, Mapping) or not isinstance(point.get("value"), str):
            return None
        refs = _project_evidence_refs(point)
        if not refs or not isinstance(point.get("label"), str):
            return None
        projected_points.append(
            {
                "label": point["label"],
                "value": point["value"],
                "evidence_refs": refs,
            }
        )
    return {
        "key": value.get("key"),
        "kind": "bar",
        "title": value.get("title"),
        "caption": value.get("caption"),
        "legend": list(
            dict.fromkeys(point.get("series") for point in points if isinstance(point, Mapping))
        ),
        "category_axis_label": value.get("category_axis_label"),
        "value_axis_label": value.get("value_axis_label"),
        "unit": value.get("unit"),
        "points": projected_points,
        "anchor_block_id": placement.get("anchor_block_id"),
    }


def _project_structured_diagram(value: Any) -> dict[str, object] | None:
    """Bounded diagram projection for the workshop inspector.

    Only the composition fields the analyst compares are exposed; evidence
    handles stay on the block, and no compiled asset is fetched here.
    """
    if not isinstance(value, Mapping):
        return None
    nodes = value.get("nodes")
    edges = value.get("edges")
    groups = value.get("groups")
    placement = value.get("placement")
    if (
        not isinstance(value.get("key"), str)
        or not isinstance(value.get("title"), str)
        or not isinstance(value.get("direction"), str)
        or not isinstance(nodes, list)
        or not isinstance(edges, list)
        or not isinstance(groups, list)
        or not isinstance(placement, Mapping)
        or not isinstance(placement.get("kind"), str)
    ):
        return None
    if (
        len(nodes) > _MAX_PROJECTED_DIAGRAM_NODES
        or len(edges) > _MAX_PROJECTED_DIAGRAM_EDGES
        or len(groups) > _MAX_PROJECTED_DIAGRAM_GROUPS
    ):
        return None
    placement_kind = placement["kind"]
    if placement_kind not in {
        "after_paragraph",
        "after_lead",
        "after_timeline",
        "after_section",
        "end",
    }:
        return None
    anchor_block_id = placement.get("anchor_block_id")
    if not isinstance(anchor_block_id, str):
        anchor_block_id = None
    if placement_kind == "after_paragraph" and anchor_block_id is None:
        return None
    projected_nodes: list[dict[str, object]] = []
    for node in nodes:
        if (
            not isinstance(node, Mapping)
            or not isinstance(node.get("node_id"), str)
            or not isinstance(node.get("label"), str)
        ):
            return None
        projected_nodes.append(
            {
                "node_id": node["node_id"],
                "label": node["label"],
                "role": node.get("role") if isinstance(node.get("role"), str) else None,
            }
        )
    projected_edges: list[dict[str, object]] = []
    for edge in edges:
        if (
            not isinstance(edge, Mapping)
            or not isinstance(edge.get("source_node_id"), str)
            or not isinstance(edge.get("target_node_id"), str)
        ):
            return None
        projected_edges.append(
            {
                "source_node_id": edge["source_node_id"],
                "target_node_id": edge["target_node_id"],
                "label": edge.get("label") if isinstance(edge.get("label"), str) else None,
            }
        )
    projected_groups: list[dict[str, object]] = []
    for group in groups:
        if (
            not isinstance(group, Mapping)
            or not isinstance(group.get("group_id"), str)
            or not isinstance(group.get("label"), str)
            or not isinstance(group.get("node_ids"), list)
            or not all(isinstance(item, str) for item in group["node_ids"])
        ):
            return None
        projected_groups.append(
            {
                "group_id": group["group_id"],
                "label": group["label"],
                "node_ids": list(group["node_ids"]),
            }
        )
    return {
        "key": value["key"],
        "kind": value.get("kind") if isinstance(value.get("kind"), str) else None,
        "title": value["title"],
        "caption": value.get("caption") if isinstance(value.get("caption"), str) else None,
        "direction": value["direction"],
        "profile": value.get("profile") if isinstance(value.get("profile"), str) else None,
        "nodes": projected_nodes,
        "edges": projected_edges,
        "groups": projected_groups,
        "anchor_block_id": anchor_block_id,
        "placement": placement_kind,
    }


def _project_structured_figure(
    value: Any,
    *,
    catalog_figure_ids: Mapping[UUID, str] | None = None,
    catalog_figure_captions: Mapping[UUID, str | None] | None = None,
) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    resolved = value.get("resolved_figure")
    placement = value.get("placement")
    locator = value.get("locator")
    if (
        not isinstance(value.get("key"), str)
        or not isinstance(value.get("caption"), str)
        or not isinstance(value.get("provenance"), str)
        or not isinstance(value.get("source_url"), str)
        or not isinstance(value.get("inclusion_status"), str)
        or not isinstance(resolved, Mapping)
        or not isinstance(placement, Mapping)
        or not isinstance(placement.get("kind"), str)
        or not isinstance(locator, Mapping)
        or not isinstance(resolved.get("sha256"), str)
        or not isinstance(resolved.get("mime_type"), str)
        or type(resolved.get("byte_size")) is not int
    ):
        return None
    placement_kind = placement["kind"]
    if placement_kind not in {
        "after_paragraph",
        "after_lead",
        "after_timeline",
        "after_section",
        "end",
    }:
        return None
    anchor_block_id = placement.get("anchor_block_id")
    if anchor_block_id is not None and not isinstance(anchor_block_id, str):
        anchor_block_id = None
    if placement_kind == "after_paragraph" and anchor_block_id is None:
        return None
    source_figure_id = resolved.get("figure_id")
    try:
        canonical_figure_id = UUID(source_figure_id) if isinstance(source_figure_id, str) else None
    except ValueError:
        canonical_figure_id = None
    return {
        "key": value["key"],
        "catalog_figure_id": (
            catalog_figure_ids.get(canonical_figure_id)
            if catalog_figure_ids is not None and canonical_figure_id is not None
            else None
        ),
        "original_caption": (
            catalog_figure_captions.get(canonical_figure_id)
            if catalog_figure_captions is not None and canonical_figure_id is not None
            else None
        ),
        "caption": value["caption"],
        "source_url": value["source_url"],
        "provenance": value["provenance"],
        "source": resolved.get("source"),
        "sha256": resolved["sha256"],
        "mime_type": resolved["mime_type"],
        "byte_size": resolved["byte_size"],
        "width": value.get("width") if type(value.get("width")) is int else None,
        "height": value.get("height") if type(value.get("height")) is int else None,
        "status": value["inclusion_status"],
        "order": value.get("order") if type(value.get("order")) is int else None,
        "anchor_block_id": anchor_block_id,
        "placement": placement_kind,
        "page": locator.get("page") if type(locator.get("page")) is int else None,
        "section": locator.get("section") if isinstance(locator.get("section"), str) else None,
    }


def _project_evidence_refs(value: Any) -> list[dict[str, object]]:
    references: dict[str, dict[str, object]] = {}

    def visit(item: Any) -> None:
        if isinstance(item, Mapping):
            raw_refs = item.get("evidence_refs")
            if isinstance(raw_refs, list):
                for reference in raw_refs:
                    if isinstance(reference, Mapping):
                        normalized = {str(key): value for key, value in reference.items()}
                        key = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
                        references[key] = normalized
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return [references[key] for key in sorted(references)]
