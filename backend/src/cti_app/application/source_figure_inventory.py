"""Deterministic source-figure inventory backed by archived media blobs."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Protocol
from urllib.parse import unquote_to_bytes
from uuid import UUID

from cti_app.application.persistence import (
    BlobRepository,
    SourceDocumentRepository,
    SourceMediaRepository,
)
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.source_media_collection import (
    SOURCE_MEDIA_MAX_PIXELS,
    SOURCE_MEDIA_MAX_SIDE_LENGTH,
    image_dimensions,
    image_dimensions_exceed_limits,
)
from cti_app.application.source_media_extraction import (
    SourceMediaObservation,
    extract_source_media_observations,
)
from cti_app.domain.blobs import BlobDescriptor
from cti_app.domain.discovery import canonicalize_http_url
from cti_app.domain.entities import SourceDocument
from cti_app.domain.media_assets import SUPPORTED_MEDIA_MIME_TYPES
from cti_app.domain.production_editorial_enrichment import (
    ResolvedSourceFigureV1,
    SourceFigureDecision,
    SourceFigureLocatorV1,
    SourceFigureMimeType,
    source_figure_id,
)
from cti_app.domain.production_extraction import ProductionSourceExtractionV1
from cti_app.domain.source_media import (
    SourceFigureProvenanceDiagnostic,
    SourceFigureProvenanceStage,
    SourceMediaReasonCode,
    SourceMediaRecord,
    SourceMediaStatus,
)

SOURCE_FIGURE_INVENTORY_POLICY_VERSION = "source-figure-inventory-v4-content-priority"
MAX_SOURCE_FIGURES = 128
MAX_SOURCE_FIGURE_TRUNCATION_DIAGNOSTICS = 128
MAX_SOURCE_FIGURE_REJECTION_DIAGNOSTICS = 128
MAX_SOURCE_DOCUMENT_BYTES = 25 * 1024 * 1024
MAX_SOURCE_FIGURE_BYTES = 5 * 1024 * 1024
MAX_SOURCE_FIGURE_TOTAL_BYTES = 50 * 1024 * 1024
MAX_SOURCE_FIGURE_PIXELS = SOURCE_MEDIA_MAX_PIXELS
MAX_SOURCE_FIGURE_SIDE_LENGTH = SOURCE_MEDIA_MAX_SIDE_LENGTH
MAX_SOURCE_FIGURE_ASPECT_RATIO = 4.0

_DATA_URI_PREFIX = re.compile(r"^data:([^,]*?),(.*)$", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True, slots=True)
class ArchivedFigureSource:
    source_document_id: UUID
    source_url: str
    mime_type: str
    blob_id: UUID
    sha256: str
    byte_size: int
    content: bytes


@dataclass(frozen=True, slots=True)
class ArchivedFigureAsset:
    source_document_id: UUID
    source_url: str | None
    blob_id: UUID
    sha256: str
    mime_type: str
    byte_size: int
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True, slots=True)
class SourceFigureCatalogMetadata:
    """Archived source context used only to describe a figure to the model."""

    alt_text: str | None = None
    caption_text: str | None = None
    nearby_heading_text: str | None = None
    context_before: str | None = None
    context_after: str | None = None
    in_article_body: bool = False
    anchor: str | None = None
    width: int | None = None
    height: int | None = None
    aspect_ratio_warning: bool = False


@dataclass(frozen=True, slots=True)
class SourceFigureTruncationDiagnostic:
    source_document_id: UUID
    page: int | None
    section: str | None
    figure_label: str | None
    candidate_decision: str
    candidate_reason: str

    def to_json(self) -> dict[str, str | int | None]:
        return {
            "source_document_id": str(self.source_document_id),
            "page": self.page,
            "section": self.section,
            "figure_label": self.figure_label,
            "candidate_decision": self.candidate_decision,
            "candidate_reason": self.candidate_reason,
        }


@dataclass(frozen=True, slots=True)
class SourceFigureInventoryResult:
    figures: tuple[ResolvedSourceFigureV1, ...]
    truncated: bool = False
    truncated_count: int = 0
    max_figures: int = MAX_SOURCE_FIGURES
    truncated_decision_counts: Mapping[str, int] = field(default_factory=dict)
    truncated_reason_counts: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    truncated_candidates: tuple[SourceFigureTruncationDiagnostic, ...] = ()
    warnings: tuple[str, ...] = ()
    policy_sha256: str | None = None
    catalog_metadata: Mapping[UUID, SourceFigureCatalogMetadata] = field(default_factory=dict)
    provenance_diagnostics: tuple[SourceFigureProvenanceDiagnostic, ...] = ()
    rejected_before_limit_count: int = 0
    rejected_before_limit_reason_counts: Mapping[str, int] = field(default_factory=dict)
    rejected_before_limit_candidates: tuple[SourceFigureTruncationDiagnostic, ...] = ()

    @property
    def accepted(self) -> tuple[ResolvedSourceFigureV1, ...]:
        return tuple(
            figure for figure in self.figures if figure.decision is SourceFigureDecision.ACCEPTED
        )

    def content_hash(self) -> str:
        def catalog_metadata_for(
            figure: ResolvedSourceFigureV1,
        ) -> dict[str, bool | int | str | None]:
            metadata = self.catalog_metadata.get(figure.figure_id, SourceFigureCatalogMetadata())
            return {
                "alt_text": metadata.alt_text,
                "caption_text": metadata.caption_text,
                "nearby_heading_text": metadata.nearby_heading_text,
                "context_before": metadata.context_before,
                "context_after": metadata.context_after,
                "in_article_body": metadata.in_article_body,
                "anchor": metadata.anchor,
                "width": metadata.width,
                "height": metadata.height,
                "aspect_ratio_warning": metadata.aspect_ratio_warning,
            }

        payload = {
            "inventory_policy_version": SOURCE_FIGURE_INVENTORY_POLICY_VERSION,
            "truncated": self.truncated,
            "truncated_count": self.truncated_count,
            "rejected_before_limit_count": self.rejected_before_limit_count,
            "rejected_before_limit_reason_counts": dict(self.rejected_before_limit_reason_counts),
            "rejected_before_limit_candidates": [
                item.to_json() for item in self.rejected_before_limit_candidates
            ],
            "max_figures": self.max_figures,
            "truncated_decision_counts": dict(self.truncated_decision_counts),
            "truncated_reason_counts": {
                decision: dict(counts) for decision, counts in self.truncated_reason_counts.items()
            },
            "truncated_candidates": [item.to_json() for item in self.truncated_candidates],
            "warnings": list(self.warnings),
            "policy_sha256": self.policy_sha256,
            "provenance_diagnostics": [item.to_json() for item in self.provenance_diagnostics],
            "figures": [
                {
                    "figure_id": str(figure.figure_id),
                    "blob_id": str(figure.blob_id) if figure.blob_id is not None else None,
                    "sha256": figure.sha256,
                    "mime_type": figure.mime_type,
                    "byte_size": figure.byte_size,
                    "source_document_id": str(figure.source_document_id),
                    "source": figure.source,
                    "provenance": figure.provenance,
                    "locator": {
                        "page": figure.locator.page,
                        "section": figure.locator.section,
                        "figure_label": figure.locator.figure_label,
                        "original_asset_url": figure.locator.original_asset_url,
                    },
                    "decision": figure.decision.value,
                    "decision_reason": figure.decision_reason,
                    "catalog_metadata": catalog_metadata_for(figure),
                }
                for figure in self.figures
            ],
        }
        encoded = ProductionArtifactStore.canonical_json_bytes(payload)
        return hashlib.sha256(encoded).hexdigest()

    def functional_hash(self) -> str | None:
        if (
            not self.figures
            and not self.truncated
            and not self.rejected_before_limit_count
            and not self.warnings
        ):
            return None
        return self.content_hash()


class SourceFigureInventory:
    """Resolve source observations against locally archived media blobs."""

    def __init__(
        self,
        *,
        max_figures: int = MAX_SOURCE_FIGURES,
        max_source_bytes: int = MAX_SOURCE_DOCUMENT_BYTES,
        max_figure_bytes: int = MAX_SOURCE_FIGURE_BYTES,
        max_total_figure_bytes: int = MAX_SOURCE_FIGURE_TOTAL_BYTES,
        max_figure_pixels: int = MAX_SOURCE_FIGURE_PIXELS,
        max_figure_side_length: int = MAX_SOURCE_FIGURE_SIDE_LENGTH,
    ) -> None:
        for name, value in (
            ("max_figures", max_figures),
            ("max_source_bytes", max_source_bytes),
            ("max_figure_bytes", max_figure_bytes),
            ("max_total_figure_bytes", max_total_figure_bytes),
            ("max_figure_pixels", max_figure_pixels),
            ("max_figure_side_length", max_figure_side_length),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if max_figures > MAX_SOURCE_FIGURES:
            raise ValueError(f"max_figures must not exceed {MAX_SOURCE_FIGURES}")
        self._max_figures = max_figures
        self._max_source_bytes = max_source_bytes
        self._max_figure_bytes = max_figure_bytes
        self._max_total_figure_bytes = max_total_figure_bytes
        self._max_figure_pixels = max_figure_pixels
        self._max_figure_side_length = max_figure_side_length

    def inventory(
        self,
        sources: tuple[ArchivedFigureSource, ...],
        assets: tuple[ArchivedFigureAsset, ...],
        *,
        media_candidates: tuple[SourceMediaRecord, ...] = (),
        policy_sha256: str | None = None,
    ) -> SourceFigureInventoryResult:
        source_by_id = {source.source_document_id: source for source in sources}
        if len(source_by_id) != len(sources):
            raise ValueError("An archived source document may only appear once")
        ordered_sources = tuple(
            sorted(sources, key=lambda item: (item.source_url, item.source_document_id.hex))
        )
        assets_by_url: dict[str, ArchivedFigureAsset] = {}
        assets_by_hash: dict[str, ArchivedFigureAsset] = {}
        for asset in sorted(
            assets,
            key=lambda item: (
                item.source_url or "",
                item.sha256,
                item.source_document_id.hex,
                item.blob_id.hex,
            ),
        ):
            assets_by_hash.setdefault(asset.sha256, asset)
            normalized_url = _canonical_http_url(asset.source_url)
            if normalized_url is not None:
                assets_by_url.setdefault(normalized_url, asset)

        found: list[ResolvedSourceFigureV1] = []
        indices_by_hash: dict[str, int] = {}
        seen_locations: set[tuple[UUID, str]] = set()
        total_figure_bytes = 0
        content_candidate_count = 0
        stored_rejected_count = 0
        truncated = False
        truncated_count = 0
        rejected_before_limit_count = 0
        rejected_before_limit_reason_counts: dict[str, int] = {}
        rejected_before_limit_candidates: list[SourceFigureTruncationDiagnostic] = []
        truncated_decision_counts: dict[str, int] = {}
        truncated_reason_counts: dict[str, dict[str, int]] = {}
        truncated_candidates: list[SourceFigureTruncationDiagnostic] = []
        truncated_hashes: set[str] = set()
        truncated_locations: set[tuple[UUID, str]] = set()
        warnings: set[str] = set()
        catalog_metadata: dict[UUID, SourceFigureCatalogMetadata] = {}

        def record_pre_limit_rejection(
            *,
            source: ArchivedFigureSource,
            locator: SourceFigureLocatorV1,
            reason: str,
        ) -> None:
            nonlocal rejected_before_limit_count
            rejected_before_limit_count += 1
            rejected_before_limit_reason_counts[reason] = (
                rejected_before_limit_reason_counts.get(reason, 0) + 1
            )
            if len(rejected_before_limit_candidates) < MAX_SOURCE_FIGURE_REJECTION_DIAGNOSTICS:
                rejected_before_limit_candidates.append(
                    SourceFigureTruncationDiagnostic(
                        source_document_id=source.source_document_id,
                        page=locator.page,
                        section=locator.section,
                        figure_label=locator.figure_label,
                        candidate_decision=SourceFigureDecision.REJECTED.value,
                        candidate_reason=reason,
                    )
                )

        def clear_replaced_rejection(
            *,
            source: ArchivedFigureSource,
            locator: SourceFigureLocatorV1,
            reason: str,
        ) -> None:
            nonlocal rejected_before_limit_count
            rejected_before_limit_count = max(0, rejected_before_limit_count - 1)
            reason_count = rejected_before_limit_reason_counts.get(reason, 0) - 1
            if reason_count > 0:
                rejected_before_limit_reason_counts[reason] = reason_count
            else:
                rejected_before_limit_reason_counts.pop(reason, None)
            for index, candidate in enumerate(rejected_before_limit_candidates):
                if (
                    candidate.source_document_id == source.source_document_id
                    and candidate.page == locator.page
                    and candidate.section == locator.section
                    and candidate.figure_label == locator.figure_label
                    and candidate.candidate_reason == reason
                ):
                    del rejected_before_limit_candidates[index]
                    break

        def add(
            *,
            source: ArchivedFigureSource,
            locator: SourceFigureLocatorV1,
            asset_url: str | None,
            provenance: str,
            decision: SourceFigureDecision,
            reason: str,
            blob: ArchivedFigureAsset | None = None,
            sha256: str | None = None,
            mime_type: str | None = None,
            byte_size: int | None = None,
            media_record: SourceMediaRecord | None = None,
            width: int | None = None,
            height: int | None = None,
            alt_text: str | None = None,
            caption_text: str | None = None,
            nearby_heading_text: str | None = None,
            context_before: str | None = None,
            context_after: str | None = None,
            in_article_body: bool = False,
            anchor: str | None = None,
        ) -> bool:
            nonlocal content_candidate_count, stored_rejected_count, total_figure_bytes
            nonlocal truncated, truncated_count
            observed_width = width
            observed_height = height
            if media_record is not None:
                if observed_width is None:
                    observed_width = media_record.width
                if observed_height is None:
                    observed_height = media_record.height
            if blob is not None:
                if observed_width is None:
                    observed_width = blob.width
                if observed_height is None:
                    observed_height = blob.height
            if image_dimensions_exceed_limits(
                observed_width,
                observed_height,
                maximum_pixels=self._max_figure_pixels,
                maximum_side_length=self._max_figure_side_length,
            ):
                decision = SourceFigureDecision.REJECTED
                reason = SourceMediaReasonCode.IMAGE_TOO_LARGE_DIMENSIONS.value
                blob = None
            elif _is_below_minimum_dimensions(observed_width, observed_height):
                decision = SourceFigureDecision.REJECTED
                reason = SourceMediaReasonCode.BELOW_MINIMUM_DIMENSIONS.value
                blob = None
            if sha256 is not None:
                duplicate_index = indices_by_hash.get(sha256)
                if duplicate_index is not None:
                    previous = found[duplicate_index]
                    if not (
                        decision is SourceFigureDecision.ACCEPTED
                        and previous.decision is not SourceFigureDecision.ACCEPTED
                        and previous.decision_reason
                        not in {
                            "figure_exceeds_byte_limit",
                            SourceMediaReasonCode.IMAGE_TOO_LARGE_DIMENSIONS.value,
                            "inventory_exceeds_total_byte_limit",
                        }
                    ):
                        if decision is SourceFigureDecision.REJECTED:
                            record_pre_limit_rejection(
                                source=source, locator=locator, reason=reason
                            )
                        return True
                if sha256 in truncated_hashes:
                    return True
            else:
                location = (source.source_document_id, asset_url or locator.figure_label or "")
                if location in seen_locations or location in truncated_locations:
                    return True
            duplicate = sha256 is not None and sha256 in indices_by_hash
            count_total_bytes = False
            if byte_size is not None:
                if byte_size > self._max_figure_bytes:
                    decision = SourceFigureDecision.REJECTED
                    reason = "figure_exceeds_byte_limit"
                    blob = None
                elif _total_limit_exceeded(
                    duplicate, total_figure_bytes, byte_size, self._max_total_figure_bytes
                ):
                    decision = SourceFigureDecision.REJECTED
                    reason = "inventory_exceeds_total_byte_limit"
                    blob = None
                else:
                    count_total_bytes = (
                        not duplicate and decision is not SourceFigureDecision.REJECTED
                    )
            if decision is SourceFigureDecision.REJECTED:
                record_pre_limit_rejection(source=source, locator=locator, reason=reason)
            replaces_rejected = (
                sha256 is not None
                and duplicate
                and (found[indices_by_hash[sha256]].decision is SourceFigureDecision.REJECTED)
            )
            # Rejected outcomes are summarized separately and never consume content slots.
            needs_content_slot = decision is not SourceFigureDecision.REJECTED and (
                not duplicate or replaces_rejected
            )
            if needs_content_slot and content_candidate_count >= self._max_figures:
                truncated = True
                truncated_count += 1
                decision_key = decision.value
                truncated_decision_counts[decision_key] = (
                    truncated_decision_counts.get(decision_key, 0) + 1
                )
                reason_counts = truncated_reason_counts.setdefault(decision_key, {})
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
                if sha256 is not None:
                    truncated_hashes.add(sha256)
                else:
                    truncated_locations.add(
                        (source.source_document_id, asset_url or locator.figure_label or "")
                    )
                if len(truncated_candidates) < MAX_SOURCE_FIGURE_TRUNCATION_DIAGNOSTICS:
                    truncated_candidates.append(
                        SourceFigureTruncationDiagnostic(
                            source_document_id=source.source_document_id,
                            page=locator.page,
                            section=locator.section,
                            figure_label=locator.figure_label,
                            candidate_decision=decision.value,
                            candidate_reason=reason,
                        )
                    )
                warnings.add("source_figure_inventory_max_figure_limit")
                return True
            if (
                decision is SourceFigureDecision.REJECTED
                and stored_rejected_count >= MAX_SOURCE_FIGURE_REJECTION_DIAGNOSTICS
            ):
                if sha256 is None:
                    seen_locations.add(
                        (source.source_document_id, asset_url or locator.figure_label or "")
                    )
                return True
            if byte_size is not None and count_total_bytes:
                total_figure_bytes += byte_size
            selected_locator = SourceFigureLocatorV1(
                page=locator.page,
                section=locator.section,
                figure_label=locator.figure_label,
                original_asset_url=asset_url,
            )
            figure = ResolvedSourceFigureV1(
                figure_id=source_figure_id(
                    source_document_id=source.source_document_id,
                    sha256=sha256,
                    source=source.source_url,
                    locator=selected_locator,
                ),
                blob_id=blob.blob_id if blob is not None else None,
                sha256=blob.sha256 if blob is not None else sha256,
                mime_type=_allowed_mime(blob.mime_type)
                if blob is not None
                else _allowed_mime(mime_type),
                byte_size=blob.byte_size if blob is not None else byte_size,
                source_document_id=source.source_document_id,
                source=source.source_url,
                provenance=provenance,
                locator=selected_locator,
                decision=decision,
                decision_reason=reason,
            )
            catalog_metadata[figure.figure_id] = SourceFigureCatalogMetadata(
                alt_text=(media_record.alt_text if media_record is not None else None) or alt_text,
                caption_text=(media_record.caption_text if media_record is not None else None)
                or caption_text,
                nearby_heading_text=(
                    media_record.nearby_heading_text if media_record is not None else None
                )
                or nearby_heading_text,
                context_before=context_before,
                context_after=context_after,
                in_article_body=in_article_body,
                anchor=(media_record.anchor if media_record is not None else None) or anchor,
                width=observed_width,
                height=observed_height,
                aspect_ratio_warning=_is_extreme_aspect_ratio(observed_width, observed_height),
            )
            if sha256 is not None:
                if duplicate:
                    if replaces_rejected:
                        clear_replaced_rejection(
                            source=source,
                            locator=found[indices_by_hash[sha256]].locator,
                            reason=found[indices_by_hash[sha256]].decision_reason,
                        )
                    found[indices_by_hash[sha256]] = figure
                    if replaces_rejected:
                        stored_rejected_count -= 1
                    if needs_content_slot:
                        content_candidate_count += 1
                else:
                    indices_by_hash[sha256] = len(found)
                    found.append(figure)
                    if needs_content_slot:
                        content_candidate_count += 1
                    elif decision is SourceFigureDecision.REJECTED:
                        stored_rejected_count += 1
            else:
                seen_locations.add(
                    (source.source_document_id, asset_url or locator.figure_label or "")
                )
                found.append(figure)
                if needs_content_slot:
                    content_candidate_count += 1
                elif decision is SourceFigureDecision.REJECTED:
                    stored_rejected_count += 1
            return True

        observations_by_source: dict[UUID, list[SourceMediaObservation]] = {}
        for observation in extract_source_media_observations(tuple(ordered_sources)):
            observations_by_source.setdefault(observation.source_document_id, []).append(
                observation
            )
        media_by_location = {
            (record.source_document_id, record.dom_locator): record
            for record in media_candidates
            if record.dom_locator is not None
        }

        def source_priority(source: ArchivedFigureSource) -> tuple[int, int, str, str]:
            observations = observations_by_source.get(source.source_document_id, ())
            usable_body_images = sum(
                observation.in_article_body
                and observation.pre_exclusion_reason is None
                and (
                    (
                        record := media_by_location.get(
                            (source.source_document_id, observation.dom_locator)
                        )
                    )
                    is None
                    or record.status is SourceMediaStatus.ACCEPTED_FOR_REVIEW
                )
                for observation in observations
            )
            body_images = sum(item.in_article_body for item in observations)
            return (
                -usable_body_images,
                -body_images,
                source.source_url,
                source.source_document_id.hex,
            )

        ordered_sources = tuple(sorted(ordered_sources, key=source_priority))

        def observation_priority(
            source: ArchivedFigureSource, item: tuple[int, SourceMediaObservation]
        ) -> tuple[bool, bool, int]:
            index, observation = item
            media_record = media_by_location.get(
                (source.source_document_id, observation.dom_locator)
            )
            low_value = observation.pre_exclusion_reason is not None or (
                media_record is not None
                and (
                    media_record.status is SourceMediaStatus.EXCLUDED_BY_RULE
                    or media_record.reason_code
                    in {
                        SourceMediaReasonCode.DUPLICATE_EXACT_HASH,
                        SourceMediaReasonCode.DUPLICATE_PERCEPTUAL_HASH,
                        SourceMediaReasonCode.BELOW_MINIMUM_DIMENSIONS,
                        SourceMediaReasonCode.BELOW_MINIMUM_BYTES,
                    }
                )
            )
            return (low_value, not observation.in_article_body, index)

        for source in ordered_sources:
            if (
                len(source.content) > self._max_source_bytes
                or source.byte_size > self._max_source_bytes
            ):
                warnings.add("source_figure_source_exceeds_byte_limit")
                continue
            mime_type = _normalized_mime(source.mime_type)
            if mime_type == "application/pdf":
                _pdf_extractions, pdf_warning = _pdf_images(source)
                if pdf_warning is not None:
                    warnings.add(pdf_warning)
            indexed_observations = tuple(
                enumerate(observations_by_source.get(source.source_document_id, ()), start=1)
            )
            indexed_observations = tuple(
                sorted(
                    indexed_observations,
                    key=lambda item: observation_priority(source, item),
                )
            )
            for index, observation in indexed_observations:
                if observation.is_page_excerpt:
                    warnings.add("source_figure_pdf_page_excerpt_needed")
                    continue
                label = observation.alt_text or (
                    observation.dom_locator.rsplit(":", 1)[-1]
                    if mime_type == "application/pdf"
                    else f"HTML image {index}"
                )
                asset_url = observation.requested_url
                if asset_url and asset_url.casefold().startswith("data:"):
                    embedded = observation.image_bytes
                    digest = hashlib.sha256(embedded).hexdigest() if embedded is not None else None
                    image_mime = _sniff_mime(embedded) if embedded is not None else None
                    safe_asset_url = (
                        f"data:{image_mime or 'image/unknown'};sha256={digest}"
                        if digest is not None
                        else "data:image/unknown;sha256=unavailable"
                    )
                    asset_url = safe_asset_url
                locator = SourceFigureLocatorV1(
                    page=observation.page,
                    section=observation.nearby_heading_text,
                    figure_label=label.strip() if label else f"HTML image {index}",
                    original_asset_url=asset_url,
                )
                media_record = media_by_location.get(
                    (source.source_document_id, observation.dom_locator)
                )
                provenance = _media_provenance(source, observation)
                if observation.pre_exclusion_reason is not None:
                    if not add(
                        source=source,
                        locator=locator,
                        asset_url=asset_url,
                        provenance=provenance,
                        decision=SourceFigureDecision.REJECTED,
                        reason=observation.pre_exclusion_reason.value,
                        media_record=media_record,
                        alt_text=observation.alt_text,
                        caption_text=observation.caption_text,
                        nearby_heading_text=observation.nearby_heading_text,
                        context_before=observation.context_before,
                        context_after=observation.context_after,
                        in_article_body=observation.in_article_body,
                        anchor=observation.anchor,
                    ):
                        break
                    continue
                if (
                    media_record is not None
                    and media_record.status is SourceMediaStatus.EXCLUDED_BY_RULE
                ):
                    if not add(
                        source=source,
                        locator=locator,
                        asset_url=asset_url,
                        provenance=provenance,
                        decision=SourceFigureDecision.REJECTED,
                        reason=media_record.reason_code.value,
                        sha256=media_record.sha256,
                        mime_type=media_record.mime_type,
                        byte_size=media_record.byte_size,
                        media_record=media_record,
                        alt_text=observation.alt_text,
                        caption_text=observation.caption_text,
                        nearby_heading_text=observation.nearby_heading_text,
                        context_before=observation.context_before,
                        context_after=observation.context_after,
                        in_article_body=observation.in_article_body,
                        anchor=observation.anchor,
                    ):
                        break
                    continue
                if (
                    media_record is not None
                    and media_record.status is SourceMediaStatus.COLLECTION_FAILED
                ):
                    if not add(
                        source=source,
                        locator=locator,
                        asset_url=asset_url,
                        provenance=provenance,
                        decision=SourceFigureDecision.PENDING,
                        reason=media_record.reason_code.value,
                        sha256=media_record.sha256,
                        mime_type=media_record.mime_type,
                        byte_size=media_record.byte_size,
                        media_record=media_record,
                        alt_text=observation.alt_text,
                        caption_text=observation.caption_text,
                        nearby_heading_text=observation.nearby_heading_text,
                        context_before=observation.context_before,
                        context_after=observation.context_after,
                        in_article_body=observation.in_article_body,
                        anchor=observation.anchor,
                    ):
                        break
                    continue
                if observation.image_bytes is not None:
                    content = observation.image_bytes
                    digest = hashlib.sha256(content).hexdigest()
                    image_mime = _sniff_mime(content)
                    width, height = image_dimensions(content, image_mime)
                    observed = _ObservedImage(digest, image_mime, len(content), None, width, height)
                    matched = assets_by_hash.get(digest)
                    decision, reason = _resolve_observed_bytes(
                        observed,
                        matched,
                        self._max_figure_bytes,
                        self._max_figure_pixels,
                        self._max_figure_side_length,
                    )
                    if (
                        decision is SourceFigureDecision.ACCEPTED
                        and media_record is not None
                        and media_record.status is SourceMediaStatus.ACCEPTED_FOR_REVIEW
                    ):
                        reason = "accepted_for_review"
                    if not add(
                        source=source,
                        locator=locator,
                        asset_url=asset_url,
                        provenance=provenance,
                        decision=decision,
                        reason=reason,
                        blob=matched if decision is SourceFigureDecision.ACCEPTED else None,
                        sha256=digest,
                        mime_type=image_mime,
                        byte_size=len(content),
                        width=width,
                        height=height,
                        media_record=media_record,
                        alt_text=observation.alt_text,
                        caption_text=observation.caption_text,
                        nearby_heading_text=observation.nearby_heading_text,
                        context_before=observation.context_before,
                        context_after=observation.context_after,
                        in_article_body=observation.in_article_body,
                        anchor=observation.anchor,
                    ):
                        break
                    continue
                if asset_url is None:
                    if not add(
                        source=source,
                        locator=locator,
                        asset_url=None,
                        provenance=provenance,
                        decision=SourceFigureDecision.REJECTED,
                        reason="invalid_image_source_url",
                        media_record=media_record,
                        alt_text=observation.alt_text,
                        caption_text=observation.caption_text,
                        nearby_heading_text=observation.nearby_heading_text,
                        context_before=observation.context_before,
                        context_after=observation.context_after,
                        in_article_body=observation.in_article_body,
                        anchor=observation.anchor,
                    ):
                        break
                    continue
                matched_asset = (
                    assets_by_hash.get(media_record.sha256)
                    if media_record is not None and media_record.sha256 is not None
                    else None
                )
                if media_record is None or media_record.sha256 is None:
                    matched_asset = assets_by_url.get(_canonical_http_url(asset_url) or "")
                decision, reason = _resolve_archived_asset(
                    matched_asset,
                    self._max_figure_bytes,
                    self._max_figure_pixels,
                    self._max_figure_side_length,
                )
                if (
                    decision is SourceFigureDecision.ACCEPTED
                    and media_record is not None
                    and media_record.status is SourceMediaStatus.ACCEPTED_FOR_REVIEW
                ):
                    reason = (
                        "accepted_for_review"
                        if matched_asset is not None
                        else "image_bytes_not_in_blob_store"
                    )
                    decision = (
                        SourceFigureDecision.ACCEPTED
                        if matched_asset is not None
                        else SourceFigureDecision.PENDING
                    )
                if not add(
                    source=source,
                    locator=locator,
                    asset_url=asset_url,
                    provenance=provenance,
                    decision=decision,
                    reason=reason,
                    blob=matched_asset if decision is SourceFigureDecision.ACCEPTED else None,
                    sha256=matched_asset.sha256 if matched_asset is not None else None,
                    mime_type=matched_asset.mime_type if matched_asset is not None else None,
                    byte_size=matched_asset.byte_size if matched_asset is not None else None,
                    media_record=media_record,
                    alt_text=observation.alt_text,
                    caption_text=observation.caption_text,
                    nearby_heading_text=observation.nearby_heading_text,
                    context_before=observation.context_before,
                    context_after=observation.context_after,
                    in_article_body=observation.in_article_body,
                    anchor=observation.anchor,
                ):
                    break
        ordered = tuple(
            sorted(
                found,
                key=lambda item: (
                    item.source_document_id.hex,
                    item.locator.page or 0,
                    item.locator.original_asset_url or "",
                    item.sha256 or "",
                    item.figure_id.hex,
                ),
            )
        )
        provenance_diagnostics: list[SourceFigureProvenanceDiagnostic] = []
        for figure in ordered:
            provenance_diagnostics.append(
                SourceFigureProvenanceDiagnostic(
                    stage=SourceFigureProvenanceStage.DISCOVERED,
                    source_document_id=figure.source_document_id,
                    figure_id=figure.figure_id,
                )
            )
            if figure.decision is SourceFigureDecision.ACCEPTED:
                if figure.blob_id is not None and figure.sha256 is not None:
                    provenance_diagnostics.append(
                        SourceFigureProvenanceDiagnostic(
                            stage=SourceFigureProvenanceStage.ARCHIVED,
                            source_document_id=figure.source_document_id,
                            figure_id=figure.figure_id,
                            blob_id=figure.blob_id,
                            sha256=figure.sha256,
                        )
                    )
            elif figure.decision is SourceFigureDecision.PENDING:
                rejection_stage = _provenance_rejection_stage(figure.decision_reason)
                if rejection_stage in {
                    SourceFigureProvenanceStage.REJECTED_SECURITY,
                    SourceFigureProvenanceStage.REJECTED_FORMAT,
                }:
                    provenance_diagnostics.append(
                        SourceFigureProvenanceDiagnostic(
                            stage=rejection_stage,
                            source_document_id=figure.source_document_id,
                            figure_id=figure.figure_id,
                            reason_code=figure.decision_reason,
                        )
                    )
                elif _is_download_failure_reason(figure.decision_reason):
                    provenance_diagnostics.append(
                        SourceFigureProvenanceDiagnostic(
                            stage=SourceFigureProvenanceStage.DOWNLOAD_FAILED,
                            source_document_id=figure.source_document_id,
                            figure_id=figure.figure_id,
                            reason_code=figure.decision_reason,
                        )
                    )
            else:
                provenance_diagnostics.append(
                    SourceFigureProvenanceDiagnostic(
                        stage=_provenance_rejection_stage(figure.decision_reason),
                        source_document_id=figure.source_document_id,
                        figure_id=figure.figure_id,
                        reason_code=figure.decision_reason,
                    )
                )
        return SourceFigureInventoryResult(
            figures=ordered,
            truncated=truncated,
            truncated_count=truncated_count,
            rejected_before_limit_count=rejected_before_limit_count,
            max_figures=self._max_figures,
            rejected_before_limit_reason_counts=rejected_before_limit_reason_counts,
            rejected_before_limit_candidates=tuple(rejected_before_limit_candidates),
            truncated_decision_counts=truncated_decision_counts,
            truncated_reason_counts=truncated_reason_counts,
            truncated_candidates=tuple(truncated_candidates),
            warnings=tuple(sorted(warnings)),
            policy_sha256=policy_sha256,
            catalog_metadata=catalog_metadata,
            provenance_diagnostics=tuple(provenance_diagnostics),
        )


@dataclass(frozen=True, slots=True)
class _ObservedImage:
    sha256: str | None
    mime_type: str | None
    byte_size: int | None
    error: str | None
    width: int | None = None
    height: int | None = None


def _data_uri(value: str, max_bytes: int) -> _ObservedImage:
    match = _DATA_URI_PREFIX.fullmatch(value)
    if match is None:
        return _ObservedImage(None, None, None, "invalid_data_uri")
    metadata, encoded = match.groups()
    metadata_parts = metadata.split(";") if metadata else []
    declared_mime = _normalized_mime(metadata_parts[0] if metadata_parts else "text/plain")
    is_base64 = any(part.casefold() == "base64" for part in metadata_parts[1:])
    if len(encoded) > max_bytes * (4 if is_base64 else 3) + 8:
        return _ObservedImage(None, _allowed_mime(declared_mime), None, "figure_exceeds_byte_limit")
    try:
        content = (
            base64.b64decode(encoded, validate=True) if is_base64 else unquote_to_bytes(encoded)
        )
    except (ValueError, binascii.Error):
        return _ObservedImage(None, _allowed_mime(declared_mime), None, "invalid_data_uri_payload")
    digest = hashlib.sha256(content).hexdigest()
    actual_mime = _sniff_mime(content)
    if len(content) > max_bytes:
        return _ObservedImage(
            digest, _allowed_mime(actual_mime), len(content), "figure_exceeds_byte_limit"
        )
    if actual_mime is None or actual_mime not in SUPPORTED_MEDIA_MIME_TYPES:
        return _ObservedImage(digest, None, len(content), "unsupported_image_mime_type")
    width, height = image_dimensions(content, actual_mime)
    if image_dimensions_exceed_limits(
        width,
        height,
        maximum_pixels=MAX_SOURCE_FIGURE_PIXELS,
        maximum_side_length=MAX_SOURCE_FIGURE_SIDE_LENGTH,
    ):
        return _ObservedImage(
            digest,
            actual_mime,
            len(content),
            SourceMediaReasonCode.IMAGE_TOO_LARGE_DIMENSIONS.value,
            width,
            height,
        )
    if declared_mime != actual_mime:
        return _ObservedImage(
            digest, actual_mime, len(content), "data_uri_mime_mismatch", width, height
        )
    return _ObservedImage(digest, actual_mime, len(content), None, width, height)


def _resolve_observed_bytes(
    observed: _ObservedImage,
    asset: ArchivedFigureAsset | None,
    max_figure_bytes: int = MAX_SOURCE_FIGURE_BYTES,
    max_figure_pixels: int = MAX_SOURCE_FIGURE_PIXELS,
    max_figure_side_length: int = MAX_SOURCE_FIGURE_SIDE_LENGTH,
) -> tuple[SourceFigureDecision, str]:
    if observed.error is not None:
        return SourceFigureDecision.REJECTED, observed.error
    if image_dimensions_exceed_limits(
        observed.width if observed.width is not None else (asset.width if asset else None),
        observed.height if observed.height is not None else (asset.height if asset else None),
        maximum_pixels=max_figure_pixels,
        maximum_side_length=max_figure_side_length,
    ):
        return SourceFigureDecision.REJECTED, SourceMediaReasonCode.IMAGE_TOO_LARGE_DIMENSIONS.value
    width = observed.width if observed.width is not None else (asset.width if asset else None)
    height = observed.height if observed.height is not None else (asset.height if asset else None)
    if _is_below_minimum_dimensions(width, height):
        return SourceFigureDecision.REJECTED, SourceMediaReasonCode.BELOW_MINIMUM_DIMENSIONS.value
    if observed.mime_type not in SUPPORTED_MEDIA_MIME_TYPES:
        return SourceFigureDecision.REJECTED, "unsupported_image_mime_type"
    if asset is None:
        return SourceFigureDecision.PENDING, "image_bytes_not_in_blob_store"
    if (
        asset.sha256 != observed.sha256
        or _allowed_mime(asset.mime_type) != observed.mime_type
        or asset.byte_size != observed.byte_size
    ):
        return SourceFigureDecision.REJECTED, "archived_blob_metadata_mismatch"
    return _resolve_archived_asset(
        asset,
        max_figure_bytes,
        max_figure_pixels,
        max_figure_side_length,
    )


def _total_limit_exceeded(
    duplicate: bool, current_size: int, candidate_size: int, maximum: int
) -> bool:
    return not duplicate and current_size + candidate_size > maximum


def _resolve_archived_asset(
    asset: ArchivedFigureAsset | None,
    max_figure_bytes: int,
    max_figure_pixels: int = MAX_SOURCE_FIGURE_PIXELS,
    max_figure_side_length: int = MAX_SOURCE_FIGURE_SIDE_LENGTH,
) -> tuple[SourceFigureDecision, str]:
    if asset is None:
        return SourceFigureDecision.PENDING, "image_not_in_local_archive"
    if _allowed_mime(asset.mime_type) is None:
        return SourceFigureDecision.REJECTED, "unsupported_image_mime_type"
    if asset.byte_size > max_figure_bytes:
        return SourceFigureDecision.REJECTED, "figure_exceeds_byte_limit"
    if image_dimensions_exceed_limits(
        asset.width,
        asset.height,
        maximum_pixels=max_figure_pixels,
        maximum_side_length=max_figure_side_length,
    ):
        return SourceFigureDecision.REJECTED, SourceMediaReasonCode.IMAGE_TOO_LARGE_DIMENSIONS.value
    if _is_below_minimum_dimensions(asset.width, asset.height):
        return SourceFigureDecision.REJECTED, SourceMediaReasonCode.BELOW_MINIMUM_DIMENSIONS.value
    return SourceFigureDecision.ACCEPTED, "matched_archived_blob"


def _is_extreme_aspect_ratio(width: int | None, height: int | None) -> bool:
    return (
        width is not None
        and height is not None
        and width > 0
        and height > 0
        and max(width / height, height / width) > MAX_SOURCE_FIGURE_ASPECT_RATIO
    )


def _is_below_minimum_dimensions(width: int | None, height: int | None) -> bool:
    return (width is not None and width < 160) or (height is not None and height < 100)


def _is_download_failure_reason(reason: str) -> bool:
    return reason in {
        SourceMediaReasonCode.COLLECTION_UNAVAILABLE.value,
        SourceMediaReasonCode.COLLECTION_FAILED.value,
        SourceMediaReasonCode.PDF_IMAGE_EXTRACTION_FAILED.value,
    }


def _provenance_rejection_stage(reason: str) -> SourceFigureProvenanceStage:
    if reason in {
        SourceMediaReasonCode.INVALID_SOURCE_URL.value,
        SourceMediaReasonCode.UNSAFE_DESTINATION.value,
        SourceMediaReasonCode.COLLECTION_SIZE_LIMIT.value,
        SourceMediaReasonCode.EXCEEDS_MAXIMUM_BYTES.value,
        SourceMediaReasonCode.IMAGE_TOO_LARGE_DIMENSIONS.value,
        "invalid_image_source_url",
        "figure_exceeds_byte_limit",
        "inventory_exceeds_total_byte_limit",
    }:
        return SourceFigureProvenanceStage.REJECTED_SECURITY
    if reason in {
        SourceMediaReasonCode.NOT_AN_IMAGE.value,
        SourceMediaReasonCode.UNSUPPORTED_IMAGE_TYPE.value,
        "unsupported_image_mime_type",
        "data_uri_mime_mismatch",
    }:
        return SourceFigureProvenanceStage.REJECTED_FORMAT
    return SourceFigureProvenanceStage.REJECTED_EDITORIAL


def _pdf_images(
    source: ArchivedFigureSource,
) -> tuple[tuple[tuple[int, str | None, bytes | None, str | None], ...], str | None]:
    observations = extract_source_media_observations((source,))
    return (
        tuple(
            (
                observation.page or 1,
                observation.dom_locator.rsplit(":", 1)[-1],
                observation.image_bytes,
                observation.extraction_error,
            )
            for observation in observations
            if not observation.is_page_excerpt
        ),
        None,
    )


def _sniff_mime(content: bytes) -> str | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    sample = content[:1024].lstrip(b"\xef\xbb\xbf\x00\t\r\n ").lower()
    if re.match(rb"(?:<\?xml[^>]*\?>\s*)?<svg(?:\s|>)", sample):
        return "image/svg+xml"
    return None


def _media_provenance(source: ArchivedFigureSource, observation: SourceMediaObservation) -> str:
    details = [
        f"archived source document {source.source_document_id}",
        observation.dom_locator,
    ]
    for label, value in (
        ("alt", observation.alt_text),
        ("caption", observation.caption_text),
        ("heading", observation.nearby_heading_text),
        ("anchor", observation.anchor),
    ):
        if value:
            details.append(f"{label}: {value}")
    return "; ".join(details)


def _normalized_mime(value: str) -> str:
    return value.split(";", 1)[0].strip().casefold()


def _allowed_mime(value: str | None) -> SourceFigureMimeType | None:
    if value is None:
        return None
    normalized = _normalized_mime(value)
    return normalized if normalized in SUPPORTED_MEDIA_MIME_TYPES else None


def _canonical_http_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return canonicalize_http_url(value)
    except (AttributeError, ValueError):
        return None


class SourceMediaArchiver(Protocol):
    @property
    def policy_sha256(self) -> str: ...

    async def collect(
        self,
        subject_id: UUID,
        sources: tuple[ArchivedFigureSource, ...],
        *,
        cancellation_check: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[SourceMediaRecord, ...]: ...


async def load_archived_source_figure_inventory(
    *,
    subject_id: UUID,
    extraction_sources: Sequence[ProductionSourceExtractionV1],
    source_document_repository: SourceDocumentRepository,
    blob_repository: BlobRepository,
    artifact_store: ProductionArtifactStore,
    inventory: SourceFigureInventory | None = None,
    media_archiver: SourceMediaArchiver | None = None,
    source_media_repository: SourceMediaRepository | None = None,
    media_policy_sha256: str | None = None,
    cancellation_check: Callable[[], Awaitable[None]] | None = None,
) -> SourceFigureInventoryResult:
    """Build an inventory from archived sources and policy-approved media candidates.

    If no persisted media repository is supplied, ``media_archiver`` collects
    candidates from the already archived pages before resolving the inventory.
    Production enrichment opts into that behavior through its runtime setting;
    read-only callers supply the repository and never fetch image URLs.
    """
    scanner = inventory or SourceFigureInventory()
    documents = await source_document_repository.list_for_subject(subject_id)
    documents_by_id = {document.id: document for document in documents}
    descriptor_by_blob_id: dict[UUID, BlobDescriptor | None] = {}

    async def descriptor_for(blob_id: UUID) -> BlobDescriptor | None:
        if blob_id not in descriptor_by_blob_id:
            record = await blob_repository.get(blob_id)
            descriptor_by_blob_id[blob_id] = record.descriptor if record is not None else None
        return descriptor_by_blob_id[blob_id]

    def effective_blob_id(document: SourceDocument) -> UUID:
        return document.decoded_blob_id or document.blob_id

    archived_assets: list[ArchivedFigureAsset] = []
    for document in sorted(documents, key=lambda item: item.id.hex):
        blob_id = effective_blob_id(document)
        descriptor = await descriptor_for(blob_id)
        if descriptor is None:
            continue
        mime_type = _normalized_mime(document.detected_mime_type or descriptor.mime_type)
        if not mime_type.startswith("image/"):
            continue
        width: int | None = None
        height: int | None = None
        if descriptor.size <= MAX_SOURCE_FIGURE_BYTES:
            content = await artifact_store.read_bytes(blob_id, max_bytes=MAX_SOURCE_FIGURE_BYTES)
            width, height = image_dimensions(content, mime_type)
        archived_assets.append(
            ArchivedFigureAsset(
                source_document_id=document.id,
                source_url=document.final_url,
                blob_id=blob_id,
                sha256=descriptor.sha256,
                mime_type=mime_type,
                byte_size=descriptor.size,
                width=width,
                height=height,
            )
        )

    archived_sources: list[ArchivedFigureSource] = []
    loader_warnings: set[str] = set()
    for source in sorted(
        extraction_sources,
        key=lambda item: (item.canonical_url, item.source_document_id.hex),
    ):
        source_document_id = source.source_document_id
        source_document = documents_by_id.get(source_document_id)
        if source_document is None or source_document.subject_id != subject_id:
            loader_warnings.add("source_figure_source_document_unavailable")
            continue
        blob_id = effective_blob_id(source_document)
        descriptor = await descriptor_for(blob_id)
        if descriptor is None:
            loader_warnings.add("source_figure_source_blob_unavailable")
            continue
        mime_type = _normalized_mime(source_document.detected_mime_type or descriptor.mime_type)
        if mime_type not in {"text/html", "application/xhtml+xml", "application/pdf"}:
            continue
        content = b""
        if descriptor.size <= scanner._max_source_bytes:
            content = await artifact_store.read_bytes(blob_id, max_bytes=scanner._max_source_bytes)
        archived_sources.append(
            ArchivedFigureSource(
                source_document_id=source_document_id,
                source_url=source_document.final_url or source.canonical_url,
                mime_type=mime_type,
                blob_id=blob_id,
                sha256=descriptor.sha256,
                byte_size=descriptor.size,
                content=content,
            )
        )

    media_candidates: tuple[SourceMediaRecord, ...] = ()
    policy_sha256 = media_policy_sha256
    if source_media_repository is not None and policy_sha256 is not None:
        media_candidates = tuple(
            await source_media_repository.list_for_subject_policy(subject_id, policy_sha256)
        )
    elif media_archiver is not None and archived_sources:
        if cancellation_check is None:
            media_candidates = await media_archiver.collect(
                subject_id, tuple(archived_sources)
            )
        else:
            media_candidates = await media_archiver.collect(
                subject_id,
                tuple(archived_sources),
                cancellation_check=cancellation_check,
            )
        policy_sha256 = media_archiver.policy_sha256
    for candidate in media_candidates:
        if (
            candidate.subject_id != subject_id
            or candidate.status is not SourceMediaStatus.ACCEPTED_FOR_REVIEW
            or candidate.source_document_id not in documents_by_id
            or candidate.blob_id is None
            or candidate.sha256 is None
            or candidate.mime_type is None
            or candidate.byte_size is None
            or candidate.byte_size <= 0
            or candidate.byte_size > MAX_SOURCE_FIGURE_BYTES
        ):
            continue
        candidate_mime = _allowed_mime(candidate.mime_type)
        if candidate_mime is None:
            continue
        descriptor = await descriptor_for(candidate.blob_id)
        if (
            descriptor is None
            or descriptor.sha256 != candidate.sha256
            or descriptor.size != candidate.byte_size
            or _allowed_mime(descriptor.mime_type) != candidate_mime
        ):
            continue
        content = await artifact_store.read_bytes(
            candidate.blob_id, max_bytes=MAX_SOURCE_FIGURE_BYTES
        )
        if (
            len(content) != candidate.byte_size
            or hashlib.sha256(content).hexdigest() != candidate.sha256
        ):
            continue
        archived_assets.append(
            ArchivedFigureAsset(
                source_document_id=candidate.source_document_id,
                source_url=candidate.requested_url,
                blob_id=candidate.blob_id,
                sha256=candidate.sha256,
                mime_type=candidate_mime,
                byte_size=candidate.byte_size,
                width=candidate.width,
                height=candidate.height,
            )
        )

    result = scanner.inventory(
        tuple(archived_sources),
        tuple(archived_assets),
        media_candidates=media_candidates,
        policy_sha256=policy_sha256,
    )
    if not loader_warnings:
        return result
    return replace(result, warnings=tuple(sorted(set(result.warnings) | loader_warnings)))
