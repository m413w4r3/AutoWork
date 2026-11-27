"""Rebuild the exact, policy-checked context for an editorial discussion turn."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict, cast
from uuid import UUID

from cti_app.application.editorial_conversation_turns import (
    EditorialDiscussionContext,
    EditorialDiscussionObjective,
    EditorialParagraphEvidenceContext,
    bound_editorial_discussion_history,
)
from cti_app.application.editorial_thread_common import (
    EditorialThreadRequest,
    decode_thread_request_envelope,
)
from cti_app.application.editorial_threads import EditorialThreadApplicationError
from cti_app.application.editorial_visual_revision import VisualRevisionContext
from cti_app.application.editorial_workspace import EditorialWorkspaceService
from cti_app.application.editorial_workspace.registry import (
    WorkspaceOccurrenceResolution,
    bar_chart_insertion_preparation_ready,
    read_pointer,
    revision_target_path,
    table_insertion_preparation_ready,
)
from cti_app.application.model_gateway import ModelAttachment
from cti_app.application.persistence import UnitOfWorkFactory
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.production_editorial_enrichment import (
    build_editorial_enrichment_evidence_pack,
)
from cti_app.application.production_synthesis import (
    SynthesisAccessPolicyV1,
    build_synthesis_access_policy,
    build_synthesis_evidence_pack,
    canonical_extraction_hash,
    synthesis_access_policy_hash,
)
from cti_app.application.source_figure_inventory import MAX_SOURCE_FIGURE_BYTES
from cti_app.domain.classification import TLP
from cti_app.domain.collection import CollectionState
from cti_app.domain.editorial_thread import (
    EditorialBindingState,
    EditorialThread,
    EditorialThreadBinding,
    EditorialThreadEvent,
    EditorialThreadEventKind,
    EditorialThreadRecord,
)
from cti_app.domain.model_runs import EDITORIAL_DISCUSSION_PROMPT_ID
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
    ProductionInputSnapshot,
)
from cti_app.domain.production_editorial_enrichment import (
    MAX_BAR_CHART_POINTS,
    EditorialEnrichmentElementKind,
    SourceFigureInclusionStatus,
    editorial_enrichment_from_json,
)
from cti_app.domain.production_editorial_revision import TargetedEditorialRevisionOperation
from cti_app.domain.production_extraction import (
    ProductionExtractionV1,
    production_extraction_from_json,
)
from cti_app.domain.production_relevance import (
    RelevanceProjectionV1,
    relevance_projection_from_json,
    validate_relevance_projection_lineage,
)
from cti_app.domain.production_synthesis import (
    EvidenceKind,
    ExtractionEvidenceRefV1,
    extraction_evidence_refs_v1,
    production_synthesis_from_json,
)

_EDITORIAL_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


class EditorialWorkspaceBlock(TypedDict, total=False):
    block_id: str
    kind: str
    parent_block_id: str | None
    position: int
    text: str
    revision_status: str
    evidence_refs: list[object]


class EditorialEvidenceReference(TypedDict):
    source_document_id: str
    kind: str
    evidence_key: str


class EditorialEvidenceEntry(TypedDict):
    handle: str
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class EditorialDiscussionHistoryEntry:
    speaker: str
    text: str


@dataclass(frozen=True, slots=True)
class PreparedEditorialDiscussion:
    record: EditorialThreadRecord
    send_event: EditorialThreadEvent
    instruction: str
    context: EditorialDiscussionContext
    external_llm_allowed: bool
    objective: EditorialDiscussionObjective
    include_image: bool = False


@dataclass(frozen=True, slots=True)
class _EditorialDiscussionContextBase:
    section_title: str
    block_text: str
    adjacent_paragraphs: tuple[str, ...]
    admitted_evidence: tuple[dict[str, object], ...]
    access_policy: SynthesisAccessPolicyV1
    current_subject_tlp: TLP
    subject_tlp_tightened: bool
    proposal_snapshot_id: UUID | None
    proposal_target_path: str | None
    proposal_operations: tuple[str, ...]
    proposal_before_hash: str | None
    proposal_base_sha256: str | None
    paragraph_evidence_context: EditorialParagraphEvidenceContext | None
    proposal_enrichment_context: Mapping[str, object] | None


class EditorialDiscussionContextBuilder:
    """Resolve, rebuild, and policy-check discussion context from canonical state."""

    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        workspace_service: EditorialWorkspaceService,
        artifact_store: ProductionArtifactStore,
    ) -> None:
        self._uow_factory = uow_factory
        self._workspace = workspace_service
        self._artifact_store = artifact_store

    async def prepare_job(self, job_id: UUID) -> PreparedEditorialDiscussion:
        async with self._uow_factory() as uow:
            job = await uow.editorial_threads.get_job(job_id)
            if job is None:
                raise EditorialThreadApplicationError("editorial_thread_job_not_found")
            record = await uow.editorial_threads.get(job.thread_id)
        if record is None or record.thread.model_conversation_id is None:
            raise EditorialThreadApplicationError("editorial_thread_not_found")
        send_event = next(
            (
                event
                for event in record.events
                if event.id == job.send_event_id
                and event.kind is EditorialThreadEventKind.USER_MESSAGE
            ),
            None,
        )
        if send_event is None or send_event.payload_blob_ref is None:
            raise EditorialThreadApplicationError("editorial_thread_message_missing")
        request = await self._read_event_request(send_event, "editorial_thread_message_corrupt")
        objective = EditorialDiscussionObjective(request.objective)
        instruction = request.instruction
        context_base = await self._load_base(record.thread)
        history: list[EditorialDiscussionHistoryEntry] = []
        for event in record.events:
            if event.sequence >= send_event.sequence or event.payload_blob_ref is None:
                continue
            if event.kind not in {
                EditorialThreadEventKind.USER_MESSAGE,
                EditorialThreadEventKind.BRIDGE_REPLY,
            }:
                continue
            if event.kind is EditorialThreadEventKind.USER_MESSAGE:
                prior_request = await self._read_event_request(
                    event, "editorial_context_unavailable"
                )
                prior_text = prior_request.instruction
            else:
                prior_text = await self._read_event_text(event, "editorial_context_unavailable")
            history.append(
                EditorialDiscussionHistoryEntry(
                    "Utilisateur"
                    if event.kind is EditorialThreadEventKind.USER_MESSAGE
                    else "Bridge",
                    prior_text,
                )
            )
        context = self._compose_context(
            context_base,
            instruction,
            tuple(history),
            include_image=request.include_image,
        )
        return PreparedEditorialDiscussion(
            record=record,
            send_event=send_event,
            instruction=instruction,
            context=context,
            external_llm_allowed=context.effective_tlp is not TLP.RED,
            objective=objective,
            include_image=request.include_image,
        )

    async def build(
        self,
        thread: EditorialThread,
        instruction: str,
        history: tuple[EditorialDiscussionHistoryEntry, ...],
    ) -> EditorialDiscussionContext:
        """Build context from the thread's current pinned occurrence and history."""
        base = await self._load_base(thread)
        return self._compose_context(base, instruction, history)

    async def build_manual(
        self, subject_id: UUID, occurrence_id: UUID
    ) -> EditorialDiscussionContext:
        """Build local evidence validation context without creating a thread or model turn."""
        try:
            resolution = await self._workspace.resolve_occurrence(subject_id, occurrence_id)
        except Exception:
            raise EditorialThreadApplicationError("editorial_context_unavailable") from None
        if (
            resolution.entry is None
            or resolution.binding_state != EditorialBindingState.VALID.value
            or resolution.artifact_id is None
            or resolution.artifact_version is None
            or resolution.canonical_sha256 is None
        ):
            raise EditorialThreadApplicationError("editorial_context_unavailable")
        origin = EditorialThreadBinding(
            subject_id=subject_id,
            production_run_id=resolution.record.production_run_id,
            occurrence_id=occurrence_id,
            artifact_id=resolution.artifact_id,
            artifact_version=resolution.artifact_version,
            canonical_sha256=resolution.canonical_sha256,
        )
        base = await self._load_base(
            origin,
            require_external_llm=False,
            include_manual_source_figure=True,
        )
        return self._compose_context(base, "", ())

    async def resolve_image_attachment(
        self, prepared: PreparedEditorialDiscussion
    ) -> ModelAttachment:
        """Recheck disclosure policy and read the target figure's pinned bytes."""
        context = prepared.context
        pinned = context.proposal_enrichment_context
        if (
            not prepared.include_image
            or not context.include_image
            or prepared.objective is not EditorialDiscussionObjective.PROPOSAL
            or not prepared.external_llm_allowed
            or context.effective_tlp is TLP.RED
            or pinned is None
            or pinned.get("mode") != "element"
            or pinned.get("element_kind") != EditorialEnrichmentElementKind.FIGURE.value
            or "update_visual_caption" not in context.proposal_operations
        ):
            if not prepared.external_llm_allowed or context.effective_tlp is TLP.RED:
                raise EditorialThreadApplicationError("external_llm_blocked")
            raise EditorialThreadApplicationError("editorial_image_unavailable")

        try:
            current = await self._load_base(prepared.record.thread, require_external_llm=True)
        except EditorialThreadApplicationError:
            raise
        except Exception:
            raise EditorialThreadApplicationError("editorial_image_unavailable") from None
        fresh = current.proposal_enrichment_context
        identity_fields = (
            "element_key",
            "base_artifact_id",
            "base_artifact_version",
            "base_input_hash",
            "base_canonical_sha256",
            "production_run_id",
            "subject_id",
            "production_input_hash",
        )
        if (
            not current.access_policy.external_llm_allowed
            or current.access_policy.effective_tlp is TLP.RED
            or current.subject_tlp_tightened
            or fresh is None
            or fresh.get("element_kind") != EditorialEnrichmentElementKind.FIGURE.value
            or any(fresh.get(field) != pinned.get(field) for field in identity_fields)
        ):
            if (
                not current.access_policy.external_llm_allowed
                or current.access_policy.effective_tlp is TLP.RED
                or current.subject_tlp_tightened
            ):
                raise EditorialThreadApplicationError("external_llm_blocked")
            raise EditorialThreadApplicationError("editorial_image_unavailable")

        try:
            content = fresh.get("base_content")
            entry = fresh.get("entry")
            if not isinstance(content, Mapping) or not hasattr(entry, "structural_pointer"):
                raise ValueError("pinned_figure_context_invalid")
            enrichment = editorial_enrichment_from_json(dict(content))
            origin = prepared.record.thread.origin
            if (
                enrichment.subject_id != origin.subject_id
                or enrichment.production_input_hash != fresh.get("production_input_hash")
                or fresh.get("production_run_id") != origin.production_run_id
            ):
                raise ValueError("pinned_figure_lineage_invalid")
            element = read_pointer(content, entry.structural_pointer)
            element_key = fresh.get("element_key")
            if (
                not isinstance(element, Mapping)
                or element.get("key") != element_key
                or not isinstance(element_key, str)
            ):
                raise ValueError("pinned_figure_element_invalid")
            figures = [item for item in enrichment.source_figures if item.key == element_key]
            if len(figures) != 1:
                raise ValueError("pinned_figure_element_missing")
            figure = figures[0]
            resolved = figure.resolved_figure
            if (
                figure.inclusion_status is not SourceFigureInclusionStatus.INCLUDED
                or resolved is None
                or resolved.source_document_id != figure.source_document_id
                or resolved.mime_type not in _EDITORIAL_IMAGE_MIME_TYPES
                or resolved.blob_id is None
                or resolved.sha256 is None
                or resolved.byte_size is None
                or not 0 < resolved.byte_size <= MAX_SOURCE_FIGURE_BYTES
            ):
                raise ValueError("pinned_figure_asset_invalid")
            async with self._uow_factory() as uow:
                subject = await uow.subjects.get(origin.subject_id)
                run = await uow.production_runs.get_current_for_subject(origin.subject_id)
                source_document = await uow.source_documents.get(resolved.source_document_id)
                if (
                    subject is None
                    or subject.id != origin.subject_id
                    or run is None
                    or run.id != origin.production_run_id
                    or source_document is None
                    or source_document.id != resolved.source_document_id
                    or source_document.subject_id != origin.subject_id
                ):
                    raise ValueError("pinned_figure_scope_invalid")
                if source_document.source_collection_id is not None:
                    collection = await uow.source_collections.get(
                        source_document.source_collection_id
                    )
                    if (
                        collection is None
                        or collection.subject_id != origin.subject_id
                        or collection.state
                        not in {
                            CollectionState.ARCHIVED,
                            CollectionState.EXTRACTED,
                            CollectionState.COMPLETED,
                        }
                        or (
                            collection.source_document_id is not None
                            and collection.source_document_id != source_document.id
                        )
                    ):
                        raise ValueError("pinned_figure_collection_invalid")
                blob = await uow.blobs.get(resolved.blob_id)
                if (
                    blob is None
                    or blob.descriptor.sha256 != resolved.sha256
                    or blob.descriptor.size != resolved.byte_size
                    or blob.descriptor.mime_type != resolved.mime_type
                    or blob.descriptor.size > MAX_SOURCE_FIGURE_BYTES
                ):
                    raise ValueError("pinned_figure_blob_invalid")
            image_bytes = await self._artifact_store.read_bytes(
                resolved.blob_id, max_bytes=MAX_SOURCE_FIGURE_BYTES
            )
            if (
                len(image_bytes) != resolved.byte_size
                or hashlib.sha256(image_bytes).hexdigest() != resolved.sha256
            ):
                raise ValueError("pinned_figure_bytes_invalid")
            return ModelAttachment(
                element_key=element_key,
                mime_type=resolved.mime_type,
                byte_length=len(image_bytes),
                sha256=resolved.sha256,
                content=image_bytes,
            )
        except EditorialThreadApplicationError:
            raise
        except Exception:
            raise EditorialThreadApplicationError("editorial_image_unavailable") from None

    async def _load_base(
        self,
        thread: EditorialThread | EditorialThreadBinding,
        *,
        require_external_llm: bool = True,
        include_manual_source_figure: bool = False,
    ) -> _EditorialDiscussionContextBase:
        origin = thread.origin if isinstance(thread, EditorialThread) else thread
        try:
            resolution = await self._workspace.resolve_occurrence(
                origin.subject_id, origin.occurrence_id
            )
            snapshot_view = await self._workspace.snapshot(origin.subject_id)
        except Exception:
            raise EditorialThreadApplicationError("editorial_context_unavailable") from None
        stage = getattr(resolution.entry, "source_stage", None)
        stage_value = getattr(stage, "value", stage)
        pinned_artifact_id: object
        pinned_version: object
        pinned_sha256: object
        if stage_value == "editorial_enrichment":
            pinned_artifact_id = snapshot_view.get("enrichment_artifact_id")
            pinned_version = snapshot_view.get("enrichment_version")
            # The public snapshot DTO pins the enrichment artifact identity but
            # not its canonical hash; the resolution carries the exact hash.
            pinned_sha256 = resolution.canonical_sha256
        else:
            pinned_artifact_id = snapshot_view.get("synthesis_artifact_id")
            pinned_version = snapshot_view.get("synthesis_version")
            pinned_sha256 = snapshot_view.get("synthesis_canonical_sha256")
        if (
            resolution.entry is None
            or resolution.binding_state != EditorialBindingState.VALID.value
            or resolution.record.production_run_id != origin.production_run_id
            or resolution.entry.block_id != origin.occurrence_id
            or resolution.artifact_id is None
            or resolution.artifact_version is None
            or resolution.canonical_sha256 is None
            or snapshot_view.get("production_run_id") != str(origin.production_run_id)
            or pinned_artifact_id != str(resolution.artifact_id)
            or pinned_version != resolution.artifact_version
            or pinned_sha256 != resolution.canonical_sha256
        ):
            raise EditorialThreadApplicationError("editorial_context_unavailable")

        blocks = _workspace_blocks(snapshot_view.get("blocks"))
        raw_target = next(
            (
                block
                for block in blocks
                if isinstance(block, dict)
                and str(block.get("block_id")) == str(origin.occurrence_id)
            ),
            None,
        )
        if not isinstance(raw_target, dict):
            raise EditorialThreadApplicationError("editorial_context_unavailable")
        target = cast(EditorialWorkspaceBlock, raw_target)
        if target.get("revision_status") != "ready":
            raise EditorialThreadApplicationError("editorial_context_unavailable")
        target_text = target.get("text")
        if not isinstance(target_text, str):
            raise EditorialThreadApplicationError("editorial_context_unavailable")
        section_title = _section_title(target, blocks)
        adjacent = _adjacent_paragraphs(target, blocks)
        raw_snapshot_id = snapshot_view.get("snapshot_id")
        proposal_snapshot_id = None
        if isinstance(raw_snapshot_id, str):
            try:
                proposal_snapshot_id = UUID(raw_snapshot_id)
            except ValueError:
                pass
        raw_operations = target.get("allowed_operations", [])
        offered_operations = (
            {value for value in raw_operations if isinstance(value, str)}
            if isinstance(raw_operations, list)
            else set()
        )
        paragraph_enrichment_insertions = (
            offered_operations
            & TargetedEditorialRevisionOperation.paragraph_enrichment_insertion_values()
        )
        element_kind = _enrichment_element_kind(stage_value, target.get("kind"))
        element_visual_operations = (
            offered_operations & _visual_element_operation_values()
            if element_kind is not None
            else set()
        )
        proposal_target_path = (
            revision_target_path(resolution.entry) if resolution.entry is not None else None
        )
        raw_before_hash = target.get("before_hash")
        proposal_before_hash = raw_before_hash if isinstance(raw_before_hash, str) else None

        async with self._uow_factory() as uow:
            run = await uow.production_runs.get_current_for_subject(origin.subject_id)
            production_snapshot = (
                await uow.production_input_snapshots.get_by_run(run.id) if run else None
            )
            synthesis_artifact = (
                await uow.production_artifacts.get(resolution.artifact_id)
                if (
                    run is not None
                    and stage_value == "synthesis"
                    and (
                        (target.get("kind") == "title" and "rewrite_title" in offered_operations)
                        or (
                            target.get("kind") in {"paragraph", "lead_paragraph"}
                            and (
                                "rewrite_paragraph" in offered_operations
                                or bool(paragraph_enrichment_insertions)
                                or "insert_paragraph" in offered_operations
                            )
                        )
                        or (
                            target.get("kind") == "section_heading"
                            and "insert_paragraph" in offered_operations
                        )
                    )
                )
                else None
            )
            if (
                synthesis_artifact is None
                and run is not None
                and element_kind is not None
                and element_visual_operations
            ):
                synthesis_artifact = await uow.production_artifacts.get_current(
                    run.id, ProductionArtifactStage.SYNTHESIS.value
                )
            extraction_artifact = (
                await uow.production_artifacts.get_current(
                    run.id, ProductionArtifactStage.EXTRACTION.value
                )
                if run
                else None
            )
            projection_artifact = (
                await uow.production_artifacts.get_current(
                    run.id, ProductionArtifactStage.RELEVANCE_PROJECTION.value
                )
                if run
                else None
            )
            enrichment_artifact = (
                await uow.production_artifacts.get_current(
                    run.id, ProductionArtifactStage.EDITORIAL_ENRICHMENT.value
                )
                if run is not None
                and (paragraph_enrichment_insertions or element_visual_operations)
                else None
            )
            current_subject = await uow.subjects.get(origin.subject_id)
            if (
                run is None
                or run.id != origin.production_run_id
                or production_snapshot is None
                or extraction_artifact is None
                or current_subject is None
                or extraction_artifact.status is not ProductionArtifactStatus.VERIFIED
                or extraction_artifact.canonical_blob_id is None
            ):
                raise EditorialThreadApplicationError("editorial_context_unavailable")
            try:
                extraction = production_extraction_from_json(
                    await self._artifact_store.read_json(extraction_artifact.canonical_blob_id)
                )
                if (
                    extraction.subject_id != origin.subject_id
                    or extraction.production_input_hash != production_snapshot.input_hash
                    or extraction_artifact.production_run_id != run.id
                ):
                    raise ValueError("extraction_lineage_invalid")
                projection = None
                if projection_artifact is not None:
                    if (
                        projection_artifact.status is not ProductionArtifactStatus.VERIFIED
                        or projection_artifact.canonical_blob_id is None
                    ):
                        raise ValueError("projection_unavailable")
                    projection = relevance_projection_from_json(
                        await self._artifact_store.read_json(projection_artifact.canonical_blob_id)
                    )
                    validate_relevance_projection_lineage(
                        projection,
                        extraction,
                        extraction_hash=canonical_extraction_hash(extraction),
                    )
                evidence_pack = build_synthesis_evidence_pack(
                    production_snapshot, extraction, projection
                )
                access_policy = await build_synthesis_access_policy(
                    production_snapshot,
                    extraction,
                    uow.source_documents,
                    uow.source_collections,
                )
                subject_tlp_tightened = tuple(TLP).index(current_subject.tlp) > tuple(TLP).index(
                    production_snapshot.subject_tlp
                )
            except Exception:
                raise EditorialThreadApplicationError("editorial_context_unavailable") from None

        if require_external_llm and (
            not access_policy.external_llm_allowed
            or access_policy.effective_tlp is TLP.RED
            or subject_tlp_tightened
        ):
            raise EditorialThreadApplicationError("external_llm_blocked")

        evidence_by_handle: dict[str, EditorialEvidenceEntry] = {}
        for raw_entry in (
            *evidence_pack.narrative_evidence,
            *evidence_pack.technical_evidence,
            *evidence_pack.reserve_evidence,
        ):
            handle = raw_entry.get("handle")
            if isinstance(handle, str):
                evidence_by_handle[handle] = {
                    "handle": handle,
                    "payload": _object_mapping(raw_entry),
                }

        admitted: list[EditorialEvidenceEntry] = []
        admitted_refs: list[ExtractionEvidenceRefV1] = []
        references: Sequence[ExtractionEvidenceRefV1]
        if target.get("kind") == "title":
            references = extraction_evidence_refs_v1(extraction)
        else:
            raw_refs = target.get("evidence_refs", [])
            if not isinstance(raw_refs, list):
                raise EditorialThreadApplicationError("editorial_context_unavailable")
            parsed_references: list[ExtractionEvidenceRefV1] = []
            for raw_ref in raw_refs:
                reference_data = _evidence_reference(raw_ref)
                if reference_data is None:
                    raise EditorialThreadApplicationError("editorial_context_unavailable")
                try:
                    parsed_references.append(
                        ExtractionEvidenceRefV1(
                            source_document_id=UUID(reference_data["source_document_id"]),
                            kind=EvidenceKind(reference_data["kind"]),
                            evidence_key=reference_data["evidence_key"],
                        )
                    )
                except (KeyError, TypeError, ValueError):
                    raise EditorialThreadApplicationError("editorial_context_unavailable") from None
            references = tuple(parsed_references)
        for reference in references:
            handle = evidence_pack.handle_for(reference)
            if handle is not None and handle in evidence_by_handle:
                admitted_refs.append(reference)
                admitted.append(evidence_by_handle[handle])

        paragraph_evidence_context: EditorialParagraphEvidenceContext | None = None
        kind = target.get("kind")
        can_validate_title = kind == "title" and "rewrite_title" in offered_operations
        can_validate_paragraph = (
            kind in {"paragraph", "lead_paragraph"} and "rewrite_paragraph" in offered_operations
        )
        can_validate_inserted_paragraph = (
            kind in {"paragraph", "lead_paragraph", "section_heading"}
            and "insert_paragraph" in offered_operations
        )
        if stage_value == "synthesis" and (
            can_validate_title or can_validate_paragraph or can_validate_inserted_paragraph
        ):
            if (
                synthesis_artifact is not None
                and synthesis_artifact.status is ProductionArtifactStatus.VERIFIED
                and synthesis_artifact.canonical_blob_id is not None
                and synthesis_artifact.id == resolution.artifact_id
                and synthesis_artifact.version == resolution.artifact_version
                and synthesis_artifact.production_run_id == origin.production_run_id
            ):
                try:
                    base_artifact_content = await self._artifact_store.read_json(
                        synthesis_artifact.canonical_blob_id
                    )
                    paragraph_evidence_context = EditorialParagraphEvidenceContext(
                        evidence_pack=evidence_pack,
                        extraction=extraction,
                        snapshot=production_snapshot,
                        base_artifact=synthesis_artifact,
                        evidence_refs=tuple(admitted_refs),
                        evidence_handles=tuple(
                            dict.fromkeys(
                                handle
                                for reference in admitted_refs
                                if (handle := evidence_pack.handle_for(reference)) is not None
                            )
                        ),
                        publication_kind=resolution.record.publication_kind,
                    )
                    # Check canonical artifact bytes against the resolution used for the fence.
                    canonical_digest = hashlib.sha256(
                        self._artifact_store.canonical_json_bytes(base_artifact_content)
                    ).hexdigest()
                    if (
                        canonical_digest != resolution.canonical_sha256
                        or paragraph_evidence_context.base_artifact.stage
                        is not ProductionArtifactStage.SYNTHESIS
                    ):
                        paragraph_evidence_context = None
                except Exception:
                    paragraph_evidence_context = None

        enrichment_proposal_context: Mapping[str, object] | None = None
        enrichment_admitted: list[EditorialEvidenceEntry] | None = None
        if element_kind is not None and element_visual_operations:
            enrichment_proposal_context, enrichment_admitted = await _element_proposal_context(
                element_kind=element_kind,
                target=target,
                occurrence_id=origin.occurrence_id,
                resolution=resolution,
                proposal_target_path=proposal_target_path,
                pinned_sha256=pinned_sha256,
                run_id=run.id,
                production_snapshot=production_snapshot,
                extraction=extraction,
                projection=projection,
                synthesis_artifact=synthesis_artifact,
                enrichment_artifact=enrichment_artifact,
                artifact_store=self._artifact_store,
            )
        can_check_paragraph_enrichment = (
            stage_value == "synthesis"
            and kind in {"paragraph", "lead_paragraph"}
            and bool(paragraph_enrichment_insertions)
            and synthesis_artifact is not None
            and synthesis_artifact.canonical_blob_id is not None
            and enrichment_artifact is not None
            and enrichment_artifact.canonical_blob_id is not None
        )
        if can_check_paragraph_enrichment:
            assert synthesis_artifact is not None
            assert synthesis_artifact.canonical_blob_id is not None
            assert enrichment_artifact is not None
            assert enrichment_artifact.canonical_blob_id is not None
            try:
                synthesis_bytes = await self._artifact_store.read_bytes(
                    synthesis_artifact.canonical_blob_id
                )
                synthesis_payload = json.loads(synthesis_bytes)
                if not isinstance(synthesis_payload, dict):
                    raise ValueError("synthesis_payload_invalid")
                synthesis = production_synthesis_from_json(synthesis_payload)
                synthesis_read_sha256 = hashlib.sha256(synthesis_bytes).hexdigest()
                enrichment_bytes = await self._artifact_store.read_bytes(
                    enrichment_artifact.canonical_blob_id
                )
                enrichment_payload = json.loads(enrichment_bytes)
                if not isinstance(enrichment_payload, dict):
                    raise ValueError("enrichment_payload_invalid")
                enrichment_read_sha256 = hashlib.sha256(enrichment_bytes).hexdigest()
                enrichment_pack = build_editorial_enrichment_evidence_pack(
                    production_snapshot,
                    extraction,
                    synthesis,
                    projection,
                    workspace_record=resolution.record,
                )
                anchor_registered = (
                    enrichment_pack.registered_anchor_ids is not None
                    and origin.occurrence_id in enrichment_pack.registered_anchor_ids
                )
                if table_insertion_preparation_ready(
                    record=resolution.record,
                    entry=resolution.entry,
                    synthesis_artifact=synthesis_artifact,
                    synthesis_read_sha256=synthesis_read_sha256,
                    enrichment_artifact=enrichment_artifact,
                    enrichment_read_sha256=enrichment_read_sha256,
                    anchor_registered=anchor_registered,
                ):
                    enrichment_records = (
                        *enrichment_pack.narrative_evidence,
                        *enrichment_pack.technical_evidence,
                    )
                    enrichment_admitted = [
                        {"handle": str(item["handle"]), "payload": _object_mapping(item)}
                        for item in enrichment_records
                        if isinstance(item.get("handle"), str)
                    ]
                    enrichment_proposal_context = {
                        "anchor_block_id": str(origin.occurrence_id),
                        "target_path": proposal_target_path,
                        "base_artifact_id": str(enrichment_artifact.id),
                        "base_artifact_version": enrichment_artifact.version,
                        "base_input_hash": enrichment_artifact.input_hash,
                        "base_canonical_sha256": resolution.record.enrichment_canonical_sha256,
                        "base_content": _object_mapping(enrichment_payload),
                        "evidence_pack": enrichment_pack,
                        "extraction": extraction,
                        "synthesis": synthesis,
                        "figure_catalog": (),
                    }
            except Exception:
                enrichment_proposal_context = None
                enrichment_admitted = None

        if enrichment_proposal_context is not None and enrichment_admitted is not None:
            admitted = enrichment_admitted

        proposal_operations = _supported_proposal_operations(
            stage=stage_value,
            block_kind=str(target.get("kind", "")),
            offered_operations=offered_operations,
            paragraph_validation_ready=paragraph_evidence_context is not None,
            enrichment_validation_ready=enrichment_proposal_context is not None,
            bar_chart_validation_ready=(
                enrichment_proposal_context is not None
                and "create_bar_chart" in offered_operations
                and bar_chart_insertion_preparation_ready(
                    record=resolution.record,
                    entry=resolution.entry,
                    synthesis_artifact=synthesis_artifact,
                    synthesis_read_sha256=synthesis_read_sha256,
                    enrichment_artifact=enrichment_artifact,
                    enrichment_read_sha256=enrichment_read_sha256,
                    anchor_registered=anchor_registered,
                )
            ),
            include_manual_source_figure=include_manual_source_figure,
        )

        return _EditorialDiscussionContextBase(
            section_title=section_title,
            block_text=target_text,
            adjacent_paragraphs=adjacent,
            admitted_evidence=tuple(entry["payload"] for entry in admitted),
            access_policy=access_policy,
            current_subject_tlp=current_subject.tlp,
            subject_tlp_tightened=subject_tlp_tightened,
            proposal_snapshot_id=proposal_snapshot_id,
            proposal_target_path=proposal_target_path,
            proposal_operations=proposal_operations,
            proposal_before_hash=proposal_before_hash,
            proposal_base_sha256=(
                resolution.record.enrichment_canonical_sha256
                if enrichment_proposal_context is not None
                else pinned_sha256
            ),
            paragraph_evidence_context=paragraph_evidence_context,
            proposal_enrichment_context=enrichment_proposal_context,
        )

    @staticmethod
    def _compose_context(
        base: _EditorialDiscussionContextBase,
        instruction: str,
        history: tuple[EditorialDiscussionHistoryEntry, ...],
        *,
        include_image: bool = False,
    ) -> EditorialDiscussionContext:
        section_title = base.section_title
        target_text = base.block_text
        adjacent = base.adjacent_paragraphs
        bounded_history = bound_editorial_discussion_history(
            tuple((item.speaker, item.text) for item in history)
        )
        access_policy = base.access_policy
        current_subject_tlp = base.current_subject_tlp
        admitted_payloads = list(base.admitted_evidence)
        evidence_hash = hashlib.sha256(
            json.dumps(
                admitted_payloads,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        effective_tlp = max(
            (current_subject_tlp, access_policy.effective_tlp),
            key=lambda item: tuple(TLP).index(item),
        )
        context_identity = {
            "prompt_id": EDITORIAL_DISCUSSION_PROMPT_ID,
            "section_title": section_title,
            "block_text": target_text,
            "adjacent_paragraphs": adjacent,
            "admitted_evidence": admitted_payloads,
            "history": bounded_history,
            "evidence_pack_hash": evidence_hash,
            "access_policy_hash": synthesis_access_policy_hash(access_policy),
            "current_subject_tlp": current_subject_tlp.value,
            "effective_tlp": effective_tlp.value,
            "proposal_snapshot_id": (
                str(base.proposal_snapshot_id) if base.proposal_snapshot_id is not None else None
            ),
            "proposal_target_path": base.proposal_target_path,
            "proposal_operations": base.proposal_operations,
            "proposal_before_hash": base.proposal_before_hash,
            "proposal_base_sha256": base.proposal_base_sha256,
            "paragraph_evidence_handles": (
                base.paragraph_evidence_context.evidence_handles
                if base.paragraph_evidence_context is not None
                else ()
            ),
            "proposal_enrichment_anchor": (
                base.proposal_enrichment_context.get("anchor_block_id")
                if base.proposal_enrichment_context is not None
                else None
            ),
            "proposal_enrichment_base_sha256": (
                base.proposal_enrichment_context.get("base_canonical_sha256")
                if base.proposal_enrichment_context is not None
                else None
            ),
            "proposal_current_element": (
                base.proposal_enrichment_context.get("current_element")
                if base.proposal_enrichment_context is not None
                and base.proposal_enrichment_context.get("mode") == "element"
                else None
            ),
        }
        if include_image:
            context_identity["include_image"] = True
        context_sha256 = hashlib.sha256(
            json.dumps(
                context_identity,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return EditorialDiscussionContext(
            section_title=section_title,
            block_text=target_text,
            adjacent_paragraphs=adjacent,
            admitted_evidence=tuple(
                json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                for item in admitted_payloads
            ),
            history=bounded_history,
            evidence_pack_hash=evidence_hash,
            context_sha256=context_sha256,
            effective_tlp=effective_tlp,
            instruction=instruction,
            proposal_snapshot_id=base.proposal_snapshot_id,
            proposal_target_path=base.proposal_target_path,
            proposal_operations=base.proposal_operations,
            proposal_before_hash=base.proposal_before_hash,
            proposal_base_sha256=base.proposal_base_sha256,
            paragraph_evidence_context=base.paragraph_evidence_context,
            proposal_enrichment_context=base.proposal_enrichment_context,
            include_image=include_image,
            subject_tlp_tightened=base.subject_tlp_tightened,
        )

    async def _read_event_request(
        self, event: EditorialThreadEvent, error_code: str
    ) -> EditorialThreadRequest:
        body = await self._read_event_body(event, error_code)
        try:
            return decode_thread_request_envelope(body)
        except (UnicodeDecodeError, ValueError):
            raise EditorialThreadApplicationError(error_code) from None

    async def _read_event_text(self, event: EditorialThreadEvent, error_code: str) -> str:
        body = await self._read_event_body(event, error_code)
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError:
            raise EditorialThreadApplicationError(error_code) from None

    async def _read_event_body(self, event: EditorialThreadEvent, error_code: str) -> bytes:
        if event.payload_blob_ref is None or event.payload_sha256 is None:
            raise EditorialThreadApplicationError(error_code)
        body = await self._artifact_store.read_bytes(event.payload_blob_ref)
        if hashlib.sha256(body).hexdigest() != event.payload_sha256:
            raise EditorialThreadApplicationError(error_code)
        return body


_MAX_CURRENT_DIAGRAM_NODES = 64
_MAX_CURRENT_DIAGRAM_EDGES = 96
_MAX_CURRENT_DIAGRAM_GROUPS = 16


def _enrichment_element_kind(
    stage: str | None, kind_value: object
) -> EditorialEnrichmentElementKind | None:
    """Typed element family for one enrichment occurrence, never from its text."""
    if stage != "editorial_enrichment" or not isinstance(kind_value, str):
        return None
    try:
        return EditorialEnrichmentElementKind(kind_value)
    except ValueError:
        return None


def _visual_element_operation_values() -> set[str]:
    """Bridge-offered visual corrections; move/reorder/replace/remove stay manual."""
    return {
        TargetedEditorialRevisionOperation.REWRITE_CHART.value,
        TargetedEditorialRevisionOperation.REWRITE_DIAGRAM.value,
        TargetedEditorialRevisionOperation.UPDATE_VISUAL_CAPTION.value,
    }


async def _element_proposal_context(
    *,
    element_kind: EditorialEnrichmentElementKind,
    target: EditorialWorkspaceBlock,
    occurrence_id: UUID,
    resolution: WorkspaceOccurrenceResolution,
    proposal_target_path: str | None,
    pinned_sha256: object,
    run_id: UUID,
    production_snapshot: ProductionInputSnapshot,
    extraction: ProductionExtractionV1,
    projection: RelevanceProjectionV1 | None,
    synthesis_artifact: ProductionArtifact | None,
    enrichment_artifact: ProductionArtifact | None,
    artifact_store: ProductionArtifactStore,
) -> tuple[Mapping[str, object] | None, list[EditorialEvidenceEntry] | None]:
    """Build the pinned element context a Bridge visual correction may edit.

    The element identity is the registry occurrence's structural pointer; the
    bounded projection carries composition fields only, never asset bytes or
    evidence text beyond the authorized enrichment dossier.
    """
    record = resolution.record
    if (
        resolution.entry is None
        or resolution.entry.block_id != occurrence_id
        or resolution.entry not in record.block_registry
        or record.enrichment_canonical_sha256 is None
        or synthesis_artifact is None
        or synthesis_artifact.status is not ProductionArtifactStatus.VERIFIED
        or synthesis_artifact.canonical_blob_id is None
        or synthesis_artifact.production_run_id != record.production_run_id
        or synthesis_artifact.subject_id != record.subject_id
        or synthesis_artifact.id != record.synthesis_artifact_id
        or synthesis_artifact.version != record.synthesis_version
        or synthesis_artifact.input_hash != record.synthesis_input_hash
        or enrichment_artifact is None
        or enrichment_artifact.status is not ProductionArtifactStatus.VERIFIED
        or enrichment_artifact.canonical_blob_id is None
        or enrichment_artifact.production_run_id != record.production_run_id
        or enrichment_artifact.subject_id != record.subject_id
        or enrichment_artifact.id != resolution.artifact_id
        or enrichment_artifact.version != resolution.artifact_version
        or enrichment_artifact.input_hash != record.enrichment_input_hash
    ):
        return None, None
    try:
        synthesis = production_synthesis_from_json(
            await artifact_store.read_json(synthesis_artifact.canonical_blob_id)
        )
        enrichment_bytes = await artifact_store.read_bytes(enrichment_artifact.canonical_blob_id)
        enrichment_digest = hashlib.sha256(enrichment_bytes).hexdigest()
        if (
            enrichment_digest != pinned_sha256
            or enrichment_digest != record.enrichment_canonical_sha256
        ):
            raise ValueError("enrichment_bytes_mismatch")
        enrichment_payload = json.loads(enrichment_bytes)
        if not isinstance(enrichment_payload, dict):
            raise ValueError("enrichment_payload_invalid")
        base_enrichment = editorial_enrichment_from_json(enrichment_payload)
        if (
            base_enrichment.subject_id != record.subject_id
            or base_enrichment.production_input_hash != production_snapshot.input_hash
        ):
            raise ValueError("enrichment_lineage_invalid")
        element_payload = read_pointer(enrichment_payload, resolution.entry.structural_pointer)
        if not isinstance(element_payload, Mapping):
            raise ValueError("element_payload_invalid")
        element_key = element_payload.get("key")
        if not isinstance(element_key, str) or not element_key.strip():
            raise ValueError("element_key_invalid")
        image_identity: dict[str, object] | None = None
        if element_kind is EditorialEnrichmentElementKind.FIGURE:
            matching_figures = [
                figure for figure in base_enrichment.source_figures if figure.key == element_key
            ]
            if len(matching_figures) == 1:
                resolved_figure = matching_figures[0].resolved_figure
                if resolved_figure is not None:
                    image_identity = {
                        "element_key": element_key,
                        "mime_type": resolved_figure.mime_type,
                        "byte_length": resolved_figure.byte_size,
                        "sha256": resolved_figure.sha256,
                    }
        evidence_pack = build_editorial_enrichment_evidence_pack(
            production_snapshot,
            extraction,
            synthesis,
            projection,
            workspace_record=record,
        )
        visual_context = VisualRevisionContext(
            base_enrichment=base_enrichment,
            evidence_pack=evidence_pack,
            extraction=extraction,
            synthesis=synthesis,
            figure_catalog=(),
            registered_anchor_ids=evidence_pack.registered_anchor_ids,
            production_run_id=run_id,
            publication_kind=record.publication_kind,
        )
        admitted: list[EditorialEvidenceEntry] = [
            {"handle": str(item["handle"]), "payload": _object_mapping(item)}
            for item in (*evidence_pack.narrative_evidence, *evidence_pack.technical_evidence)
            if isinstance(item.get("handle"), str)
        ]
        return (
            {
                "mode": "element",
                "element_kind": element_kind.value,
                "element_key": element_key,
                "current_element": _current_element_projection(
                    element_kind,
                    element_payload,
                    figure_block=target.get("figure"),
                ),
                "target_path": proposal_target_path,
                "entry": resolution.entry,
                "base_content": enrichment_payload,
                "base_artifact_id": enrichment_artifact.id,
                "base_artifact_version": enrichment_artifact.version,
                "base_input_hash": enrichment_artifact.input_hash,
                "base_canonical_sha256": record.enrichment_canonical_sha256,
                "base_pin_hash": record.workspace_pin_hash,
                "routing_decision_hash": record.routing_decision_hash,
                "production_run_id": run_id,
                "evidence_pack": evidence_pack,
                "extraction": extraction,
                "synthesis": synthesis,
                "figure_catalog": (),
                "visual_context": visual_context,
                "subject_id": record.subject_id,
                "production_input_hash": production_snapshot.input_hash,
                "image_identity": image_identity,
            },
            admitted,
        )
    except Exception:
        return None, None


def _current_element_projection(
    kind: EditorialEnrichmentElementKind,
    element: Mapping[str, object],
    *,
    figure_block: object = None,
) -> dict[str, object]:
    """Bounded composition fields of one existing element (no bytes, no evidence)."""
    projection: dict[str, object] = {
        "kind": kind.value,
        "key": str(element.get("key")),
        "title": _bounded_text(element.get("title")),
        "caption": _bounded_text(element.get("caption")),
    }
    if kind is EditorialEnrichmentElementKind.CHART:
        projection.update(
            {
                "chart_kind": _bounded_text(element.get("kind")),
                "unit": _bounded_text(element.get("unit")),
                "category_axis_label": _bounded_text(element.get("category_axis_label")),
                "value_axis_label": _bounded_text(element.get("value_axis_label")),
                "points": [
                    {
                        "label": str(point["label"]),
                        "series": _bounded_text(point.get("series")),
                        "value": _bounded_text(point.get("value")),
                        "unit": _bounded_text(element.get("unit")),
                    }
                    for point in _mapping_items(element.get("points"))[:MAX_BAR_CHART_POINTS]
                    if isinstance(point.get("label"), str)
                ],
            }
        )
    elif kind is EditorialEnrichmentElementKind.DIAGRAM:
        projection.update(
            {
                "direction": _bounded_text(element.get("direction")),
                "profile": _bounded_text(element.get("profile")),
                "nodes": [
                    {
                        "node_id": str(node["node_id"]),
                        "label": str(node["label"]),
                        "role": _bounded_text(node.get("role")),
                    }
                    for node in _mapping_items(element.get("nodes"))[:_MAX_CURRENT_DIAGRAM_NODES]
                    if isinstance(node.get("node_id"), str) and isinstance(node.get("label"), str)
                ],
                "edges": [
                    {
                        "source_node_id": str(edge["source_node_id"]),
                        "target_node_id": str(edge["target_node_id"]),
                        "label": _bounded_text(edge.get("label")),
                        "relation_type": _bounded_text(edge.get("relation_type")),
                        "direction": _bounded_text(edge.get("direction")),
                    }
                    for edge in _mapping_items(element.get("edges"))[:_MAX_CURRENT_DIAGRAM_EDGES]
                    if isinstance(edge.get("source_node_id"), str)
                    and isinstance(edge.get("target_node_id"), str)
                ],
                "groups": [
                    {
                        "group_id": str(group["group_id"]),
                        "label": str(group["label"]),
                        "node_ids": _string_items(group.get("node_ids")),
                    }
                    for group in _mapping_items(element.get("groups"))[:_MAX_CURRENT_DIAGRAM_GROUPS]
                    if isinstance(group.get("group_id"), str)
                    and isinstance(group.get("label"), str)
                ],
            }
        )
    elif kind is EditorialEnrichmentElementKind.FIGURE:
        original_caption = (
            figure_block.get("original_caption") if isinstance(figure_block, Mapping) else None
        )
        projection["original_caption"] = _bounded_text(original_caption)
    return projection


def _mapping_items(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [
        {str(key): item_value for key, item_value in item.items()}
        for item in value
        if isinstance(item, Mapping)
    ]


def _bounded_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _string_items(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _workspace_blocks(value: object) -> list[EditorialWorkspaceBlock | object]:
    if not isinstance(value, list):
        raise EditorialThreadApplicationError("editorial_context_unavailable")
    return [
        cast(EditorialWorkspaceBlock, _object_mapping(item)) if isinstance(item, Mapping) else item
        for item in value
    ]


def _supported_proposal_operations(
    *,
    stage: str | None,
    block_kind: str,
    offered_operations: set[str],
    paragraph_validation_ready: bool,
    enrichment_validation_ready: bool = False,
    bar_chart_validation_ready: bool = False,
    include_manual_source_figure: bool = False,
) -> tuple[str, ...]:
    if stage == "editorial_enrichment":
        if not enrichment_validation_ready:
            return ()
        element_operations: list[str] = []
        rewrite_operation = _element_rewrite_operation(block_kind)
        if rewrite_operation is not None and rewrite_operation in offered_operations:
            element_operations.append(rewrite_operation)
        if TargetedEditorialRevisionOperation.UPDATE_VISUAL_CAPTION.value in offered_operations:
            element_operations.append(
                TargetedEditorialRevisionOperation.UPDATE_VISUAL_CAPTION.value
            )
        return tuple(element_operations)
    if stage != "synthesis":
        return ()
    if block_kind == "title" and "rewrite_title" in offered_operations:
        return ("rewrite_title",)
    if block_kind in {"paragraph", "lead_paragraph"}:
        operations: list[str] = []
        if "rewrite_paragraph" in offered_operations and paragraph_validation_ready:
            operations.append("rewrite_paragraph")
        if "create_table" in offered_operations and enrichment_validation_ready:
            operations.append("create_table")
        if "create_bar_chart" in offered_operations and bar_chart_validation_ready:
            operations.append("create_bar_chart")
        if "create_diagram" in offered_operations and enrichment_validation_ready:
            operations.append("create_diagram")
        if (
            include_manual_source_figure
            and "create_source_figure" in offered_operations
            and enrichment_validation_ready
        ):
            operations.append("create_source_figure")
        return tuple(operations)
    return ()


def _element_rewrite_operation(block_kind: str) -> str | None:
    if block_kind == EditorialEnrichmentElementKind.CHART.value:
        return TargetedEditorialRevisionOperation.REWRITE_CHART.value
    if block_kind == EditorialEnrichmentElementKind.DIAGRAM.value:
        return TargetedEditorialRevisionOperation.REWRITE_DIAGRAM.value
    return None


def _object_mapping(value: Mapping[str, object]) -> dict[str, object]:
    return {key: item for key, item in value.items() if isinstance(key, str)}


def _evidence_reference(value: object) -> EditorialEvidenceReference | None:
    if not isinstance(value, Mapping):
        return None
    raw = _object_mapping(value)
    source_document_id = raw.get("source_document_id")
    kind = raw.get("kind")
    evidence_key = raw.get("evidence_key")
    if source_document_id is None or kind is None or evidence_key is None:
        return None
    return {
        "source_document_id": str(source_document_id),
        "kind": str(kind),
        "evidence_key": str(evidence_key),
    }


def _section_title(
    target: EditorialWorkspaceBlock, blocks: Sequence[EditorialWorkspaceBlock | object]
) -> str:
    parent_value = target.get("parent_block_id")
    parent = str(parent_value) if parent_value else None
    if parent is not None:
        for block in blocks:
            if (
                isinstance(block, dict)
                and str(block.get("block_id")) == parent
                and block.get("kind") == "section_heading"
                and isinstance(block.get("text"), str)
            ):
                return str(block["text"])
    target_position = target.get("position")
    candidates = [
        block
        for block in blocks
        if isinstance(block, dict)
        and block.get("kind") == "section_heading"
        and isinstance(block.get("text"), str)
        and isinstance(block.get("position"), int)
        and isinstance(target_position, int)
        and block["position"] <= target_position
    ]
    if candidates:
        latest = max(candidates, key=lambda item: int(item["position"]))
        return str(latest["text"])
    for block in blocks:
        if isinstance(block, dict) and block.get("kind") == "title":
            text = block.get("text")
            if isinstance(text, str):
                return text
    return "Document"


def _adjacent_paragraphs(
    target: EditorialWorkspaceBlock, blocks: Sequence[EditorialWorkspaceBlock | object]
) -> tuple[str, ...]:
    parent = target.get("parent_block_id")
    position = target.get("position")
    if not isinstance(position, int):
        return ()
    siblings = sorted(
        (
            block
            for block in blocks
            if isinstance(block, dict)
            and block.get("kind") == "paragraph"
            and block.get("parent_block_id") == parent
            and isinstance(block.get("position"), int)
            and isinstance(block.get("text"), str)
            and block.get("block_id") != target.get("block_id")
        ),
        key=lambda item: int(item["position"]),
    )
    before = [item for item in siblings if int(item["position"]) < position]
    after = [item for item in siblings if int(item["position"]) > position]
    selected = ([before[-1]] if before else []) + ([after[0]] if after else [])
    return tuple(str(item["text"]) for item in selected)
