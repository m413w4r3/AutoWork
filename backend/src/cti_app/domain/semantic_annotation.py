"""Versioned, renderer-independent semantic text annotations."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

SEMANTIC_ANNOTATION_SCHEMA_VERSION = "2"
SUPPORTED_SEMANTIC_ANNOTATION_SCHEMA_VERSIONS = frozenset({"1", SEMANTIC_ANNOTATION_SCHEMA_VERSION})
SEMANTIC_ANNOTATION_POLICY_VERSION = "semantic-annotation-policy-v6-semantic-styles"

# New documents are always written with the current policy. Verified historical
# artifacts are immutable, so parsing them must not apply rules introduced by a
# later policy version.
LEGACY_SEMANTIC_TEXT_POLICY_VERSIONS = frozenset(
    {
        "semantic-annotation-policy-v1",
        "semantic-annotation-policy-v2-document-lexicon",
        "semantic-annotation-policy-v3-attached-placeholders",
        "semantic-annotation-policy-v4-technical-literal-globs",
        "semantic-annotation-policy-v5-technical-literal-globs-exact-occurrence-coverage",
    }
)
SUPPORTED_SEMANTIC_TEXT_POLICY_VERSIONS = LEGACY_SEMANTIC_TEXT_POLICY_VERSIONS | frozenset(
    {SEMANTIC_ANNOTATION_POLICY_VERSION}
)

_FULL_OCCURRENCE_COVERAGE_MIN_POLICY_REVISION = 5
_SEMANTIC_POLICY_REVISION = re.compile(r"^semantic-annotation-policy-v(?P<revision>\d+)(?:-|$)")


def semantic_policy_requires_full_occurrence_coverage(policy_version: str) -> bool:
    """Whether a document's recorded policy includes the v5 coverage rule."""
    match = _SEMANTIC_POLICY_REVISION.match(policy_version)
    return (
        match is not None
        and int(match.group("revision")) >= _FULL_OCCURRENCE_COVERAGE_MIN_POLICY_REVISION
    )


class SemanticRole(StrEnum):
    TEXT = "text"
    ACTOR = "actor"
    CAMPAIGN = "campaign"
    MALWARE = "malware"
    TOOL = "tool"
    PRODUCT = "product"
    PROPER_NAME = "proper_name"
    ENGLISH_TERM = "english_term"
    TECHNICAL = "technical"
    TECHNICAL_LITERAL = "technical_literal"
    IOC = "ioc"
    PATH = "path"
    COMMAND = "command"
    PROTOCOL_FIELD = "protocol_field"
    SOURCE = "source"
    PROOF = "proof"


TEXT_STYLE_OVERRIDE_ROLES = frozenset(
    {
        SemanticRole.ACTOR,
        SemanticRole.CAMPAIGN,
        SemanticRole.MALWARE,
        SemanticRole.TOOL,
        SemanticRole.PRODUCT,
        SemanticRole.PROPER_NAME,
        SemanticRole.ENGLISH_TERM,
        SemanticRole.TECHNICAL,
        SemanticRole.PATH,
        SemanticRole.COMMAND,
        SemanticRole.PROTOCOL_FIELD,
    }
)


# Higher values win when candidate ranges overlap. Ties use longer range,
# earlier start, then the role's lexical value for deterministic resolution.
SEMANTIC_ROLE_PRIORITY = MappingProxyType(
    {
        SemanticRole.TEXT: 0,
        SemanticRole.ENGLISH_TERM: 10,
        SemanticRole.TECHNICAL: 20,
        SemanticRole.ACTOR: 30,
        SemanticRole.CAMPAIGN: 30,
        SemanticRole.PROPER_NAME: 30,
        SemanticRole.MALWARE: 40,
        SemanticRole.TOOL: 40,
        SemanticRole.PRODUCT: 40,
        SemanticRole.TECHNICAL_LITERAL: 50,
        SemanticRole.IOC: 50,
        SemanticRole.PATH: 50,
        SemanticRole.COMMAND: 50,
        SemanticRole.PROTOCOL_FIELD: 50,
        SemanticRole.SOURCE: 60,
        SemanticRole.PROOF: 60,
    }
)


