"""Immutable analyst-opinion records and pure citation validation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, TypedDict
from uuid import UUID, uuid4, uuid5

from cti_app.domain.investigation import (
    EvidenceObservation,
    FindingAssessment,
    InvestigationFinding,
    canonical_json_bytes,
    is_advisory_observation,
)
from cti_app.domain.network_protocol import StreamDirection
from cti_app.domain.operator_screenshot import WorkspaceScreenshot
from cti_app.domain.protocol_model import (
    ProtocolDiagramKind,
    ProtocolEvidenceRefV1,
)


class OpinionBlockType(StrEnum):
    KEY_FINDINGS = "key_findings"
    ADDITIONAL_SAMPLES = "additional_samples"
    INFECTION_CHAIN_AND_CAPABILITIES = "infection_chain_and_capabilities"
    NETWORK_AND_INFRASTRUCTURE = "network_and_infrastructure"
    CLAIM_VERIFICATION = "claim_verification"
    PROPOSED_DETECTIONS = "proposed_detections"
    UNCERTAINTIES_AND_NEXT_LEADS = "uncertainties_and_next_leads"
    ANALYST_OBSERVATIONS = "analyst_observations"
    IMPLANT_MATERIALS = "implant_materials"


class ImplantMaterialType(StrEnum):
    RC4_KEY = "rc4_key"
    AES_KEY = "aes_key"
    PASSPHRASE = "passphrase"
    XOR_SCHEME = "xor_scheme"
    ATTACKER_GITHUB_C2_TOKEN = "attacker_github_c2_token"
    OTHER = "other"


class OpinionBridgeDraftingSummary(TypedDict):
    status: str
    section_count: int
    bridge_authored_section_count: int
    unlinked_sections: list[str]
    requires_acknowledgement: bool
    acknowledged: bool
    resume_available: bool
    diagnosis: str | None
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class ImplantMaterialEditorialV1:
    """A sourced sample value approved for clear-text CTI publication."""

    type: ImplantMaterialType
    value: str
    role: str
    sample_location: str
    sample_sha256: str
    evidence_observation_id: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.type, ImplantMaterialType):
            raise TypeError("Implant material type must use ImplantMaterialType")
        for name, value, maximum in (
            ("value", self.value, 4096),
            ("role", self.role, 300),
            ("sample_location", self.sample_location, 500),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > maximum:
                raise ValueError(f"Implant material {name} is invalid")
            if any(ord(character) < 32 for character in value):
                raise ValueError(f"Implant material {name} must fit on one line")
        _validate_sha256(self.sample_sha256, "implant material sample_sha256")
        if not isinstance(self.evidence_observation_id, UUID):
            raise TypeError("Implant material evidence reference must be a UUID")

    def to_payload(self) -> dict[str, str]:
        return {
            "type": self.type.value,
            "value": self.value,
            "role": self.role,
            "sample_location": self.sample_location,
            "sample_sha256": self.sample_sha256,
            "evidence_observation_id": str(self.evidence_observation_id),
        }

    @classmethod
    def from_payload(cls, value: object) -> ImplantMaterialEditorialV1:
        expected = {
            "type",
            "value",
            "role",
            "sample_location",
            "sample_sha256",
            "evidence_observation_id",
        }
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError("Implant material editorial payload has missing or unknown fields")
        if any(not isinstance(value[key], str) for key in expected):
            raise ValueError("Implant material editorial values must be text")
        return cls(
            type=ImplantMaterialType(value["type"]),
            value=value["value"],
            role=value["role"],
            sample_location=value["sample_location"],
            sample_sha256=value["sample_sha256"],
            evidence_observation_id=UUID(value["evidence_observation_id"]),
        )


def render_implant_materials_text(
    materials: Iterable[ImplantMaterialEditorialV1], *, editorial_text: str | None = None
) -> str:
    """Render canonical implant-material fields as bounded plain text, never serialized JSON."""
    parts = [editorial_text] if editorial_text else []
    for index, material in enumerate(materials, start=1):
        parts.append(
            "\n".join(
                (
                    f"Implant material {index}:",
                    f"Type: {material.type.value}",
                    f"Value: {material.value}",
                    f"Role: {material.role}",
                    f"Sample location: {material.sample_location}",
                    f"Sample SHA-256: {material.sample_sha256}",
                    f"Evidence observation: {material.evidence_observation_id}",
                )
            )
        )
    return "\n\n".join(parts)


class OpinionClaimQualification(StrEnum):
    FACT = "fact"
    INFERENCE = "inference"
    HYPOTHESIS = "hypothesis"


class AnalystObservationState(StrEnum):
    OBSERVED = "observed"
    INFERRED = "inferred"
    UNRESOLVED = "unresolved"


class AnalystObservationRelation(StrEnum):
    CONFIRMS = "confirms"
    REFUTES = "refutes"
    QUALIFIES = "qualifies"
    UNRESOLVED = "unresolved"


class NoteCitationReferenceKind(StrEnum):
    FINDING = "finding"
    OBSERVATION = "observation"


class AnalystNoteEditActorKind(StrEnum):
    HUMAN = "human"


@dataclass(frozen=True, slots=True)
class HumanNoteEditProvenanceV1:
    """Auditable human edit layered over an immutable Bridge-authored Note."""

    actor_id: str
    reason: str
    edited_text_sha256: str
    bridge_origin_opinion_version: int
    bridge_note_text_sha256: str
    bridge_source_text_sha256: str
    idempotency_key: str
    request_sha256: str
    edited_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    actor_kind: AnalystNoteEditActorKind = AnalystNoteEditActorKind.HUMAN

    def __post_init__(self) -> None:
        if self.actor_kind is not AnalystNoteEditActorKind.HUMAN:
            raise TypeError("Analyst note edit actor must be human")
        if not isinstance(self.actor_id, str) or not self.actor_id.strip():
            raise ValueError("Analyst note editor identity must not be empty")
        if self.actor_id.strip().casefold().startswith(("system:", "agent:", "bridge:")):
            raise ValueError("Analyst note editor identity must be human")
        if not isinstance(self.reason, str) or not self.reason.strip() or len(self.reason) > 4000:
            raise ValueError("Analyst note edit reason must contain 1 to 4000 characters")
        if (
            isinstance(self.bridge_origin_opinion_version, bool)
            or not isinstance(self.bridge_origin_opinion_version, int)
            or self.bridge_origin_opinion_version < 1
        ):
            raise ValueError("Bridge-origin opinion version must be positive")
        if not isinstance(self.idempotency_key, str) or not self.idempotency_key.strip():
            raise ValueError("Human note edit idempotency key must not be empty")
        if len(self.idempotency_key) > 128:
            raise ValueError("Human note edit idempotency key is too long")
        for value, name in (
            (self.edited_text_sha256, "edited note text hash"),
            (self.bridge_note_text_sha256, "Bridge note text hash"),
            (self.bridge_source_text_sha256, "Bridge source text hash"),
            (self.request_sha256, "human note edit request hash"),
        ):
            _validate_sha256(value, name)
        if (
            not isinstance(self.edited_at, datetime)
            or self.edited_at.tzinfo is None
            or self.edited_at.utcoffset() is None
        ):
            raise ValueError("Human note edit timestamp must be timezone-aware")

    def to_payload(self) -> dict[str, object]:
        return {
            "actor_kind": self.actor_kind.value,
            "actor_id": self.actor_id,
            "reason": self.reason,
            "edited_text_sha256": self.edited_text_sha256,
            "edited_at": self.edited_at.isoformat(),
            "bridge_origin_opinion_version": self.bridge_origin_opinion_version,
            "bridge_note_text_sha256": self.bridge_note_text_sha256,
            "bridge_source_text_sha256": self.bridge_source_text_sha256,
            "idempotency_key": self.idempotency_key,
            "request_sha256": self.request_sha256,
        }

    @classmethod
    def from_payload(cls, value: object) -> HumanNoteEditProvenanceV1:
        expected = {
            "actor_kind",
            "actor_id",
            "reason",
            "edited_text_sha256",
            "edited_at",
            "bridge_origin_opinion_version",
            "bridge_note_text_sha256",
            "bridge_source_text_sha256",
            "idempotency_key",
            "request_sha256",
        }
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError("Human note edit provenance has missing or unknown fields")
        string_fields = expected - {"edited_at", "bridge_origin_opinion_version"}
        if any(not isinstance(value[key], str) for key in string_fields):
            raise ValueError("Human note edit provenance values are invalid")
        if isinstance(value["bridge_origin_opinion_version"], bool) or not isinstance(
            value["bridge_origin_opinion_version"], int
        ):
            raise ValueError("Bridge-origin opinion version is invalid")
        if not isinstance(value["edited_at"], str):
            raise ValueError("Human note edit timestamp is invalid")
        try:
            edited_at = datetime.fromisoformat(value["edited_at"])
        except (TypeError, ValueError) as exc:
            raise ValueError("Human note edit timestamp is invalid") from exc
        return cls(
            actor_kind=AnalystNoteEditActorKind(value["actor_kind"]),
            actor_id=value["actor_id"],
            reason=value["reason"],
            edited_text_sha256=value["edited_text_sha256"],
            edited_at=edited_at,
            bridge_origin_opinion_version=value["bridge_origin_opinion_version"],
            bridge_note_text_sha256=value["bridge_note_text_sha256"],
            bridge_source_text_sha256=value["bridge_source_text_sha256"],
            idempotency_key=value["idempotency_key"],
            request_sha256=value["request_sha256"],
        )


@dataclass(frozen=True, slots=True)
class NoteCitationAliasV1:
    """One dossier-local Bridge alias mapped to a canonical Note reference."""

    alias: str
    citation_number: int
    reference_kind: NoteCitationReferenceKind
    reference_id: UUID
    reference_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.alias, str) or re.fullmatch(r"E\d{1,8}", self.alias) is None:
            raise ValueError("Note citation alias is invalid")
        if (
            isinstance(self.citation_number, bool)
            or not isinstance(self.citation_number, int)
            or self.citation_number < 1
        ):
            raise ValueError("Note citation number must be positive")
        if not isinstance(self.reference_kind, NoteCitationReferenceKind):
            raise TypeError("Note citation reference kind must be typed")
        if not isinstance(self.reference_id, UUID):
            raise ValueError("Note citation reference identity must be a UUID")
        if self.reference_sha256 is not None:
            _validate_sha256(self.reference_sha256, "Note citation reference hash")

    def to_payload(self) -> dict[str, object]:
        return {
            "alias": self.alias,
            "citation_number": self.citation_number,
            "reference_kind": self.reference_kind.value,
            "reference_id": str(self.reference_id),
            "reference_sha256": self.reference_sha256,
        }

    @classmethod
    def from_payload(cls, value: object) -> NoteCitationAliasV1:
        expected = {
            "alias",
            "citation_number",
            "reference_kind",
            "reference_id",
            "reference_sha256",
        }
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError("Note citation alias payload has missing or unknown fields")
        if (
            not isinstance(value["alias"], str)
            or isinstance(value["citation_number"], bool)
            or not isinstance(value["citation_number"], int)
            or not isinstance(value["reference_kind"], str)
            or not isinstance(value["reference_id"], str)
            or (
                value["reference_sha256"] is not None
                and not isinstance(value["reference_sha256"], str)
            )
        ):
            raise ValueError("Note citation alias payload values are invalid")
        return cls(
            alias=value["alias"],
            citation_number=value["citation_number"],
            reference_kind=NoteCitationReferenceKind(value["reference_kind"]),
            reference_id=UUID(value["reference_id"]),
            reference_sha256=value["reference_sha256"],
        )


@dataclass(frozen=True, slots=True)
class NoteCitationProjectionV1:
    """Versioned alias-to-canonical-reference mapping for one accepted Note."""

    mappings: tuple[NoteCitationAliasV1, ...]

    SCHEMA = "note-citations.v1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "mappings", tuple(self.mappings))
        if not self.mappings or len(self.mappings) > 100:
            raise ValueError("A Note citation projection requires 1 to 100 aliases")
        if any(not isinstance(item, NoteCitationAliasV1) for item in self.mappings):
            raise TypeError("Note citation projection mappings must be typed")
        if len({item.alias for item in self.mappings}) != len(self.mappings):
            raise ValueError("Note citation aliases must be unique")

        number_by_reference: dict[tuple[NoteCitationReferenceKind, UUID], int] = {}
        next_number = 1
        for item in self.mappings:
            reference = (item.reference_kind, item.reference_id)
            expected_number = number_by_reference.get(reference)
            if expected_number is None:
                expected_number = next_number
                number_by_reference[reference] = expected_number
                next_number += 1
            if item.citation_number != expected_number:
                raise ValueError("Note citation numbers must follow first-reference order")

    @property
    def citation_references(self) -> tuple[NoteCitationAliasV1, ...]:
        first_by_number: dict[int, NoteCitationAliasV1] = {}
        for mapping in self.mappings:
            first_by_number.setdefault(mapping.citation_number, mapping)
        return tuple(first_by_number[number] for number in sorted(first_by_number))

    def to_payload(self) -> dict[str, object]:
        return {
            "schema": self.SCHEMA,
            "mappings": [item.to_payload() for item in self.mappings],
        }

    @classmethod
    def from_payload(cls, value: object) -> NoteCitationProjectionV1:
        if (
            not isinstance(value, Mapping)
            or set(value) != {"schema", "mappings"}
            or value.get("schema") != cls.SCHEMA
            or not isinstance(value.get("mappings"), list)
        ):
            raise ValueError("Note citation projection payload is unsupported")
        return cls(tuple(NoteCitationAliasV1.from_payload(item) for item in value["mappings"]))


_NOTE_CITATION_ALIAS_PATTERN = re.compile(r"\[(E\d{1,8})\]")


def project_note_citation_text(text: str, projection: NoteCitationProjectionV1) -> str:
    """Replace every resolved dossier-local alias with its stable reader number."""
    aliases_in_order = tuple(
        dict.fromkeys(match.group(1) for match in _NOTE_CITATION_ALIAS_PATTERN.finditer(text))
    )
    mapped_aliases = tuple(item.alias for item in projection.mappings)
    if aliases_in_order != mapped_aliases:
        raise ValueError("Note citation mapping must match aliases in source-text order")
    numbers = {item.alias: item.citation_number for item in projection.mappings}
    return _NOTE_CITATION_ALIAS_PATTERN.sub(lambda match: f"[{numbers[match.group(1)]}]", text)


class AnalystOpinionStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    REJECTED = "rejected"


class OpinionWriterKind(StrEnum):
    """Server-side origin of an opinion-version write (ADR-0011 D4).

    Only ``HUMAN`` and ``SYSTEM`` writers may ever contribute publishable prose
    to a ``bridge_only`` investigation, and only through Bridge provenance.
    ``OPERATOR_TOOL`` and ``BRIDGE_LED`` are refused categorically there.
    """

    HUMAN = "human"
    SYSTEM = "system"
    SYSTEM_FROM_BRIDGE = "system_from_bridge"
    OPERATOR_TOOL = "operator_tool"
    BRIDGE_LED = "bridge_led"


class CitationViolationCode(StrEnum):
    FINDING_NOT_FOUND = "finding_not_found"
    OBSERVATION_NOT_FOUND = "observation_not_found"
    ADVISORY_OBSERVATION_NOT_EVIDENCE = "advisory_observation_not_evidence"
    FACT_WITHOUT_SUPPORTED_FINDING = "fact_without_supported_finding"
    SUPPORTED_FINDING_WITHOUT_OBSERVATION = "supported_finding_without_observation"
    OBSERVATION_NOT_SUPPORTED = "analyst_observation_not_supported"


@dataclass(frozen=True, slots=True)
class OpinionProtocolFieldEvidenceV1:
    """Bounded capture and frame provenance retained for one protocol field."""

    field_id: str
    evidence_refs: tuple[ProtocolEvidenceRefV1, ...]
    truncated: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.field_id, str) or not self.field_id.strip():
            raise ValueError("Protocol field evidence requires a field ID")
        if not isinstance(self.evidence_refs, tuple) or not self.evidence_refs:
            raise ValueError("Protocol field evidence requires at least one reference")
        if len(self.evidence_refs) > 8:
            raise ValueError("Protocol field evidence is limited to eight capture references")
        if any(
            not isinstance(ref, ProtocolEvidenceRefV1) or len(ref.frame_numbers) > 12
            for ref in self.evidence_refs
        ):
            raise ValueError("Protocol field evidence references exceed their bounds")
        if len(self.evidence_refs) != len(set(self.evidence_refs)):
            raise ValueError("Protocol field evidence references must be unique")
        if not isinstance(self.truncated, bool):
            raise ValueError("Protocol field evidence truncation marker is invalid")

    def to_payload(self) -> dict[str, object]:
        return {
            "field_id": self.field_id,
            "evidence_refs": [ref.to_dict() for ref in self.evidence_refs],
            "truncated": self.truncated,
        }


def normalize_opinion_text(block_type: OpinionBlockType, text: str) -> str:
    """Display-only punctuation cleanup; never applied to the persisted, hashed text."""
    if block_type is OpinionBlockType.CLAIM_VERIFICATION:
        text = re.sub(
            r"([.!?])\s*:\s*l'affirmation doit être nuancée\.?",
            r"\1 L'affirmation doit être nuancée.",
            text,
            flags=re.IGNORECASE,
        )
    if block_type is OpinionBlockType.KEY_FINDINGS:

        def normalize_reserves(match: re.Match[str]) -> str:
            parts = [re.sub(r"[.!?;:\s]+$", "", item).strip() for item in match.group(2).split(";")]
            parts = [item for item in parts if item]
            return match.group(1) + "; ".join(parts) + ("." if parts else "")

        text = re.sub(r"(?im)^([ \t]*Réserves[ \t]*:[ \t]*)([^\n]*)", normalize_reserves, text)
    return text


@dataclass(frozen=True, slots=True)
class BridgeDraftReferenceV1:
    invocation_id: str
    text_sha256: str
    source_text_sha256: str | None = None
    source_observation_id: UUID | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.invocation_id, str)
            or not self.invocation_id.strip()
            or len(self.invocation_id) > 128
        ):
            raise ValueError("Bridge draft invocation identity is invalid")
        _validate_sha256(self.text_sha256, "Bridge draft text hash")
        if self.source_text_sha256 is not None:
            _validate_sha256(self.source_text_sha256, "Bridge source text hash")
        if self.source_observation_id is not None and not isinstance(
            self.source_observation_id, UUID
        ):
            raise TypeError("Bridge source observation identity must be a UUID")

    @property
    def original_text_sha256(self) -> str:
        return self.source_text_sha256 or self.text_sha256

    @property
    def final_text_sha256(self) -> str:
        return self.text_sha256

    @property
    def operator_modified(self) -> bool:
        return self.original_text_sha256 != self.final_text_sha256

    def to_payload(self) -> dict[str, str]:
        payload = {"invocation_id": self.invocation_id, "text_sha256": self.text_sha256}
        if self.source_text_sha256 is not None:
            payload["source_text_sha256"] = self.source_text_sha256
        if self.source_observation_id is not None:
            payload["source_observation_id"] = str(self.source_observation_id)
        return payload


@dataclass(frozen=True, slots=True)
class BridgeReviewReferenceV1:
    invocation_id: str
    output_sha256: str
    reviewed_text_sha256: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.invocation_id, str)
            or not self.invocation_id.strip()
            or len(self.invocation_id) > 128
        ):
            raise ValueError("Bridge review invocation identity is invalid")
        _validate_sha256(self.output_sha256, "Bridge review output hash")
        _validate_sha256(self.reviewed_text_sha256, "Bridge reviewed text hash")

    def to_payload(self) -> dict[str, str]:
        return {
            "invocation_id": self.invocation_id,
            "output_sha256": self.output_sha256,
            "reviewed_text_sha256": self.reviewed_text_sha256,
        }


@dataclass(frozen=True, slots=True)
class OpinionBlock:
    block_type: OpinionBlockType
    text: str
    finding_refs: tuple[UUID, ...] = ()
    evidence_refs: tuple[UUID, ...] = ()
    qualification: OpinionClaimQualification = OpinionClaimQualification.FACT
    certainty: float = 0.5
    bridge_authored: bool = False
    bridge_draft_ref: BridgeDraftReferenceV1 | None = None
    bridge_review_ref: BridgeReviewReferenceV1 | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.block_type, OpinionBlockType):
            raise TypeError("block_type must use OpinionBlockType")
        if not isinstance(self.qualification, OpinionClaimQualification):
            raise TypeError("qualification must use OpinionClaimQualification")
        if isinstance(self.certainty, bool) or not 0.0 <= self.certainty <= 1.0:
            raise ValueError("Opinion certainty must be between 0 and 1")
        if not isinstance(self.bridge_authored, bool):
            raise TypeError("Bridge authorship marker must be boolean")
        if self.bridge_draft_ref is not None and not isinstance(
            self.bridge_draft_ref, BridgeDraftReferenceV1
        ):
            raise TypeError("Bridge draft reference is invalid")
        if self.bridge_review_ref is not None and not isinstance(
            self.bridge_review_ref, BridgeReviewReferenceV1
        ):
            raise TypeError("Bridge review reference is invalid")
        if self.bridge_draft_ref is not None:
            expected_text_sha = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
            if self.bridge_draft_ref.text_sha256 != expected_text_sha:
                raise ValueError("Bridge draft reference does not match opinion text")
            object.__setattr__(self, "bridge_authored", True)
        if self.bridge_authored and self.bridge_draft_ref is None:
            raise ValueError("Bridge-authored opinion blocks require a draft reference")
        if self.bridge_review_ref is not None:
            if self.bridge_draft_ref is None:
                raise ValueError("Bridge review reference requires a Bridge draft reference")
            expected_text_sha = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
            if self.bridge_review_ref.reviewed_text_sha256 != expected_text_sha:
                raise ValueError("Bridge review reference does not match reviewed opinion text")
        object.__setattr__(self, "finding_refs", tuple(self.finding_refs))
        object.__setattr__(self, "evidence_refs", tuple(self.evidence_refs))

    @property
    def is_renderable(self) -> bool:
        return bool(self.text.strip())


_OPINION_ANCHOR = re.compile(r"^[a-z][a-z0-9:_-]{0,127}$")
_INVESTIGATION_OPINION_NAMESPACE = UUID("f141ae8e-999c-4a7f-b07d-5ffb0bd7b86d")

MAX_NOTE_CONTENT_BLOCKS = 32
MAX_NOTE_IOC_OBSERVATIONS = 64
# Bound of one excerpt READ (the excerpt endpoint and its picker). It is not a
# constraint on persisted blocks: blocks stored before M24.2 carry no upper bound.
MAX_CANONICAL_CODE_EXCERPT_BYTES = 4 * 1024
_CODE_LANGUAGE = re.compile(r"^[a-z0-9][a-z0-9+.#_-]{0,31}$")


def investigation_opinion_id(investigation_id: UUID) -> UUID:
    """Return the stable opinion identity shared by investigation readers and writers."""
    return uuid5(_INVESTIGATION_OPINION_NAMESPACE, str(investigation_id))


class NoteContentBlockType(StrEnum):
    """The closed union of typed content a Bridge-drafted note may reference."""

    ARTICLE_ELEMENT = "article_element"
    CANONICAL_CODE = "canonical_code"
    IOC_TABLE = "ioc_table"
    PROTOCOL_FIGURE = "protocol_figure"


class NoteArticleElementKind(StrEnum):
    TABLE = "table"
    CHART = "chart"
    FIGURE = "figure"
    DIAGRAM = "diagram"


def note_ioc_table_title(observation_count: int) -> str:
    """The deterministic caption of an IOC table; never human prose."""
    if isinstance(observation_count, bool) or not isinstance(observation_count, int):
        raise ValueError("An IOC table observation count must be an integer")
    if observation_count < 1 or observation_count > MAX_NOTE_IOC_OBSERVATIONS:
        raise ValueError("An IOC table requires between 1 and 64 observations")
    return f"Tableau IOC ({observation_count})"


@dataclass(frozen=True, slots=True)
class ArticleElementNoteBlockV1:
    """Reference to one M23 element already rendered in the pinned article."""

    kind: NoteArticleElementKind
    element_key: str
    element_sha256: str
    anchor: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, NoteArticleElementKind):
            raise TypeError("Note article-element kind is invalid")
        if not isinstance(self.element_key, str) or not self.element_key.strip():
            raise ValueError("Note article-element key must be non-empty text")
        _validate_sha256(self.element_sha256, "element_sha256")
        if not isinstance(self.anchor, str) or _OPINION_ANCHOR.fullmatch(self.anchor) is None:
            raise ValueError("Note article-element anchor is invalid")

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": NoteContentBlockType.ARTICLE_ELEMENT.value,
            "kind": self.kind.value,
            "element_key": self.element_key,
            "element_sha256": self.element_sha256,
            "anchor": self.anchor,
        }


@dataclass(frozen=True, slots=True)
class CanonicalCodeNoteBlockV1:
    """An exact byte range of one canonical observation blob, never supplied text."""

    observation_id: UUID
    blob_sha256: str
    offset: int
    length: int
    excerpt_sha256: str
    language: str

    def __post_init__(self) -> None:
        if not isinstance(self.observation_id, UUID):
            raise ValueError("Note code observation identity must be a UUID")
        _validate_sha256(self.blob_sha256, "blob_sha256")
        if isinstance(self.offset, bool) or not isinstance(self.offset, int) or self.offset < 0:
            raise ValueError("Note code offset must be a non-negative integer")
        if isinstance(self.length, bool) or not isinstance(self.length, int) or self.length < 1:
            raise ValueError("Note code length must be a positive integer")
        _validate_sha256(self.excerpt_sha256, "excerpt_sha256")
        if not isinstance(self.language, str) or _CODE_LANGUAGE.fullmatch(self.language) is None:
            raise ValueError("Note code language must be a short lowercase token")

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": NoteContentBlockType.CANONICAL_CODE.value,
            "observation_id": str(self.observation_id),
            "blob_sha256": self.blob_sha256,
            "offset": self.offset,
            "length": self.length,
            "excerpt_sha256": self.excerpt_sha256,
            "language": self.language,
        }


@dataclass(frozen=True, slots=True)
class IocTableNoteBlockV1:
    """A table whose rows are derived from canonical, non-advisory observations."""

    observation_ids: tuple[UUID, ...]
    title: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "observation_ids", tuple(self.observation_ids))
        if not self.observation_ids:
            raise ValueError("An IOC table requires at least one observation")
        if len(self.observation_ids) > MAX_NOTE_IOC_OBSERVATIONS:
            raise ValueError("An IOC table is limited to 64 observations")
        if any(not isinstance(item, UUID) for item in self.observation_ids):
            raise ValueError("IOC table observation identities must be UUIDs")
        if len(set(self.observation_ids)) != len(self.observation_ids):
            raise ValueError("IOC table observation identities must be unique")
        expected_title = note_ioc_table_title(len(self.observation_ids))
        if self.title != expected_title:
            raise ValueError(f"An IOC table title is deterministic and must be {expected_title!r}")

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": NoteContentBlockType.IOC_TABLE.value,
            "observation_ids": [str(item) for item in self.observation_ids],
            "title": self.title,
        }


@dataclass(frozen=True, slots=True)
class ProtocolFigureNoteBlockV1:
    """Reference to one protocol view carried by the opinion itself."""

    kind: ProtocolDiagramKind
    asset_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ProtocolDiagramKind):
            raise TypeError("Note protocol-figure kind is invalid")
        _validate_sha256(self.asset_sha256, "asset_sha256")

    def to_payload(self) -> dict[str, object]:
        return {
            "block_type": NoteContentBlockType.PROTOCOL_FIGURE.value,
            "kind": self.kind.value,
            "asset_sha256": self.asset_sha256,
        }


NOTE_CONTENT_BLOCK_TYPES: tuple[type, ...] = (
    ArticleElementNoteBlockV1,
    CanonicalCodeNoteBlockV1,
    IocTableNoteBlockV1,
    ProtocolFigureNoteBlockV1,
)

NoteContentBlockV1 = (
    ArticleElementNoteBlockV1
    | CanonicalCodeNoteBlockV1
    | IocTableNoteBlockV1
    | ProtocolFigureNoteBlockV1
)


def note_content_block_from_payload(value: object) -> NoteContentBlockV1:
    """Strictly parse one stored content block; unknown fields are refused."""
    if not isinstance(value, Mapping):
        raise ValueError("A note content block must be an object")
    block_type = value.get("block_type")
    if block_type == NoteContentBlockType.ARTICLE_ELEMENT.value:
        expected = {"block_type", "kind", "element_key", "element_sha256", "anchor"}
        if set(value) != expected:
            raise ValueError("Article-element note block has missing or unknown fields")
        return ArticleElementNoteBlockV1(
            kind=NoteArticleElementKind(_payload_text(value, "kind")),
            element_key=_payload_text(value, "element_key"),
            element_sha256=_payload_text(value, "element_sha256"),
            anchor=_payload_text(value, "anchor"),
        )
    if block_type == NoteContentBlockType.CANONICAL_CODE.value:
        expected = {
            "block_type",
            "observation_id",
            "blob_sha256",
            "offset",
            "length",
            "excerpt_sha256",
            "language",
        }
        if set(value) != expected:
            raise ValueError("Canonical-code note block has missing or unknown fields")
        offset = value["offset"]
        length = value["length"]
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or isinstance(length, bool)
            or not isinstance(length, int)
        ):
            raise ValueError("Canonical-code note block offsets must be integers")
        return CanonicalCodeNoteBlockV1(
            observation_id=UUID(_payload_text(value, "observation_id")),
            blob_sha256=_payload_text(value, "blob_sha256"),
            offset=offset,
            length=length,
            excerpt_sha256=_payload_text(value, "excerpt_sha256"),
            language=_payload_text(value, "language"),
        )
    if block_type == NoteContentBlockType.IOC_TABLE.value:
        expected = {"block_type", "observation_ids", "title"}
        if set(value) != expected:
            raise ValueError("IOC-table note block has missing or unknown fields")
        observation_ids = value["observation_ids"]
        if not isinstance(observation_ids, (list, tuple)):
            raise ValueError("IOC-table note block observation identities must be a list")
        return IocTableNoteBlockV1(
            observation_ids=tuple(UUID(str(item)) for item in observation_ids),
            title=_payload_text(value, "title"),
        )
    if block_type == NoteContentBlockType.PROTOCOL_FIGURE.value:
        expected = {"block_type", "kind", "asset_sha256"}
        if set(value) != expected:
            raise ValueError("Protocol-figure note block has missing or unknown fields")
        return ProtocolFigureNoteBlockV1(
            kind=ProtocolDiagramKind(_payload_text(value, "kind")),
            asset_sha256=_payload_text(value, "asset_sha256"),
        )
    raise ValueError("Note content block type is unsupported")


def note_content_blocks_from_payload(value: object) -> tuple[NoteContentBlockV1, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("Note content blocks must be a list")
    if len(value) > MAX_NOTE_CONTENT_BLOCKS:
        raise ValueError("A note is limited to 32 content blocks")
    return tuple(note_content_block_from_payload(item) for item in value)


def note_content_blocks_to_payload(
    blocks: Iterable[NoteContentBlockV1],
) -> list[dict[str, object]]:
    return [block.to_payload() for block in blocks]


@dataclass(frozen=True, slots=True)
class AnalystObservationV1:
    """An analyst observation projected beside one stable V5 paragraph anchor."""

    id: UUID
    anchor: str
    text: str
    state: AnalystObservationState
    relation: AnalystObservationRelation
    finding_refs: tuple[UUID, ...] = ()
    evidence_refs: tuple[UUID, ...] = ()
    bridge_authored: bool = False
    bridge_block_type: OpinionBlockType | None = None
    bridge_draft_ref: BridgeDraftReferenceV1 | None = None
    bridge_review_ref: BridgeReviewReferenceV1 | None = None
    content_blocks: tuple[NoteContentBlockV1, ...] = ()
    citation_projection: NoteCitationProjectionV1 | None = None
    anchor_review_required: bool = False
    human_edit: HumanNoteEditProvenanceV1 | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, UUID):
            raise ValueError("Analyst observation identity must be a UUID")
        if not isinstance(self.anchor, str) or _OPINION_ANCHOR.fullmatch(self.anchor) is None:
            raise ValueError("Analyst observation anchor is invalid")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("Analyst observation text must be non-empty")
        if not isinstance(self.state, AnalystObservationState):
            raise TypeError("Analyst observation state must use AnalystObservationState")
        if not isinstance(self.relation, AnalystObservationRelation):
            raise TypeError("Analyst observation relation must use AnalystObservationRelation")
        if not isinstance(self.bridge_authored, bool):
            raise TypeError("Bridge authorship marker must be boolean")
        if not isinstance(self.anchor_review_required, bool):
            raise TypeError("Anchor review marker must be boolean")
        if self.bridge_block_type is not None and (
            not isinstance(self.bridge_block_type, OpinionBlockType)
            or self.bridge_block_type
            in {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
        ):
            raise ValueError("Bridge analyst-note target block type is invalid")
        if self.bridge_draft_ref is not None and not isinstance(
            self.bridge_draft_ref, BridgeDraftReferenceV1
        ):
            raise TypeError("Bridge draft reference is invalid")
        if self.bridge_review_ref is not None and not isinstance(
            self.bridge_review_ref, BridgeReviewReferenceV1
        ):
            raise TypeError("Bridge review reference is invalid")
        if self.citation_projection is not None and not isinstance(
            self.citation_projection, NoteCitationProjectionV1
        ):
            raise TypeError("Note citation projection is invalid")
        if self.human_edit is not None and not isinstance(
            self.human_edit, HumanNoteEditProvenanceV1
        ):
            raise TypeError("Human note edit provenance is invalid")
        if self.bridge_draft_ref is not None:
            object.__setattr__(self, "bridge_authored", True)
            expected_text_sha = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
            if self.human_edit is None and self.bridge_draft_ref.text_sha256 != expected_text_sha:
                raise ValueError("Bridge draft reference does not match analyst note")
            if self.human_edit is not None and (
                self.human_edit.edited_text_sha256 != expected_text_sha
                or self.human_edit.bridge_note_text_sha256 != self.bridge_draft_ref.text_sha256
                or self.human_edit.bridge_source_text_sha256
                != self.bridge_draft_ref.original_text_sha256
            ):
                raise ValueError("Human note edit provenance does not match its Bridge origin")
        elif self.human_edit is not None:
            raise ValueError("Human-edited analyst notes require their Bridge draft reference")
        if self.bridge_authored and self.bridge_draft_ref is None:
            raise ValueError("Bridge-authored analyst notes require a draft reference")
        if self.bridge_draft_ref is not None and self.bridge_block_type is None:
            raise ValueError("Bridge-authored analyst notes require a target block type")
        if self.bridge_review_ref is not None:
            if self.bridge_draft_ref is None:
                raise ValueError("Bridge review reference requires a Bridge draft reference")
            expected_text_sha = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
            if self.bridge_review_ref.reviewed_text_sha256 != expected_text_sha:
                raise ValueError("Bridge review reference does not match reviewed analyst note")
        object.__setattr__(self, "finding_refs", tuple(self.finding_refs))
        object.__setattr__(self, "evidence_refs", tuple(self.evidence_refs))
        object.__setattr__(self, "content_blocks", tuple(self.content_blocks))
        if len(self.content_blocks) > MAX_NOTE_CONTENT_BLOCKS:
            raise ValueError("A note is limited to 32 content blocks")
        for block in self.content_blocks:
            if not isinstance(block, NOTE_CONTENT_BLOCK_TYPES):
                raise TypeError("Note content block type is invalid")
            if isinstance(block, ArticleElementNoteBlockV1) and block.anchor != self.anchor:
                raise ValueError("A note article-element block must share the note anchor")
        if any(not isinstance(item, UUID) for item in self.finding_refs + self.evidence_refs):
            raise ValueError("Analyst observation references must be UUIDs")
        if len(set(self.finding_refs)) != len(self.finding_refs) or len(
            set(self.evidence_refs)
        ) != len(self.evidence_refs):
            raise ValueError("Analyst observation references must be unique")
        if self.citation_projection is not None:
            if self.bridge_draft_ref is None or self.bridge_draft_ref.source_text_sha256 is None:
                raise ValueError("A citation-projected note requires its original Bridge text hash")
            if any(
                (
                    item.reference_kind is NoteCitationReferenceKind.FINDING
                    and item.reference_id not in self.finding_refs
                )
                or (
                    item.reference_kind is NoteCitationReferenceKind.OBSERVATION
                    and item.reference_id not in self.evidence_refs
                )
                for item in self.citation_projection.mappings
            ):
                raise ValueError("Note citation mappings must use the note's canonical references")
        if self.state in {
            AnalystObservationState.OBSERVED,
            AnalystObservationState.INFERRED,
        } and not (self.finding_refs or self.evidence_refs):
            raise ValueError("Sourced analyst observations require finding or evidence references")
        if self.state is AnalystObservationState.OBSERVED and not self.evidence_refs:
            raise ValueError("Observed analyst notes require explicit evidence references")

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": str(self.id),
            "anchor": self.anchor,
            "text": self.text,
            "state": self.state.value,
            "relation": self.relation.value,
            "finding_refs": [str(ref) for ref in self.finding_refs],
            "evidence_refs": [str(ref) for ref in self.evidence_refs],
        }
        if self.bridge_authored or self.bridge_review_ref is not None:
            payload["bridge_authored"] = self.bridge_authored
            payload["bridge_block_type"] = (
                self.bridge_block_type.value if self.bridge_block_type is not None else None
            )
            payload["bridge_draft_ref"] = (
                self.bridge_draft_ref.to_payload() if self.bridge_draft_ref is not None else None
            )
            payload["bridge_review_ref"] = (
                self.bridge_review_ref.to_payload() if self.bridge_review_ref is not None else None
            )
        if self.content_blocks:
            payload["content_blocks"] = note_content_blocks_to_payload(self.content_blocks)
        if self.citation_projection is not None:
            payload["citation_projection"] = self.citation_projection.to_payload()
        if self.anchor_review_required:
            payload["anchor_review_required"] = True
        if self.human_edit is not None:
            payload["human_edit"] = self.human_edit.to_payload()
        return payload

    @classmethod
    def from_payload(cls, value: object) -> AnalystObservationV1:
        legacy_expected = {
            "id",
            "anchor",
            "text",
            "state",
            "relation",
            "finding_refs",
            "evidence_refs",
        }
        expected = legacy_expected | {
            "bridge_authored",
            "bridge_block_type",
            "bridge_draft_ref",
            "bridge_review_ref",
        }
        optional_fields = (
            frozenset(),
            frozenset({"content_blocks"}),
            frozenset({"citation_projection"}),
            frozenset({"content_blocks", "citation_projection"}),
            frozenset({"anchor_review_required"}),
            frozenset({"content_blocks", "anchor_review_required"}),
            frozenset({"citation_projection", "anchor_review_required"}),
            frozenset({"content_blocks", "citation_projection", "anchor_review_required"}),
        )
        valid_payload_fields = {
            frozenset(base | optional)
            for base in (legacy_expected, expected)
            for optional in optional_fields
        }
        valid_payload_fields.update(
            frozenset(base | optional | {"human_edit"})
            for base in (legacy_expected, expected)
            for optional in optional_fields
        )
        if not isinstance(value, Mapping) or frozenset(value) not in valid_payload_fields:
            raise ValueError("Analyst observation payload has missing or unknown fields")
        if any(
            not isinstance(value[key], str) for key in ("id", "anchor", "text", "state", "relation")
        ):
            raise ValueError("Analyst observation text fields are invalid")
        finding_refs = value["finding_refs"]
        evidence_refs = value["evidence_refs"]
        if not isinstance(finding_refs, (list, tuple)) or not isinstance(
            evidence_refs, (list, tuple)
        ):
            raise ValueError("Analyst observation references must be lists")
        if any(not isinstance(item, str) for item in (*finding_refs, *evidence_refs)):
            raise ValueError("Analyst observation reference IDs must be strings")
        bridge_authored = value.get("bridge_authored", False)
        anchor_review_required = value.get("anchor_review_required", False)
        if not isinstance(anchor_review_required, bool):
            raise ValueError("Analyst observation anchor review marker is invalid")
        raw_draft_ref = value.get("bridge_draft_ref")
        raw_review_ref = value.get("bridge_review_ref")
        raw_content_blocks = value.get("content_blocks", [])
        return cls(
            id=UUID(value["id"]),
            anchor=value["anchor"],
            text=value["text"],
            state=AnalystObservationState(value["state"]),
            relation=AnalystObservationRelation(value["relation"]),
            finding_refs=tuple(UUID(item) for item in finding_refs),
            evidence_refs=tuple(UUID(item) for item in evidence_refs),
            bridge_authored=bridge_authored,
            bridge_block_type=(
                OpinionBlockType(value["bridge_block_type"])
                if value.get("bridge_block_type") is not None
                else None
            ),
            bridge_draft_ref=_draft_ref_from_payload(raw_draft_ref),
            bridge_review_ref=_review_ref_from_payload(raw_review_ref),
            content_blocks=note_content_blocks_from_payload(raw_content_blocks),
            citation_projection=(
                NoteCitationProjectionV1.from_payload(value["citation_projection"])
                if value.get("citation_projection") is not None
                else None
            ),
            anchor_review_required=anchor_review_required,
            human_edit=(
                HumanNoteEditProvenanceV1.from_payload(value["human_edit"])
                if value.get("human_edit") is not None
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class OpinionProtocolFigureV1:
    """A version-pinned protocol view attached to the exact opinion content."""

    kind: ProtocolDiagramKind
    model_sha256: str
    spec_sha256: str
    asset_id: UUID
    asset_sha256: str
    preview_sha256: str
    pin_sha256: str
    compiler_name: str
    compiler_version: str
    compiler_policy_version: str
    caption: str
    field_evidence: tuple[OpinionProtocolFieldEvidenceV1, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ProtocolDiagramKind):
            raise TypeError("Protocol figure kind must use ProtocolDiagramKind")
        for name in ("model_sha256", "spec_sha256", "asset_sha256", "preview_sha256", "pin_sha256"):
            _validate_sha256(getattr(self, name), name)
        if not isinstance(self.asset_id, UUID):
            raise ValueError("Protocol figure asset identity must be a UUID")
        for name in ("compiler_name", "compiler_version", "compiler_policy_version", "caption"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Protocol figure {name} must be non-empty text")
        if not isinstance(self.field_evidence, tuple) or any(
            not isinstance(item, OpinionProtocolFieldEvidenceV1) for item in self.field_evidence
        ):
            raise ValueError("Protocol figure field evidence metadata is invalid")
        if len({item.field_id for item in self.field_evidence}) != len(self.field_evidence):
            raise ValueError("Protocol figure field evidence IDs must be unique")

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "kind": self.kind.value,
            "model_sha256": self.model_sha256,
            "spec_sha256": self.spec_sha256,
            "asset_id": str(self.asset_id),
            "asset_sha256": self.asset_sha256,
            "preview_sha256": self.preview_sha256,
            "pin_sha256": self.pin_sha256,
            "compiler_name": self.compiler_name,
            "compiler_version": self.compiler_version,
            "compiler_policy_version": self.compiler_policy_version,
            "caption": self.caption,
        }
        if self.field_evidence:
            payload["field_evidence"] = [item.to_payload() for item in self.field_evidence]
        return payload

    @classmethod
    def from_payload(cls, value: object) -> OpinionProtocolFigureV1:
        expected = {
            "kind",
            "model_sha256",
            "spec_sha256",
            "asset_id",
            "asset_sha256",
            "preview_sha256",
            "pin_sha256",
            "compiler_name",
            "compiler_version",
            "compiler_policy_version",
            "caption",
        }
        if not isinstance(value, Mapping) or frozenset(value) not in {
            frozenset(expected),
            frozenset(expected | {"field_evidence"}),
        }:
            raise ValueError("Protocol figure payload has missing or unknown fields")
        field_evidence_payload = value.get("field_evidence", [])
        if not isinstance(field_evidence_payload, (list, tuple)):
            raise ValueError("Protocol figure field evidence metadata must be a list")
        return cls(
            kind=ProtocolDiagramKind(_payload_text(value, "kind")),
            model_sha256=_payload_text(value, "model_sha256"),
            spec_sha256=_payload_text(value, "spec_sha256"),
            asset_id=UUID(_payload_text(value, "asset_id")),
            asset_sha256=_payload_text(value, "asset_sha256"),
            preview_sha256=_payload_text(value, "preview_sha256"),
            pin_sha256=_payload_text(value, "pin_sha256"),
            compiler_name=_payload_text(value, "compiler_name"),
            compiler_version=_payload_text(value, "compiler_version"),
            compiler_policy_version=_payload_text(value, "compiler_policy_version"),
            caption=_payload_text(value, "caption"),
            field_evidence=tuple(
                _protocol_field_evidence_from_payload(item) for item in field_evidence_payload
            ),
        )


@dataclass(frozen=True, slots=True)
class OpinionOperatorFigureV1:
    """A human supplied, explicitly non-probative screenshot attached to an opinion."""

    screenshot_id: UUID
    asset_id: UUID
    path: str
    sha256: str
    mime_type: str
    byte_size: int
    caption: str
    author_id: str
    uploaded_at: datetime
    provenance: str = "screenshot fourni par l’opérateur"
    probative: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.screenshot_id, UUID) or not isinstance(self.asset_id, UUID):
            raise TypeError("Operator figure identities must be UUID values")
        _validate_sha256(self.sha256, "operator figure sha256")
        extensions = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
        extension = extensions.get(self.mime_type)
        if extension is None or self.path != f"images/{self.sha256}.{extension}":
            raise ValueError("Operator figure must reference a supported workspace image")
        if type(self.byte_size) is not int or not 1 <= self.byte_size <= 5 * 1024 * 1024:
            raise ValueError("Operator figure byte size is invalid")
        if not isinstance(self.caption, str) or not self.caption.strip() or len(self.caption) > 500:
            raise ValueError("Operator figure caption must contain 1 to 500 characters")
        if (
            not isinstance(self.author_id, str)
            or not self.author_id.strip()
            or self.author_id.strip().casefold().startswith(("system:", "agent:", "bridge:"))
        ):
            raise ValueError("Operator figure author must be human")
        if (
            not isinstance(self.uploaded_at, datetime)
            or self.uploaded_at.tzinfo is None
            or self.uploaded_at.utcoffset() is None
        ):
            raise ValueError("Operator figure timestamp must be timezone-aware")
        if self.provenance != "screenshot fourni par l’opérateur" or self.probative is not False:
            raise ValueError("Operator figures must retain non-probative operator provenance")

    @classmethod
    def from_screenshot(
        cls, screenshot: WorkspaceScreenshot, caption: str
    ) -> OpinionOperatorFigureV1:
        return cls(
            screenshot_id=screenshot.id,
            asset_id=screenshot.asset_id,
            path=screenshot.path,
            sha256=screenshot.sha256,
            mime_type=screenshot.mime_type,
            byte_size=screenshot.byte_size,
            caption=caption,
            author_id=screenshot.author_id,
            uploaded_at=screenshot.uploaded_at,
        )

    def to_payload(self) -> dict[str, object]:
        return {
            "screenshot_id": str(self.screenshot_id),
            "asset_id": str(self.asset_id),
            "path": self.path,
            "sha256": self.sha256,
            "mime_type": self.mime_type,
            "byte_size": self.byte_size,
            "caption": self.caption,
            "author_id": self.author_id,
            "uploaded_at": self.uploaded_at.isoformat(),
            "provenance": self.provenance,
            "probative": self.probative,
        }

    @classmethod
    def from_payload(cls, value: object) -> OpinionOperatorFigureV1:
        expected = {
            "screenshot_id", "asset_id", "path", "sha256", "mime_type", "byte_size",
            "caption", "author_id", "uploaded_at", "provenance", "probative",
        }
        if not isinstance(value, Mapping) or frozenset(value) != frozenset(expected):
            raise ValueError("Operator figure payload has missing or unknown fields")
        byte_size = value.get("byte_size")
        probative = value.get("probative")
        if type(byte_size) is not int or type(probative) is not bool:
            raise ValueError("Operator figure payload types are invalid")
        return cls(
            screenshot_id=UUID(_payload_text(value, "screenshot_id")),
            asset_id=UUID(_payload_text(value, "asset_id")),
            path=_payload_text(value, "path"),
            sha256=_payload_text(value, "sha256"),
            mime_type=_payload_text(value, "mime_type"),
            byte_size=byte_size,
            caption=_payload_text(value, "caption"),
            author_id=_payload_text(value, "author_id"),
            uploaded_at=datetime.fromisoformat(_payload_text(value, "uploaded_at")),
            provenance=_payload_text(value, "provenance"),
            probative=probative,
        )


@dataclass(frozen=True, slots=True)
class CitationViolation:
    code: CitationViolationCode
    block_type: OpinionBlockType
    reference_id: UUID | None = None
    message: str = ""


def verify_citation_references(
    *,
    block_type: OpinionBlockType,
    finding_refs: Iterable[UUID],
    observation_refs: Iterable[UUID],
    findings: Iterable[InvestigationFinding],
    observations: Iterable[EvidenceObservation],
    analyst_observation: bool = False,
) -> tuple[CitationViolation, ...]:
    """Apply the canonical lookup and advisory-evidence rules to references.

    Proposal review uses this same check to explain inline aliases before the
    full opinion is accepted. Strong factual-block rules remain in
    :func:`verify_opinion_citations`.
    """
    finding_by_id = {finding.id: finding for finding in findings}
    observation_by_id = {observation.id: observation for observation in observations}
    violations: list[CitationViolation] = []
    for finding_ref in finding_refs:
        if finding_ref not in finding_by_id:
            violations.append(
                CitationViolation(
                    CitationViolationCode.FINDING_NOT_FOUND,
                    block_type,
                    finding_ref,
                    (
                        "The cited analyst-observation finding does not exist."
                        if analyst_observation
                        else "The cited finding does not exist."
                    ),
                )
            )
    for evidence_ref in observation_refs:
        observation = observation_by_id.get(evidence_ref)
        if observation is not None and is_advisory_observation(observation):
            violations.append(
                CitationViolation(
                    CitationViolationCode.ADVISORY_OBSERVATION_NOT_EVIDENCE,
                    block_type,
                    evidence_ref,
                    (
                        "Bridge advisory material cannot be cited as analyst-observation evidence."
                        if analyst_observation
                        else "Bridge advisory material cannot be cited as evidence."
                    ),
                )
            )
        elif observation is None:
            violations.append(
                CitationViolation(
                    CitationViolationCode.OBSERVATION_NOT_FOUND,
                    block_type,
                    evidence_ref,
                    (
                        "The cited analyst-observation evidence does not exist."
                        if analyst_observation
                        else "The cited observation does not exist."
                    ),
                )
            )
    return tuple(violations)


def verify_analyst_observation_citations(
    *,
    investigation_id: UUID,
    note_id: UUID,
    state: AnalystObservationState,
    finding_refs: Iterable[UUID],
    observation_refs: Iterable[UUID],
    findings: Iterable[InvestigationFinding],
    observations: Iterable[EvidenceObservation],
) -> tuple[CitationViolation, ...]:
    """Validate a note's canonical references and its claim of being observed.

    A direct non-advisory observation can support an analyst observation on its
    own. A note may also be supported by a finding only when that finding is
    supported and all of its observations remain canonical. This does not
    qualify Bridge prose as evidence; it only validates the references stored
    beside the analyst note.
    """
    finding_items = tuple(
        finding for finding in findings if finding.investigation_id == investigation_id
    )
    observation_items = tuple(
        observation
        for observation in observations
        if observation.investigation_id == investigation_id
    )
    finding_references = tuple(finding_refs)
    observation_references = tuple(observation_refs)
    violations = list(
        verify_citation_references(
            block_type=OpinionBlockType.KEY_FINDINGS,
            finding_refs=finding_references,
            observation_refs=observation_references,
            findings=finding_items,
            observations=observation_items,
            analyst_observation=True,
        )
    )
    finding_by_id = {finding.id: finding for finding in finding_items}
    observation_by_id = {observation.id: observation for observation in observation_items}
    canonical_observation_ids = {
        observation.id
        for observation in observation_items
        if not is_advisory_observation(observation)
    }
    supported_finding = any(
        (finding := finding_by_id.get(reference)) is not None
        and finding.assessment is FindingAssessment.SUPPORTED
        and finding.observation_refs
        and all(ref in canonical_observation_ids for ref in finding.observation_refs)
        for reference in finding_references
    )
    directly_observed = any(
        reference in canonical_observation_ids and reference in observation_by_id
        for reference in observation_references
    )
    if (
        state is AnalystObservationState.OBSERVED
        and not supported_finding
        and not directly_observed
    ):
        violations.append(
            CitationViolation(
                CitationViolationCode.OBSERVATION_NOT_SUPPORTED,
                OpinionBlockType.KEY_FINDINGS,
                note_id,
                "An observed analyst note requires a canonical observation or a supported "
                "finding backed by observations.",
            )
        )
    return tuple(violations)


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalystOpinionV1:
    investigation_id: UUID
    synthesis_artifact_id: UUID
    synthesis_sha256: str
    base_publication_artifact_id: UUID
    base_publication_sha256: str
    blocks: tuple[OpinionBlock, ...]
    author_id: str
    status: AnalystOpinionStatus = AnalystOpinionStatus.DRAFT
    unresolved_points: tuple[str, ...] = ()
    protocol_figures: tuple[OpinionProtocolFigureV1, ...] = ()
    operator_figures: tuple[OpinionOperatorFigureV1, ...] = ()
    reviewer_id: str | None = None
    id: UUID = field(default_factory=uuid4)
    version: int = 1
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    content_sha256: str = ""
    bridge_drafting_gap_acknowledged: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.status, AnalystOpinionStatus):
            raise TypeError("status must use AnalystOpinionStatus")
        _validate_sha256(self.synthesis_sha256, "synthesis_sha256")
        _validate_sha256(self.base_publication_sha256, "base_publication_sha256")
        if self.version < 1:
            raise ValueError("version must be >= 1")
        if not self.author_id.strip():
            raise ValueError("Opinion author identity must not be empty")
        if (
            self.status in (AnalystOpinionStatus.APPROVED, AnalystOpinionStatus.REJECTED)
            and not (self.reviewer_id or "").strip()
        ):
            raise ValueError("Reviewed opinions require a reviewer identity")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        if not isinstance(self.bridge_drafting_gap_acknowledged, bool):
            raise TypeError("Bridge drafting gap acknowledgement must be boolean")
        object.__setattr__(self, "blocks", tuple(self.blocks))
        object.__setattr__(self, "unresolved_points", tuple(self.unresolved_points))
        object.__setattr__(self, "protocol_figures", tuple(self.protocol_figures))
        if any(not isinstance(item, OpinionProtocolFigureV1) for item in self.protocol_figures):
            raise TypeError("Opinion protocol figures must contain OpinionProtocolFigureV1 values")
        figure_kinds = tuple(item.kind for item in self.protocol_figures)
        if figure_kinds and set(figure_kinds) != set(ProtocolDiagramKind):
            raise ValueError("An opinion must attach all three protocol views together")
        if len(figure_kinds) != len(set(figure_kinds)):
            raise ValueError("An opinion must not repeat a protocol figure kind")
        object.__setattr__(self, "operator_figures", tuple(self.operator_figures))
        if any(not isinstance(item, OpinionOperatorFigureV1) for item in self.operator_figures):
            raise TypeError("Opinion operator figures must contain OpinionOperatorFigureV1 values")
        if len(self.operator_figures) > 20:
            raise ValueError("An opinion may attach at most 20 operator screenshots")
        if len({item.screenshot_id for item in self.operator_figures}) != len(
            self.operator_figures
        ):
            raise ValueError("An opinion must not repeat an operator screenshot")
        notes = self.observations
        materials = self.implant_materials
        _ = self.implant_materials_section
        if len(
            {
                (item.type, item.value, item.sample_sha256, item.sample_location)
                for item in materials
            }
        ) != len(materials):
            raise ValueError("Implant material editorial items must be unique")
        hydrated_blocks = _hydrate_bridge_block_refs(self.blocks)
        if hydrated_blocks != self.blocks:
            object.__setattr__(self, "blocks", hydrated_blocks)
        if any(
            block.bridge_draft_ref is not None or block.bridge_review_ref is not None
            for block in self.blocks
            if block.block_type
            not in {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
        ):
            object.__setattr__(
                self,
                "blocks",
                opinion_blocks_with_observations(self.blocks, notes),
            )
        block_types = tuple(block.block_type for block in self.blocks)
        if len(block_types) != len(set(block_types)):
            raise ValueError("An opinion may contain each block type only once")
        expected = hashlib.sha256(canonical_json_bytes(self.content_payload())).hexdigest()
        if self.content_sha256 and self.content_sha256 != expected:
            raise ValueError("content_sha256 does not match canonical opinion content")
        object.__setattr__(self, "content_sha256", expected)

    @property
    def renderable_blocks(self) -> tuple[OpinionBlock, ...]:
        return tuple(
            block
            for block in self.blocks
            if block.is_renderable
            and block.block_type
            not in {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
        )

    @property
    def implant_materials(self) -> tuple[ImplantMaterialEditorialV1, ...]:
        payload = self._implant_material_payload()
        if payload is None:
            return ()
        result = tuple(ImplantMaterialEditorialV1.from_payload(item) for item in payload["items"])
        if not result or len(result) > 100:
            raise ValueError("An opinion must contain between 1 and 100 implant-material items")
        return result

    @property
    def implant_materials_section(self) -> OpinionBlock | None:
        """Return the editorial text and its Bridge refs beside typed material values."""
        payload = self._implant_material_payload()
        if payload is None:
            return None
        text = payload.get("editorial_text")
        draft_payload = payload.get("bridge_draft_ref")
        review_payload = payload.get("bridge_review_ref")
        bridge_authored = payload.get("bridge_authored", False)
        if not isinstance(bridge_authored, bool):
            raise ValueError("Opinion implant-material authorship marker is invalid")
        if text is None:
            if bridge_authored or draft_payload is not None or review_payload is not None:
                raise ValueError("Implant-material Bridge references require editorial text")
            return None
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Opinion implant-material editorial text is invalid")
        draft_ref = _draft_ref_from_payload(draft_payload)
        review_ref = _review_ref_from_payload(review_payload)
        return OpinionBlock(
            block_type=OpinionBlockType.IMPLANT_MATERIALS,
            text=text,
            bridge_authored=bridge_authored,
            bridge_draft_ref=draft_ref,
            bridge_review_ref=review_ref,
        )

    def _implant_material_payload(self) -> dict[str, Any] | None:
        payload_blocks = [
            block for block in self.blocks if block.block_type is OpinionBlockType.IMPLANT_MATERIALS
        ]
        if not payload_blocks:
            return None
        if len(payload_blocks) != 1:
            raise ValueError("Opinion must contain one implant-material projection block")
        try:
            payload = json.loads(payload_blocks[0].text)
        except json.JSONDecodeError as exc:
            raise ValueError("Opinion implant-material projection is invalid JSON") from exc
        optional = {
            "editorial_text",
            "bridge_authored",
            "bridge_draft_ref",
            "bridge_review_ref",
        }
        if (
            not isinstance(payload, dict)
            or not {"schema", "items"}.issubset(payload)
            or set(payload) - ({"schema", "items"} | optional)
            or payload["schema"] != "implant-materials.v1"
            or not isinstance(payload["items"], list)
        ):
            raise ValueError("Opinion implant-material projection is unsupported")
        return payload

    @property
    def observations(self) -> tuple[AnalystObservationV1, ...]:
        payload_blocks = [
            block
            for block in self.blocks
            if block.block_type is OpinionBlockType.ANALYST_OBSERVATIONS
        ]
        if not payload_blocks:
            return ()
        if len(payload_blocks) != 1:
            raise ValueError("Opinion must contain one analyst-observation projection block")
        try:
            payload = json.loads(payload_blocks[0].text)
        except json.JSONDecodeError as exc:
            raise ValueError("Opinion analyst-observation projection is invalid JSON") from exc
        if (
            not isinstance(payload, dict)
            or set(payload)
            not in (
                {"schema", "items"},
                {"schema", "items", "bridge_block_refs"},
            )
            or payload["schema"]
            not in {
                "analyst-observations.v1",
                "analyst-observations.v2",
                "analyst-observations.v3",
                "analyst-observations.v4",
                "analyst-observations.v5",
            }
            or not isinstance(payload["items"], list)
        ):
            raise ValueError("Opinion analyst-observation projection is unsupported")
        schema = payload["schema"]
        raw_items = payload["items"]
        if schema == "analyst-observations.v1":
            if any(isinstance(item, Mapping) and "content_blocks" in item for item in raw_items):
                raise ValueError("A v1 analyst-observation projection cannot carry content blocks")
        elif schema == "analyst-observations.v2" and any(
            not isinstance(item, Mapping) or "content_blocks" not in item for item in raw_items
        ):
            raise ValueError("A v2 analyst-observation projection requires note content blocks")
        elif schema == "analyst-observations.v3" and any(
            not isinstance(item, Mapping)
            or "content_blocks" not in item
            or "citation_projection" not in item
            for item in raw_items
        ):
            raise ValueError(
                "A v3 analyst-observation projection requires content and citation blocks"
            )
        elif schema == "analyst-observations.v4" and any(
            not isinstance(item, Mapping)
            or "content_blocks" not in item
            or "citation_projection" not in item
            or "anchor_review_required" not in item
            for item in raw_items
        ):
            raise ValueError(
                "A v4 analyst-observation projection requires content, citation, and review fields"
            )
        elif schema == "analyst-observations.v5" and any(
            not isinstance(item, Mapping)
            or "content_blocks" not in item
            or "citation_projection" not in item
            or "anchor_review_required" not in item
            or "human_edit" not in item
            for item in raw_items
        ):
            raise ValueError(
                "A v5 analyst-observation projection requires content, citation, review, "
                "and human-edit provenance fields"
            )
        result = tuple(AnalystObservationV1.from_payload(item) for item in raw_items)
        if len({item.id for item in result}) != len(result):
            raise ValueError("Opinion analyst-observation identities must be unique")
        if not result and not payload.get("bridge_block_refs"):
            raise ValueError("Opinion analyst-observation projection must contain data")
        if len(result) > 100:
            raise ValueError("An opinion is limited to 100 analyst observations")
        return result

    def content_payload(self) -> dict[str, object]:
        """Return the stable JSON projection whose bytes are covered by content_sha256."""
        block_payloads: list[dict[str, object]] = []
        for block in self.blocks:
            block_payload: dict[str, object] = {
                "type": block.block_type.value,
                "text": block.text,
                "finding_refs": [str(ref) for ref in block.finding_refs],
                "evidence_refs": [str(ref) for ref in block.evidence_refs],
                "qualification": block.qualification.value,
                "certainty": block.certainty,
            }
            block_payloads.append(block_payload)
        payload: dict[str, object] = {
            "schema": "analyst-opinion.v1",
            "id": str(self.id),
            "version": self.version,
            "investigation_id": str(self.investigation_id),
            "synthesis_artifact_id": str(self.synthesis_artifact_id),
            "synthesis_sha256": self.synthesis_sha256,
            "base_publication_artifact_id": str(self.base_publication_artifact_id),
            "base_publication_sha256": self.base_publication_sha256,
            "blocks": block_payloads,
            "unresolved_points": list(self.unresolved_points),
            "author_id": self.author_id,
            "reviewer_id": self.reviewer_id,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
        }
        if self.protocol_figures:
            payload["protocol_figures"] = [item.to_payload() for item in self.protocol_figures]
        if self.operator_figures:
            payload["operator_figures"] = [item.to_payload() for item in self.operator_figures]
        if self.bridge_drafting_gap_acknowledged:
            payload["bridge_drafting_gap_acknowledged"] = True
        return payload

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.content_payload())

    def to_payload(self) -> dict[str, object]:
        return {**self.content_payload(), "content_sha256": self.content_sha256}


def validate_analyst_opinion_rebase(previous: AnalystOpinionV1, rebased: AnalystOpinionV1) -> None:
    """Require a rebase version to change only its publication identity/review state."""
    if (
        previous.id != rebased.id
        or previous.investigation_id != rebased.investigation_id
        or previous.synthesis_artifact_id != rebased.synthesis_artifact_id
        or previous.synthesis_sha256 != rebased.synthesis_sha256
    ):
        raise ValueError(
            "Opinion rebase must retain opinion, investigation, and synthesis identity"
        )
    if previous.base_publication_artifact_id == rebased.base_publication_artifact_id:
        raise ValueError("Opinion rebase requires a new base publication artifact")
    previous_notes = previous.observations
    rebased_notes = rebased.observations
    if tuple(note.id for note in previous_notes) != tuple(note.id for note in rebased_notes):
        raise ValueError("Opinion rebase must preserve analyst note identities")
    previous_notes_without_review = tuple(
        replace(note, anchor_review_required=False) for note in previous_notes
    )
    rebased_notes_without_review = tuple(
        replace(note, anchor_review_required=False) for note in rebased_notes
    )
    previous_blocks_without_review = opinion_blocks_with_observations(
        previous.blocks, previous_notes_without_review
    )
    rebased_blocks_without_review = opinion_blocks_with_observations(
        rebased.blocks, rebased_notes_without_review
    )
    if (
        rebased.status is not AnalystOpinionStatus.DRAFT
        or rebased.reviewer_id is not None
        or previous_blocks_without_review != rebased_blocks_without_review
        or any(
            before.anchor_review_required and not after.anchor_review_required
            for before, after in zip(previous_notes, rebased_notes, strict=True)
        )
        or previous.unresolved_points != rebased.unresolved_points
        or previous.protocol_figures != rebased.protocol_figures
        or previous.operator_figures != rebased.operator_figures
        or previous.bridge_drafting_gap_acknowledged != rebased.bridge_drafting_gap_acknowledged
    ):
        raise ValueError("Opinion rebase must preserve content and reset review state")


def _validate_sha256(value: str, name: str) -> None:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError(f"{name} must be lowercase SHA-256")


def _draft_ref_from_payload(value: object) -> BridgeDraftReferenceV1 | None:
    if value is None:
        return None
    expected_fields = {"invocation_id", "text_sha256"}
    optional_fields = {"source_text_sha256", "source_observation_id"}
    if (
        not isinstance(value, Mapping)
        or not expected_fields.issubset(value)
        or set(value) - (expected_fields | optional_fields)
    ):
        raise ValueError("Bridge draft reference has missing or unknown fields")
    if (
        not isinstance(value["invocation_id"], str)
        or not isinstance(value["text_sha256"], str)
        or ("source_text_sha256" in value and not isinstance(value["source_text_sha256"], str))
        or (
            "source_observation_id" in value and not isinstance(value["source_observation_id"], str)
        )
    ):
        raise ValueError("Bridge draft reference values are invalid")
    try:
        observation_id = (
            UUID(value["source_observation_id"]) if "source_observation_id" in value else None
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("Bridge source observation identity is invalid") from exc
    return BridgeDraftReferenceV1(
        value["invocation_id"],
        value["text_sha256"],
        value.get("source_text_sha256"),
        observation_id,
    )


_OPINION_INTERNAL_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SUPPORTED", re.compile(r"\bSUPPORTED\b")),
    ("PARTIAL", re.compile(r"\bPARTIAL\b")),
    ("bridge_authored", re.compile(r"\bbridge_authored\b", re.IGNORECASE)),
    ("observation_ref", re.compile(r"\bobservation_refs?\b", re.IGNORECASE)),
    (
        "provenance_identifier",
        re.compile(
            r"\b(?:finding_refs?|evidence_refs?|bridge_invocation_id|invocation_id|"
            r"bridge_invocation_id_kind|invocation_id_kind|consultation_type|input_refs|"
            r"evidence_observation_id|source_observation_id|opinion_id|content_sha256|"
            r"opinion_version|synthesis_artifact_id|synthesis_sha256|reviewer_id|author_id|"
            r"bridge_drafting_gap_acknowledged|publication_artifact_id|base_publication_sha256|"
            r"source_sha256|source_text_sha256|original_text_sha256|"
            r"final_text_sha256|text_sha256|output_sha256|"
            r"reviewed_text_sha256|bridge_draft_ref|bridge_review_ref|operator_modified|"
            r"schema_version)\b",
            re.IGNORECASE,
        ),
    ),
    ("confidence=", re.compile(r"\bconfidence\s*=", re.IGNORECASE)),
    (
        "workflow_status",
        re.compile(
            r"(?:\b(?:advisor_)?status\s*[:=]\s*"
            r"(?:draft|approved|rejected|partial|succeeded|failed|pending)\b|"
            r"\busable\s*[:=]\s*(?:true|false)\b)",
            re.IGNORECASE,
        ),
    ),
)
_OPINION_ANNEX_REFERENCE = re.compile(r"\b(?i:annexe)\s+([A-Z]|\d{1,3}(?:-[A-Z])?)\b")


def opinion_internal_text_markers(opinion: AnalystOpinionV1) -> tuple[dict[str, str], ...]:
    """Find workflow and provenance tokens that must stay out of reader-facing prose."""
    sections: list[tuple[str, str]] = [
        (f"blocks.{index}", block.text) for index, block in enumerate(opinion.renderable_blocks)
    ]
    sections.extend((f"observations.{item.anchor}", item.text) for item in opinion.observations)
    if (materials := opinion.implant_materials_section) is not None:
        sections.append(("implant_materials", materials.text))
    sections.extend(
        (f"unresolved_points.{index}", text) for index, text in enumerate(opinion.unresolved_points)
    )
    sections.extend(
        (f"protocol_figures.{figure.kind.value}.caption", figure.caption)
        for figure in opinion.protocol_figures
    )
    sections.extend(
        (f"implant_materials.{index}.{field_name}", text)
        for index, material in enumerate(opinion.implant_materials)
        for field_name, text in (
            ("value", material.value),
            ("role", material.role),
            ("sample_location", material.sample_location),
        )
    )

    violations: list[dict[str, str]] = []
    for section, text in sections:
        for marker, pattern in _OPINION_INTERNAL_TEXT_PATTERNS:
            if pattern.search(text):
                violations.append({"section": section, "marker": marker})
    return tuple(violations)


def missing_opinion_annex_references(
    opinion: AnalystOpinionV1,
    available_annex_ids: Iterable[str] = (),
) -> tuple[str, ...]:
    """Return named annexes referenced by prose but absent from the supplied annex inventory."""
    available = {item.strip().upper() for item in available_annex_ids if item.strip()}
    text_sections = [block.text for block in opinion.renderable_blocks]
    text_sections.extend(item.text for item in opinion.observations)
    text_sections.extend(opinion.unresolved_points)
    text_sections.extend(figure.caption for figure in opinion.protocol_figures)
    if (materials := opinion.implant_materials_section) is not None:
        text_sections.append(materials.text)
    text_sections.extend(
        text
        for material in opinion.implant_materials
        for text in (material.value, material.role, material.sample_location)
    )
    referenced = {
        match.group(1).upper()
        for text in text_sections
        for match in _OPINION_ANNEX_REFERENCE.finditer(text)
    }
    return tuple(sorted(referenced - available))


def opinion_bridge_drafting_summary(opinion: AnalystOpinionV1) -> OpinionBridgeDraftingSummary:
    """Summarize completed Bridge linkage without inferring permission or availability."""
    sections: list[tuple[str, bool]] = [
        (block.block_type.value, block.bridge_authored and block.bridge_draft_ref is not None)
        for block in opinion.renderable_blocks
    ]
    sections.extend(
        (
            f"analyst_observation:{item.anchor}",
            item.bridge_authored and item.bridge_draft_ref is not None,
        )
        for item in opinion.observations
    )
    if (materials := opinion.implant_materials_section) is not None:
        sections.append(
            (
                OpinionBlockType.IMPLANT_MATERIALS.value,
                materials.bridge_authored and materials.bridge_draft_ref is not None,
            )
        )

    linked_count = sum(1 for _, linked in sections if linked)
    if sections and linked_count == len(sections):
        status = "complete"
        warnings: list[str] = []
    elif linked_count:
        status = "partial"
        warnings = [
            "Certaines sections analytiques n'ont pas de référence à une consultation "
            "Bridge de rédaction."
        ]
    else:
        status = "incomplete"
        warnings = [
            "Aucune section n'est liée à une consultation Bridge draft_text aboutie; "
            "cet avis n'est pas indiqué comme rédigé avec Bridge."
        ]
    return {
        "status": status,
        "section_count": len(sections),
        "bridge_authored_section_count": linked_count,
        "unlinked_sections": [name for name, linked in sections if not linked],
        "requires_acknowledgement": status != "complete",
        "acknowledged": opinion.bridge_drafting_gap_acknowledged,
        "resume_available": (status != "complete" and opinion.status is AnalystOpinionStatus.DRAFT),
        "diagnosis": (
            "no_completed_draft_text_reference"
            if status == "incomplete"
            else "some_sections_have_no_completed_draft_text_reference"
            if status == "partial"
            else None
        ),
        "warnings": warnings,
    }


def _review_ref_from_payload(value: object) -> BridgeReviewReferenceV1 | None:
    if value is None:
        return None
    expected = {"invocation_id", "output_sha256", "reviewed_text_sha256"}
    if not isinstance(value, Mapping) or set(value) != expected:
        raise ValueError("Bridge review reference has missing or unknown fields")
    if any(not isinstance(value[key], str) for key in expected):
        raise ValueError("Bridge review reference values are invalid")
    return BridgeReviewReferenceV1(
        invocation_id=value["invocation_id"],
        output_sha256=value["output_sha256"],
        reviewed_text_sha256=value["reviewed_text_sha256"],
    )


def opinion_blocks_with_observations(
    blocks: Iterable[OpinionBlock], observations: Iterable[AnalystObservationV1]
) -> tuple[OpinionBlock, ...]:
    """Persist the versioned note projection inside the existing immutable opinion payload."""
    block_items = tuple(blocks)
    ordinary_blocks = tuple(
        block
        for block in block_items
        if block.block_type
        not in {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
    )
    material_blocks = tuple(
        block for block in block_items if block.block_type is OpinionBlockType.IMPLANT_MATERIALS
    )
    notes = tuple(observations)
    bridge_refs = _bridge_block_refs(ordinary_blocks)
    if not notes and not bridge_refs:
        return (*ordinary_blocks, *material_blocks)
    carries_blocks = any(note.content_blocks for note in notes)
    carries_citations = any(note.citation_projection is not None for note in notes)
    carries_review_markers = any(note.anchor_review_required for note in notes)
    carries_human_edits = any(note.human_edit is not None for note in notes)
    item_payloads = [item.to_payload() for item in notes]
    if carries_blocks or carries_citations or carries_review_markers or carries_human_edits:
        # Schema v2 carries ``content_blocks`` on every note, including the
        # empty list, so a v2 reader never has to guess. Schema v3 adds the
        # versioned citation projection; v4 adds the persistent anchor review
        # marker. Older opinions keep their historical schema and hashes.
        for item_payload in item_payloads:
            item_payload.setdefault("content_blocks", [])
    if carries_citations or carries_review_markers or carries_human_edits:
        for item_payload in item_payloads:
            item_payload.setdefault("citation_projection", None)
    if carries_review_markers or carries_human_edits:
        for item_payload in item_payloads:
            item_payload.setdefault("anchor_review_required", False)
    if carries_human_edits:
        for item_payload in item_payloads:
            item_payload.setdefault("human_edit", None)
    payload = {
        "schema": (
            "analyst-observations.v5"
            if carries_human_edits
            else "analyst-observations.v4"
            if carries_review_markers
            else "analyst-observations.v3"
            if carries_citations
            else "analyst-observations.v2"
            if carries_blocks
            else "analyst-observations.v1"
        ),
        "items": item_payloads,
    }
    if bridge_refs:
        payload["bridge_block_refs"] = bridge_refs
    projection = OpinionBlock(
        block_type=OpinionBlockType.ANALYST_OBSERVATIONS,
        text=canonical_json_bytes(payload).decode("utf-8"),
        finding_refs=(),
        evidence_refs=(),
        qualification=OpinionClaimQualification.HYPOTHESIS,
        certainty=0.0,
    )
    return (*ordinary_blocks, *material_blocks, projection)


def opinion_blocks_with_implant_materials(
    blocks: Iterable[OpinionBlock],
    materials: Iterable[ImplantMaterialEditorialV1],
    *,
    section: OpinionBlock | None = None,
) -> tuple[OpinionBlock, ...]:
    """Persist typed sample material as a distinct, hash-covered opinion element."""
    block_items = tuple(blocks)
    ordinary_blocks = tuple(
        block
        for block in block_items
        if block.block_type
        not in {OpinionBlockType.ANALYST_OBSERVATIONS, OpinionBlockType.IMPLANT_MATERIALS}
    )
    observation_blocks = tuple(
        block for block in block_items if block.block_type is OpinionBlockType.ANALYST_OBSERVATIONS
    )
    if section is None:
        section = next(
            (
                block
                for block in block_items
                if block.block_type is OpinionBlockType.IMPLANT_MATERIALS
            ),
            None,
        )
    if section is not None and section.block_type is not OpinionBlockType.IMPLANT_MATERIALS:
        raise TypeError("Implant material editorial section must target implant_materials")
    material_items = tuple(materials)
    if not material_items:
        return (*ordinary_blocks, *observation_blocks)
    if any(not isinstance(item, ImplantMaterialEditorialV1) for item in material_items):
        raise TypeError("Implant material edits must contain ImplantMaterialEditorialV1 values")
    payload: dict[str, object] = {
        "schema": "implant-materials.v1",
        "items": [item.to_payload() for item in material_items],
    }
    if section is not None:
        payload.update(
            {
                "editorial_text": section.text,
                "bridge_authored": section.bridge_authored,
                "bridge_draft_ref": (
                    section.bridge_draft_ref.to_payload()
                    if section.bridge_draft_ref is not None
                    else None
                ),
                "bridge_review_ref": (
                    section.bridge_review_ref.to_payload()
                    if section.bridge_review_ref is not None
                    else None
                ),
            }
        )
    projection = OpinionBlock(
        block_type=OpinionBlockType.IMPLANT_MATERIALS,
        text=canonical_json_bytes(payload).decode("utf-8"),
        finding_refs=(),
        evidence_refs=(),
        qualification=OpinionClaimQualification.FACT,
        certainty=1.0,
    )
    return (*ordinary_blocks, projection, *observation_blocks)


def _bridge_block_refs(blocks: tuple[OpinionBlock, ...]) -> list[dict[str, object]]:
    refs: list[dict[str, object]] = []
    for index, block in enumerate(blocks):
        if block.bridge_draft_ref is None and block.bridge_review_ref is None:
            continue
        refs.append(
            {
                "block_index": index,
                "block_type": block.block_type.value,
                "text_sha256": hashlib.sha256(block.text.encode("utf-8")).hexdigest(),
                "bridge_authored": block.bridge_authored,
                "bridge_draft_ref": (
                    block.bridge_draft_ref.to_payload()
                    if block.bridge_draft_ref is not None
                    else None
                ),
                "bridge_review_ref": (
                    block.bridge_review_ref.to_payload()
                    if block.bridge_review_ref is not None
                    else None
                ),
            }
        )
    return refs


def _hydrate_bridge_block_refs(blocks: tuple[OpinionBlock, ...]) -> tuple[OpinionBlock, ...]:
    projections = [
        block for block in blocks if block.block_type is OpinionBlockType.ANALYST_OBSERVATIONS
    ]
    if not projections:
        return blocks
    if len(projections) != 1:
        raise ValueError("Opinion must contain one analyst-observation projection block")
    try:
        payload = json.loads(projections[0].text)
    except json.JSONDecodeError as exc:
        raise ValueError("Opinion analyst-observation projection is invalid JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("Opinion analyst-observation projection is invalid")
    raw_refs = payload.get("bridge_block_refs", [])
    if not isinstance(raw_refs, list) or len(raw_refs) > 32:
        raise ValueError("Opinion Bridge block references are invalid")
    ordinary = [
        block for block in blocks if block.block_type is not OpinionBlockType.ANALYST_OBSERVATIONS
    ]
    hydrated = list(ordinary)
    seen_indices: set[int] = set()
    expected = {
        "block_index",
        "block_type",
        "text_sha256",
        "bridge_authored",
        "bridge_draft_ref",
        "bridge_review_ref",
    }
    for raw in raw_refs:
        if not isinstance(raw, Mapping) or set(raw) != expected:
            raise ValueError("Opinion Bridge block reference has invalid fields")
        index = raw["block_index"]
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(ordinary):
            raise ValueError("Opinion Bridge block reference index is invalid")
        if index in seen_indices:
            raise ValueError("Opinion Bridge block reference index is duplicated")
        seen_indices.add(index)
        block = ordinary[index]
        if (
            raw["block_type"] != block.block_type.value
            or raw["text_sha256"] != hashlib.sha256(block.text.encode("utf-8")).hexdigest()
        ):
            raise ValueError("Opinion Bridge block reference does not match its block")
        if not isinstance(raw["bridge_authored"], bool):
            raise ValueError("Opinion Bridge authorship marker is invalid")
        hydrated[index] = replace(
            block,
            bridge_authored=raw["bridge_authored"],
            bridge_draft_ref=_draft_ref_from_payload(raw["bridge_draft_ref"]),
            bridge_review_ref=_review_ref_from_payload(raw["bridge_review_ref"]),
        )
    projection = projections[0]
    original_projection_index = blocks.index(projection)
    if original_projection_index != len(ordinary):
        # The opinion repository keeps block order. Requiring the ledger last makes
        # its stable indices independent from an in-place projection insertion.
        raise ValueError("Opinion analyst-observation projection must follow body blocks")
    return (*hydrated, projection)


def _payload_text(payload: Mapping[str, Any], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str):
        raise ValueError(f"Protocol figure {key} must be text")
    return value


def _protocol_field_evidence_from_payload(value: object) -> OpinionProtocolFieldEvidenceV1:
    if not isinstance(value, Mapping) or set(value) != {
        "field_id",
        "evidence_refs",
        "truncated",
    }:
        raise ValueError("Protocol field evidence payload has missing or unknown fields")
    field_id = value["field_id"]
    raw_refs = value["evidence_refs"]
    truncated = value["truncated"]
    if not isinstance(field_id, str):
        raise ValueError("Protocol field evidence ID must be text")
    if not isinstance(raw_refs, (list, tuple)):
        raise ValueError("Protocol field evidence references must be a list")
    if not isinstance(truncated, bool):
        raise ValueError("Protocol field evidence truncation marker is invalid")
    return OpinionProtocolFieldEvidenceV1(
        field_id=field_id,
        evidence_refs=tuple(_protocol_evidence_from_payload(item) for item in raw_refs),
        truncated=truncated,
    )


def _protocol_evidence_from_payload(value: object) -> ProtocolEvidenceRefV1:
    expected = {
        "capture_sha256",
        "flow_id",
        "stream_id",
        "direction",
        "frame_numbers",
        "start_offset",
        "end_offset",
        "source",
        "observation_id",
        "timestamp_start_ns",
        "timestamp_end_ns",
    }
    documentary = {
        "documented_ref_kind",
        "documented_ref_id",
        "documented_source_sha256",
    }
    if (
        not isinstance(value, Mapping)
        or not expected.issubset(value)
        or set(value) - (expected | documentary)
    ):
        raise ValueError("Protocol evidence payload has missing or unknown fields")
    frames = value["frame_numbers"]
    if not isinstance(frames, (list, tuple)):
        raise ValueError("Protocol evidence frame numbers must be a list")

    def optional_int(raw: object) -> int | None:
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError("Protocol evidence numeric metadata is invalid")
        return raw

    optional_text_fields = ("capture_sha256", "flow_id", "stream_id", "direction")
    if any(
        value[name] is not None and not isinstance(value[name], str)
        for name in optional_text_fields
    ) or not isinstance(value["source"], str):
        raise ValueError("Protocol evidence text metadata is invalid")
    documentary_text_fields = (
        "documented_ref_kind",
        "documented_ref_id",
        "documented_source_sha256",
    )
    if any(
        name in value and value[name] is not None and not isinstance(value[name], str)
        for name in documentary_text_fields
    ):
        raise ValueError("Protocol documentary evidence metadata is invalid")
    if any(isinstance(frame, bool) or not isinstance(frame, int) for frame in frames):
        raise ValueError("Protocol evidence frame numbers are invalid")
    observation_id = value["observation_id"]
    if observation_id is not None and not isinstance(observation_id, str):
        raise ValueError("Protocol evidence observation identity is invalid")
    return ProtocolEvidenceRefV1(
        capture_sha256=value["capture_sha256"],
        flow_id=value["flow_id"],
        stream_id=value["stream_id"],
        direction=(StreamDirection(value["direction"]) if value["direction"] is not None else None),
        frame_numbers=tuple(frames),
        start_offset=optional_int(value["start_offset"]),
        end_offset=optional_int(value["end_offset"]),
        source=value["source"],
        observation_id=UUID(observation_id) if observation_id is not None else None,
        timestamp_start_ns=optional_int(value["timestamp_start_ns"]),
        timestamp_end_ns=optional_int(value["timestamp_end_ns"]),
        documented_ref_kind=value.get("documented_ref_kind"),
        documented_ref_id=value.get("documented_ref_id"),
        documented_source_sha256=value.get("documented_source_sha256"),
    )


def verify_opinion_citations(
    opinion: AnalystOpinionV1,
    findings: Iterable[InvestigationFinding],
    observations: Iterable[EvidenceObservation],
) -> tuple[CitationViolation, ...]:
    """Check all references and require strong factual blocks to cite supported evidence."""
    finding_by_id = {finding.id: finding for finding in findings}
    observation_items = tuple(observations)
    observation_by_id = {observation.id: observation for observation in observation_items}
    advisory_ids = {
        observation.id for observation in observation_items if is_advisory_observation(observation)
    }
    observation_ids = set(observation_by_id) - advisory_ids
    violations: list[CitationViolation] = []
    for block in opinion.blocks:
        if block.block_type in {
            OpinionBlockType.ANALYST_OBSERVATIONS,
            OpinionBlockType.IMPLANT_MATERIALS,
        }:
            continue
        violations.extend(
            verify_citation_references(
                block_type=block.block_type,
                finding_refs=block.finding_refs,
                observation_refs=block.evidence_refs,
                findings=finding_by_id.values(),
                observations=observation_items,
            )
        )
        referenced_findings = [
            finding_by_id[reference]
            for reference in block.finding_refs
            if reference in finding_by_id
        ]

        supported_with_evidence = [
            finding
            for finding in referenced_findings
            if finding.assessment is FindingAssessment.SUPPORTED
            and finding.observation_refs
            and all(ref in observation_ids for ref in finding.observation_refs)
        ]
        for finding in referenced_findings:
            if finding.assessment is FindingAssessment.SUPPORTED and (
                not finding.observation_refs
                or any(ref not in observation_ids for ref in finding.observation_refs)
            ):
                violations.append(
                    CitationViolation(
                        CitationViolationCode.SUPPORTED_FINDING_WITHOUT_OBSERVATION,
                        block.block_type,
                        finding.id,
                        "A supported finding cites no existing observation.",
                    )
                )
        if block.qualification is OpinionClaimQualification.FACT and not supported_with_evidence:
            violations.append(
                CitationViolation(
                    CitationViolationCode.FACT_WITHOUT_SUPPORTED_FINDING,
                    block.block_type,
                    None,
                    "A factual block requires a supported finding backed by existing observations.",
                )
            )
    for note in opinion.observations:
        violations.extend(
            verify_analyst_observation_citations(
                investigation_id=opinion.investigation_id,
                note_id=note.id,
                state=note.state,
                finding_refs=note.finding_refs,
                observation_refs=note.evidence_refs,
                findings=finding_by_id.values(),
                observations=observation_items,
            )
        )
    return tuple(violations)


__all__ = [
    "NOTE_CONTENT_BLOCK_TYPES",
    "AnalystObservationRelation",
    "AnalystObservationState",
    "AnalystObservationV1",
    "AnalystOpinionStatus",
    "AnalystOpinionV1",
    "ArticleElementNoteBlockV1",
    "BridgeDraftReferenceV1",
    "BridgeReviewReferenceV1",
    "CanonicalCodeNoteBlockV1",
    "CitationViolation",
    "CitationViolationCode",
    "IocTableNoteBlockV1",
    "NoteArticleElementKind",
    "NoteCitationAliasV1",
    "NoteCitationProjectionV1",
    "NoteCitationReferenceKind",
    "NoteContentBlockType",
    "NoteContentBlockV1",
    "OpinionBlock",
    "OpinionBlockType",
    "OpinionClaimQualification",
    "OpinionProtocolFieldEvidenceV1",
    "OpinionProtocolFigureV1",
    "OpinionWriterKind",
    "ProtocolFigureNoteBlockV1",
    "missing_opinion_annex_references",
    "note_content_block_from_payload",
    "note_content_blocks_from_payload",
    "note_content_blocks_to_payload",
    "note_ioc_table_title",
    "opinion_bridge_drafting_summary",
    "opinion_internal_text_markers",
    "project_note_citation_text",
    "verify_analyst_observation_citations",
    "verify_citation_references",
    "verify_opinion_citations",
]
