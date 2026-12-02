"""Read-only per-sample projection for the investigation workshop."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from cti_app.domain.classification import TLP
from cti_app.domain.entities import Sample, SampleState
from cti_app.domain.investigation import (
    EvidenceObservation,
    InvestigationFinding,
    SampleAssociation,
    SampleQualification,
    ToolInvocation,
    ToolInvocationStatus,
)

_HASH_TYPE_BY_LENGTH = {32: "md5", 40: "sha1", 64: "sha256"}
_HASH_PATTERN = re.compile(r"^(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})$")
_STATIC_ANALYSIS_KINDS = frozenset({"binary_analysis", "binary_string"})


class SampleSheetAssociationV1(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    association_id: UUID
    qualification: SampleQualification
    version: int


class SampleSheetHashAliasV1(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    hash_type: Literal["md5", "sha1", "sha256"]
    value: str


class SampleSheetObservationRefV1(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    observation_id: UUID
    kind: str
    source: str


class SampleSheetFindingRefV1(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    finding_id: UUID
    version: int
    kind: str
    assessment: str


class SampleSheetOperationV1(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    invocation_id: UUID
    status: ToolInvocationStatus
    observation_refs: tuple[UUID, ...]


class InvestigationSampleSheetEntryV1(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    sample_sha256: str
    sample_type: Literal["sample"] = "sample"
    display_name: str | None
    file_extension: str | None
    hash_aliases: tuple[SampleSheetHashAliasV1, ...]
    identity_details_visible: bool
    acquisition_status: str
    archive_status: str
    associations: tuple[SampleSheetAssociationV1, ...]
    static_observations: tuple[SampleSheetObservationRefV1, ...]
    yara_observations: tuple[SampleSheetObservationRefV1, ...]
    vt_observations: tuple[SampleSheetObservationRefV1, ...]
    findings: tuple[SampleSheetFindingRefV1, ...]
    pcap_status: str
    pcap_operations: tuple[SampleSheetOperationV1, ...]


def build_investigation_sample_sheet(
    *,
    associations: Sequence[SampleAssociation],
    samples: Sequence[Sample],
    observations: Sequence[EvidenceObservation],
    findings: Sequence[InvestigationFinding],
    invocations: Sequence[ToolInvocation],
    g2_authorized: bool,
    restricted_sample_identifiers: Sequence[str] = (),
    restricted_inventory_complete: bool = True,
) -> tuple[InvestigationSampleSheetEntryV1, ...]:
    """Group canonical investigation evidence by sample SHA-256 without copying payloads."""
    associations_by_sha: dict[str, list[SampleAssociation]] = defaultdict(list)
    for association in associations:
        associations_by_sha[association.sample_sha256].append(association)

    samples_by_id = {sample.id: sample for sample in samples}
    results: list[InvestigationSampleSheetEntryV1] = []
    restricted_identifiers = {value.casefold() for value in restricted_sample_identifiers}
    observed_sample_hashes = {
        value
        for item in observations
        if item.source.casefold() == "virustotal" or item.kind.value.startswith("vt_")
        for value in (item.object_id,)
        if isinstance(value, str) and len(value) == 64 and _HASH_PATTERN.fullmatch(value)
    }
    observed_sample_hashes.update(
        value
        for item in invocations
        if item.tool_name in {"vt.download_sample", "vt.behaviour_pcap"}
        for value in (item.normalized_parameters.get("file_hash"),)
        if isinstance(value, str) and len(value) == 64 and _HASH_PATTERN.fullmatch(value)
    )
    sample_hashes = set(associations_by_sha)
    if restricted_inventory_complete:
        sample_hashes.update(observed_sample_hashes - set(associations_by_sha))
    for sha256 in sorted(sample_hashes):
        sample_associations = associations_by_sha.get(sha256, [])
        if not g2_authorized and (
            sha256.casefold() in restricted_identifiers
            or not restricted_inventory_complete
        ):
            continue
        linked_sample_ids = {
            association.sample_id
            for association in sample_associations
            if association.sample_id is not None
        }
        sample = (
            samples_by_id.get(next(iter(linked_sample_ids)))
            if len(linked_sample_ids) == 1
            else None
        )
        details_visible = (
            g2_authorized
            and sample is not None
            and sample.state is SampleState.VALIDATED
            and sample.tlp is not TLP.RED
            and any(
                association.qualification is SampleQualification.CONFIRMED
                for association in sample_associations
            )
        )
        aliases: tuple[tuple[str, str], ...] = ()
        display_name: str | None = None
        file_extension: str | None = None
        sample_tokens = {sha256}
        if sample is not None and sample.expected_hash is not None:
            expected_hash = sample.expected_hash
            if _HASH_PATTERN.fullmatch(expected_hash):
                sample_tokens.add(expected_hash)
                if details_visible and expected_hash != sha256:
                    hash_type = _HASH_TYPE_BY_LENGTH[len(expected_hash)]
                    aliases = (SampleSheetHashAliasV1(hash_type=hash_type, value=expected_hash),)
        if details_visible and sample is not None:
            display_name = sample.original_name
            file_extension = PurePosixPath(
                sample.original_name.replace("\\", "/")
            ).suffix.lower() or None

        related_observations = tuple(
            item
            for item in observations
            if item.object_id in sample_tokens or item.sha256 in sample_tokens
        )
        observation_ids = {item.id for item in related_observations}
        static_observations = tuple(
            _observation_ref(item)
            for item in related_observations
            if item.kind.value in _STATIC_ANALYSIS_KINDS
        )
        yara_observations = tuple(
            _observation_ref(item)
            for item in related_observations
            if item.kind.value == "yara_match"
        )
        vt_observations = tuple(
            _observation_ref(item)
            for item in related_observations
            if item.source.casefold() == "virustotal" or item.kind.value.startswith("vt_")
        )
        related_findings = tuple(
            SampleSheetFindingRefV1(
                finding_id=finding.id,
                version=finding.version,
                kind=finding.kind.value,
                assessment=finding.assessment.value,
            )
            for finding in findings
            if observation_ids.intersection(finding.observation_refs)
        )
        related_operations = tuple(
            item
            for item in invocations
            if item.normalized_parameters.get("file_hash") in sample_tokens
            and item.tool_name in {"vt.download_sample", "vt.behaviour_pcap"}
        )
        download_operations = tuple(
            item for item in related_operations if item.tool_name == "vt.download_sample"
        )
        if sample is not None:
            acquisition_status = "archived"
            archive_status = sample.state.value
        elif download_operations:
            latest_download = max(download_operations, key=lambda item: item.updated_at)
            acquisition_status = (
                "downloaded_not_archived"
                if latest_download.status is ToolInvocationStatus.SUCCEEDED
                else latest_download.status.value
            )
            archive_status = "not_archived"
        else:
            acquisition_status = "not_recorded"
            archive_status = "not_archived"
        pcap_operations = tuple(
            SampleSheetOperationV1(
                invocation_id=item.id,
                status=item.status,
                observation_refs=item.response_refs,
            )
            for item in related_operations
            if item.tool_name == "vt.behaviour_pcap"
        )
        pcap_status = _pcap_status(pcap_operations)
        results.append(
            InvestigationSampleSheetEntryV1(
                sample_sha256=sha256,
                display_name=display_name,
                file_extension=file_extension,
                hash_aliases=aliases,
                identity_details_visible=details_visible,
                acquisition_status=acquisition_status,
                archive_status=archive_status,
                associations=tuple(
                    SampleSheetAssociationV1(
                        association_id=association.id,
                        qualification=association.qualification,
                        version=association.version,
                    )
                    for association in sorted(
                        sample_associations,
                        key=lambda item: (item.sample_sha256, str(item.id)),
                    )
                ),
                static_observations=static_observations,
                yara_observations=yara_observations,
                vt_observations=vt_observations,
                findings=related_findings,
                pcap_status=pcap_status,
                pcap_operations=pcap_operations,
            )
        )
    return tuple(results)


def _observation_ref(item: EvidenceObservation) -> SampleSheetObservationRefV1:
    return SampleSheetObservationRefV1(
        observation_id=item.id,
        kind=item.kind.value,
        source=item.source,
    )


def _pcap_status(operations: Sequence[SampleSheetOperationV1]) -> str:
    if not operations:
        return "no_sample_operation"
    if any(
        item.status
        in {
            ToolInvocationStatus.EMPTY,
            ToolInvocationStatus.FAILED,
            ToolInvocationStatus.PARTIAL,
            ToolInvocationStatus.POLICY_DENIED,
            ToolInvocationStatus.NEEDS_REVIEW,
            ToolInvocationStatus.UNAVAILABLE,
        }
        for item in operations
    ):
        return "attention_required"
    if any(item.status is ToolInvocationStatus.SUCCEEDED for item in operations):
        return "completed"
    return "pending"


__all__ = ["InvestigationSampleSheetEntryV1", "build_investigation_sample_sheet"]