# This mapping is part of the annotation policy. The functions are defined in
# chpTypst/UTILS/helpers.typ; model output can select only typed roles above.
SEMANTIC_ROLE_TYPST_FUNCTION_V1 = MappingProxyType(
    {
        SemanticRole.TEXT: "semantic-plain",
        SemanticRole.ACTOR: "semantic-actor",
        SemanticRole.CAMPAIGN: "semantic-campaign",
        SemanticRole.MALWARE: "semantic-malware",
        SemanticRole.TOOL: "semantic-tool",
        SemanticRole.PRODUCT: "semantic-product",
        SemanticRole.PROPER_NAME: "semantic-proper-name",
        SemanticRole.ENGLISH_TERM: "semantic-english-term",
        SemanticRole.TECHNICAL: "semantic-technical",
        SemanticRole.TECHNICAL_LITERAL: "semantic-technical-literal",
        SemanticRole.IOC: "semantic-ioc",
        SemanticRole.PATH: "semantic-path",
        SemanticRole.COMMAND: "semantic-command",
        SemanticRole.PROTOCOL_FIELD: "semantic-protocol-field",
        SemanticRole.SOURCE: "semantic-source",
        SemanticRole.PROOF: "semantic-proof",
    }
)

_ANCHOR = re.compile(r"^[a-z][a-z0-9:_-]{0,127}$")


def lead_paragraph_anchor(index: int) -> str:
    return f"lead:{index:04d}"


def section_paragraph_anchor(section_index: int, paragraph_index: int) -> str:
    return f"section:{section_index}:paragraph:{paragraph_index:04d}"


def timeline_anchor(index: int) -> str:
    return f"timeline:{index:04d}"


def exact_word_occurrences(text: str, term: str) -> tuple[tuple[int, int], ...]:
    """Return case-sensitive exact occurrences with bounded outer word edges."""
    if not text or not term:
        return ()
    occurrences: list[tuple[int, int]] = []
    start = 0
    while True:
        start = text.find(term, start)
        if start < 0:
            break
        end = start + len(term)
        left_word = term[0].isalnum() or term[0] == "_"
        right_word = term[-1].isalnum() or term[-1] == "_"
        if not (
            left_word and start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_")
        ) and not (right_word and end < len(text) and (text[end].isalnum() or text[end] == "_")):
            occurrences.append((start, end))
        start += 1
    return tuple(occurrences)


def term_occurrence_spans(text: str, term: str) -> list[tuple[int, int]]:
    """Return case-sensitive literal substring spans, counting overlaps left to right."""
    if not text or not term:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        start = text.find(term, start)
        if start < 0:
            return spans
        end = start + len(term)
        spans.append((start, end))
        start += 1


def semantic_ranges_cover_occurrence(
    start: int,
    end: int,
    ranges: Sequence[tuple[int, int]],
) -> bool:
    """Return whether contiguous semantic ranges cover an exact occurrence."""
    covered_until = start
    for range_start, range_end in ranges:
        if range_start <= covered_until < range_end:
            covered_until = range_end
            if covered_until >= end:
                return True
    return False


@dataclass(frozen=True, slots=True)
class SemanticAnnotationProposalV1:
    """An exact text proposal anchored to one stable paragraph identity."""

    paragraph_anchor: str
    role: SemanticRole
    text: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.paragraph_anchor, str)
            or _ANCHOR.fullmatch(self.paragraph_anchor) is None
        ):
            raise ValueError("Semantic annotation paragraph anchor is invalid")
        if not isinstance(self.role, SemanticRole) or self.role is SemanticRole.TEXT:
            raise ValueError("Semantic annotation role is invalid")
        if not isinstance(self.text, str) or not self.text:
            raise ValueError("Semantic annotation text must be non-empty")


@dataclass(frozen=True, slots=True)
class TextStyleOverrideV1:
    """A persistent exact occurrence style override anchored to one paragraph."""

    paragraph_anchor: str
    term: str
    occurrence_index: int
    role: SemanticRole | None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.paragraph_anchor, str)
            or _ANCHOR.fullmatch(self.paragraph_anchor) is None
        ):
            raise ValueError("Text style override paragraph anchor is invalid")
        if (
            not isinstance(self.term, str)
            or not self.term
            or len(self.term) > 200
            or any(unicodedata.category(character) == "Cc" for character in self.term)
        ):
            raise ValueError("Text style override term is invalid")
        if type(self.occurrence_index) is not int or self.occurrence_index < 0:
            raise ValueError("Text style override occurrence index must be non-negative")
        if self.role is not None and (
            not isinstance(self.role, SemanticRole) or self.role not in TEXT_STYLE_OVERRIDE_ROLES
        ):
            raise ValueError("Text style override role is invalid")


@dataclass(frozen=True, slots=True)
class SemanticTextSpanV1:
    role: SemanticRole
    text: str
    # Projection-only metadata. The canonical serializer intentionally omits it.
    forced: bool = field(default=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.role, SemanticRole):
            raise ValueError("Semantic text span role is invalid")
        if not isinstance(self.text, str) or (not self.text and self.role is not SemanticRole.TEXT):
            raise ValueError("Only unstyled semantic text spans may be empty")
        if not isinstance(self.forced, bool):
            raise ValueError("Semantic text span forced marker must be a boolean")


@dataclass(frozen=True, slots=True)
class SemanticParagraphV1:
    anchor: str
    spans: tuple[SemanticTextSpanV1, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.anchor, str) or _ANCHOR.fullmatch(self.anchor) is None:
            raise ValueError("Semantic paragraph anchor is invalid")
        if not isinstance(self.spans, tuple) or not self.spans:
            raise ValueError("Semantic paragraph spans must be a non-empty tuple")
        if any(not isinstance(span, SemanticTextSpanV1) for span in self.spans):
            raise ValueError("Semantic paragraph contains an invalid span")

    @property
    def text(self) -> str:
        return "".join(span.text for span in self.spans)


@dataclass(frozen=True, slots=True)
class SemanticTextV1:
    schema_version: str
    policy_version: str
    paragraphs: tuple[SemanticParagraphV1, ...]

    def __post_init__(self) -> None:
        if self.schema_version not in SUPPORTED_SEMANTIC_ANNOTATION_SCHEMA_VERSIONS:
            raise ValueError("Semantic text schema version is unsupported")
        if self.policy_version not in SUPPORTED_SEMANTIC_TEXT_POLICY_VERSIONS:
            raise ValueError("Semantic text policy version is unsupported")
        if not isinstance(self.paragraphs, tuple) or any(
            not isinstance(paragraph, SemanticParagraphV1) for paragraph in self.paragraphs
        ):
            raise ValueError("Semantic text paragraphs have an invalid type")
        anchors = tuple(paragraph.anchor for paragraph in self.paragraphs)
        if len(set(anchors)) != len(anchors):
            raise ValueError("Semantic text paragraph anchors must be unique")
        if self.schema_version == "1" and any(
            span.role is SemanticRole.PROPER_NAME
            for paragraph in self.paragraphs
            for span in paragraph.spans
        ):
            raise ValueError("Semantic text schema version 1 cannot contain proper_name")


def semantic_annotation_proposal_to_json(
    proposal: SemanticAnnotationProposalV1,
) -> dict[str, str]:
    return {
        "paragraph_anchor": proposal.paragraph_anchor,
        "role": proposal.role.value,
        "text": proposal.text,
    }


def semantic_annotation_proposal_from_json(raw: object) -> SemanticAnnotationProposalV1:
    if not isinstance(raw, dict) or set(raw) != {"paragraph_anchor", "role", "text"}:
        raise ValueError("Semantic annotation proposal has missing or extra fields")
    if any(not isinstance(raw[key], str) for key in ("paragraph_anchor", "role", "text")):
        raise ValueError("Semantic annotation proposal fields must be text")
    try:
        role = SemanticRole(raw["role"])
    except ValueError as exc:
        raise ValueError("Semantic annotation role is unknown") from exc
    return SemanticAnnotationProposalV1(raw["paragraph_anchor"], role, raw["text"])


def text_style_override_to_json(
    override: TextStyleOverrideV1,
) -> dict[str, str | int | None]:
    return {
        "paragraph_anchor": override.paragraph_anchor,
        "term": override.term,
        "occurrence_index": override.occurrence_index,
        "role": override.role.value if override.role is not None else None,
    }


def text_style_override_from_json(raw: object) -> TextStyleOverrideV1:
    expected_keys = {"paragraph_anchor", "term", "occurrence_index", "role"}
    if not isinstance(raw, dict) or set(raw) != expected_keys:
        raise ValueError("Text style override has missing or extra fields")
    if (
        not isinstance(raw["paragraph_anchor"], str)
        or not isinstance(raw["term"], str)
        or type(raw["occurrence_index"]) is not int
    ):
        raise ValueError("Text style override fields have invalid types")
    raw_role = raw["role"]
    if raw_role is None:
        role = None
    elif isinstance(raw_role, str):
        try:
            role = SemanticRole(raw_role)
        except ValueError as exc:
            raise ValueError("Text style override role is unknown") from exc
    else:
        raise ValueError("Text style override role must be text or null")
    return TextStyleOverrideV1(
        paragraph_anchor=raw["paragraph_anchor"],
        term=raw["term"],
        occurrence_index=raw["occurrence_index"],
        role=role,
    )


def semantic_text_to_json(value: SemanticTextV1) -> dict[str, object]:
    return {
        "schema_version": value.schema_version,
        "policy_version": value.policy_version,
        "paragraphs": [
            {
                "anchor": paragraph.anchor,
                "spans": [{"role": span.role.value, "text": span.text} for span in paragraph.spans],
            }
            for paragraph in value.paragraphs
        ],
    }


def semantic_text_from_json(raw: object) -> SemanticTextV1:
    if not isinstance(raw, dict) or set(raw) != {"schema_version", "policy_version", "paragraphs"}:
        raise ValueError("Semantic text has missing or extra fields")
    version = raw["schema_version"]
    policy = raw["policy_version"]
    paragraphs_raw = raw["paragraphs"]
    if not isinstance(version, str) or not isinstance(policy, str):
        raise ValueError("Semantic text versions must be text")
    if not isinstance(paragraphs_raw, list):
        raise ValueError("Semantic text paragraphs must be an array")
    paragraphs: list[SemanticParagraphV1] = []
    for paragraph_raw in paragraphs_raw:
        if not isinstance(paragraph_raw, dict) or set(paragraph_raw) != {"anchor", "spans"}:
            raise ValueError("Semantic paragraph has missing or extra fields")
        anchor = paragraph_raw["anchor"]
        spans_raw = paragraph_raw["spans"]
        if not isinstance(anchor, str) or not isinstance(spans_raw, list):
            raise ValueError("Semantic paragraph fields have invalid types")
        spans: list[SemanticTextSpanV1] = []
        for span_raw in spans_raw:
            if not isinstance(span_raw, dict) or set(span_raw) != {"role", "text"}:
                raise ValueError("Semantic text span has missing or extra fields")
            role_raw = span_raw["role"]
            text = span_raw["text"]
            if not isinstance(role_raw, str) or not isinstance(text, str):
                raise ValueError("Semantic text span fields must be text")
            try:
                role = SemanticRole(role_raw)
            except ValueError as exc:
                raise ValueError("Semantic text span role is unknown") from exc
            spans.append(SemanticTextSpanV1(role, text))
        paragraphs.append(SemanticParagraphV1(anchor, tuple(spans)))
    return SemanticTextV1(version, policy, tuple(paragraphs))
