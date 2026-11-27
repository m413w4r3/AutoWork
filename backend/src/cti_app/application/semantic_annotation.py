"""Conservative lexicon-based semantic annotation for publication."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cti_app.application.production_normalization import display_indicator_value
from cti_app.application.production_parsers import (
    DisplayPolicy,
    IndicatorStatus,
    SemanticType,
    TechnicalExtraction,
)
from cti_app.domain.production import ProductionEvidenceBasis
from cti_app.domain.production_extraction import (
    ExtractionIndicatorStatus,
    ProductionExtractionV1,
)
from cti_app.domain.production_synthesis import technical_literal_markup_exception_spans
from cti_app.domain.publication import ArtifactType, RichSpan, RichSpanKind, RichText
from cti_app.domain.semantic_annotation import (
    SEMANTIC_ROLE_PRIORITY,
    SemanticAnnotationProposalV1,
    SemanticParagraphV1,
    SemanticRole,
    SemanticTextSpanV1,
    TextStyleOverrideV1,
    exact_word_occurrences,
    term_occurrence_spans,
)

SEMANTIC_ANNOTATOR_VERSION = "2-document-lexicon-technical-literals"


@dataclass(frozen=True)
class TextSpan:
    start: int
    end: int


class ForeignTermDetector(Protocol):
    def spans(self, text: str) -> Sequence[TextSpan]: ...


class EnglishTermDetector:
    """Find exact editorial English terms, including multi-word expressions."""

    def __init__(self, terms: Sequence[str] | None = None) -> None:
        if terms is None:
            path = Path(__file__).parent.parent / "resources" / "editorial_english_terms.txt"
            terms = tuple(
                line.strip()
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            )
        self._terms = tuple(sorted(set(terms), key=len, reverse=True))

    def spans(self, text: str) -> Sequence[TextSpan]:
        found: list[TextSpan] = []
        occupied: set[int] = set()
        for term in self._terms:
            expression = _term_pattern(term)
            for match in expression.finditer(text):
                if any(index in occupied for index in range(match.start(), match.end())):
                    continue
                found.append(TextSpan(match.start(), match.end()))
                occupied.update(range(match.start(), match.end()))
        return tuple(sorted(found, key=lambda span: span.start))


_CITATION = re.compile(r"\[(S\d{1,3})\]", re.IGNORECASE)


def _term_pattern(term: str) -> re.Pattern[str]:
    pieces = re.split(r"([\s_-]+)", term.strip())
    pattern = "".join(
        r"[\s_-]+" if re.fullmatch(r"[\s_-]+", piece) else re.escape(piece) for piece in pieces
    )
    return re.compile(rf"(?<!\w){pattern}(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class _Candidate:
    start: int
    end: int
    kind: RichSpanKind
    priority: int
    source_ids: tuple[str, ...] = ()
    replacement: str | None = None


@dataclass(frozen=True, slots=True)
class _RoleCandidate:
    start: int
    end: int
    role: SemanticRole


_FACT_ROLE: dict[str, SemanticRole] = {
    "actors": SemanticRole.ACTOR,
    "campaigns": SemanticRole.CAMPAIGN,
    "malware": SemanticRole.MALWARE,
    "tools": SemanticRole.TOOL,
    "products": SemanticRole.PRODUCT,
    "protocols": SemanticRole.PROTOCOL_FIELD,
    "commands": SemanticRole.COMMAND,
    "files": SemanticRole.PATH,
    "infection_chain": SemanticRole.TECHNICAL,
    "ttps": SemanticRole.TECHNICAL,
    "infrastructure": SemanticRole.TECHNICAL,
    "persistence": SemanticRole.TECHNICAL,
    "detections": SemanticRole.TECHNICAL,
    "other_technical": SemanticRole.TECHNICAL,
}
_PORT_LITERAL = re.compile(
    r"\b(?:port\s*(?:[:=]\s*)?(\d{1,5})|(?:tcp|udp)/(\d{1,5})|"
    r"(\d{1,5})/(?:tcp|udp))\b",
    re.IGNORECASE,
)
_PARAMETER_LITERAL = re.compile(r"(?<![\w.-])[A-Za-z_][A-Za-z0-9_.-]*=[^\s,;]+")
_NAME_SENTENCE_PUNCTUATION = re.compile(r"[!?;:]|,(?=\s)|\.(?=\s|$)")
_FINITE_VERB_PHRASE = re.compile(
    r"\b(?:est|sont|était|étaient|a|ont|utilise|utilisent|utilisé|utilisée|"
    r"décrit|décrite|décrivent|mentionne|mentionnent|stocke|stockent|permet|"
    r"permettent|contient|contiennent|correspond|correspondent|déploie|déploient)\b",
    re.IGNORECASE,
)
_CVE_LITERAL = re.compile(r"(?<![\w-])CVE-\d{4}-\d{4,}(?![\w-])", re.IGNORECASE)
_ATTACK_LITERAL = re.compile(
    r"(?<![\w])(?:MITRE\s+ATT&CK\s+)?T\d{4}(?:\.\d{3})?(?![\w]|\.\d)", re.IGNORECASE
)
_IPV4_CANDIDATE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)")
_IPV6_CANDIDATE = re.compile(
    r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,}"
    r"(?:[0-9A-Fa-f]{0,4}|(?:\d{1,3}\.){3}\d{1,3})(?![\w:])"
)
_HASH_LITERAL = re.compile(
    r"(?<![A-Fa-f0-9])(?:[A-Fa-f0-9]{32}|[A-Fa-f0-9]{40}|[A-Fa-f0-9]{64})"
    r"(?![A-Fa-f0-9])"
)
_PORT_SYNTAX = re.compile(
    r"(?<![\w/])(?:port\s*(?:[:=]\s*)?\d{1,5}|(?:tcp|udp)/\d{1,5}|"
    r"\d{1,5}/(?:tcp|udp))(?![\w])",
    re.IGNORECASE,
)
_FILE_EXTENSION = (
    "exe|dll|sys|ps1|bat|cmd|vbs|js|hta|py|sh|bin|dat|json|conf|txt|zip|"
    "doc|docx|pdf|lnk|so|dylib|msi|scr|jar|class|elf|ocx|tmp"
)
_FILE_PATH = re.compile(
    rf"(?<![\w.-])(?:[A-Za-z]:[\\/]|/|\.{{1,2}}[\\/])"
    rf"(?:[A-Za-z0-9_. -]+[\\/])*[A-Za-z0-9_. -]+\.(?:{_FILE_EXTENSION})\b"
    rf"|(?<![\w.-])[A-Za-z0-9_.-]+\.(?:{_FILE_EXTENSION})\b",
    re.IGNORECASE,
)
_BACKTICKED = re.compile(r"`([^`\n]+)`")
_COMMAND_HEAD = re.compile(
    r"^(?:\$|\.\.?[\\/]|(?:sudo|cmd(?:\.exe)?|powershell(?:\.exe)?|pwsh|bash|sh|"
    r"curl|wget|python(?:[0-9.]*)?|perl|ruby|wscript|cscript|mshta|rundll32|"
    r"regsvr32|certutil|bitsadmin|wmic|schtasks|sc|net|whoami|ipconfig|ping|"
    r"chmod|nc|ncat|ssh|tar)(?:\s|$))",
    re.IGNORECASE,
)
_UPPER_TECHNICAL_IDENTIFIER = re.compile(r"(?<![\w])(?:[A-Z][A-Z0-9]*)(?:[_-][A-Z0-9]+)+(?![\w])")
_TECHNICAL_PLACEHOLDER_RUN_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_\\/.-:%~"
)


def _name_like_fact_value(value: str) -> bool:
    """Keep only short entity-like fact values; never turn prose into lexicon terms."""
    tokens = value.split()
    return (
        1 <= len(tokens) <= 5
        and _NAME_SENTENCE_PUNCTUATION.search(value) is None
        and _FINITE_VERB_PHRASE.search(value) is None
    )


def _valid_ip_spans(text: str) -> tuple[TextSpan, ...]:
    spans: list[TextSpan] = []
    for expression in (_IPV4_CANDIDATE, _IPV6_CANDIDATE):
        for match in expression.finditer(text):
            try:
                ipaddress.ip_address(match.group())
            except ValueError:
                continue
            spans.append(TextSpan(match.start(), match.end()))
    return tuple(spans)


def _looks_like_backticked_command(value: str) -> bool:
    command = value.strip()
    if not command or "\n" in command:
        return False
    if _COMMAND_HEAD.match(command) is not None:
        return True
    # A quoted executable path with arguments is command syntax; a single
    # backticked noun or identifier remains ordinary text.
    return bool(_FILE_PATH.match(command) and re.search(r"\s+[/\-]", command))


def _technical_literal_spans(text: str) -> tuple[tuple[TextSpan, SemanticRole], ...]:
    """Find conservative, explicitly formatted technical literals in prose."""
    found: list[tuple[TextSpan, SemanticRole]] = []

    def add(expression: re.Pattern[str], role: SemanticRole) -> None:
        found.extend(
            (TextSpan(match.start(), match.end()), role) for match in expression.finditer(text)
        )

    add(_CVE_LITERAL, SemanticRole.TECHNICAL_LITERAL)
    add(_ATTACK_LITERAL, SemanticRole.TECHNICAL_LITERAL)
    found.extend((span, SemanticRole.IOC) for span in _valid_ip_spans(text))
    add(_HASH_LITERAL, SemanticRole.IOC)
    for match in _PORT_SYNTAX.finditer(text):
        port = re.search(r"\d{1,5}", match.group())
        if port is not None and int(port.group()) <= 65535:
            start = match.start() + port.start()
            found.append(
                (
                    TextSpan(start, start + len(port.group())),
                    SemanticRole.TECHNICAL_LITERAL,
                )
            )
    add(_FILE_PATH, SemanticRole.PATH)
    for match in _BACKTICKED.finditer(text):
        if _looks_like_backticked_command(match.group(1)):
            found.append((TextSpan(match.start(), match.end()), SemanticRole.COMMAND))
    add(_UPPER_TECHNICAL_IDENTIFIER, SemanticRole.TECHNICAL_LITERAL)
    for placeholder_start, placeholder_end in technical_literal_markup_exception_spans(text):
        start, end = placeholder_start, placeholder_end
        if not text[start:end].startswith("*."):
            while start > 0 and text[start - 1] in _TECHNICAL_PLACEHOLDER_RUN_CHARS:
                start -= 1
            while end < len(text) and text[end] in _TECHNICAL_PLACEHOLDER_RUN_CHARS:
                end += 1
        found.append((TextSpan(start, end), SemanticRole.TECHNICAL_LITERAL))
    return tuple(found)


def _exact_word_matches(text: str, term: str) -> tuple[TextSpan, ...]:
    """Adapt shared semantic occurrence ranges to the annotator's span type."""
    return tuple(TextSpan(start, end) for start, end in exact_word_occurrences(text, term))


def _preferred_role(current: SemanticRole | None, candidate: SemanticRole) -> SemanticRole:
    if (
        current is None
        or SEMANTIC_ROLE_PRIORITY[candidate] > SEMANTIC_ROLE_PRIORITY[current]
        or (
            SEMANTIC_ROLE_PRIORITY[candidate] == SEMANTIC_ROLE_PRIORITY[current]
            and candidate.value < current.value
        )
    ):
        return candidate
    return current


def _technical_literal_values(value: str) -> tuple[str, ...]:
    """Recognize only explicit port and parameter syntax in technical facts."""
    literals: list[str] = []
    for match in _PORT_LITERAL.finditer(value):
        port = next((group for group in match.groups() if group is not None), None)
        if port is not None and int(port) <= 65535:
            literals.append(port)
    for match in _PARAMETER_LITERAL.finditer(value):
        literal = match.group().rstrip(".,;:!?)]}")
        if literal:
            literals.append(literal)
    return tuple(dict.fromkeys(literals))


def semantic_entities_from_extraction(
    extraction: ProductionExtractionV1,
) -> tuple[tuple[SemanticRole, str], ...]:
    """Return only source-verified typed entity and literal terms."""
    terms: list[tuple[SemanticRole, str]] = []
    for source in extraction.sources:
        for fact in source.facts:
            role = _FACT_ROLE.get(fact.category)
            if role is not None and fact.evidence_basis is ProductionEvidenceBasis.SOURCE_VERIFIED:
                if _name_like_fact_value(fact.value):
                    terms.append((role, fact.value))
                if fact.category == "other_technical":
                    terms.extend(
                        (SemanticRole.TECHNICAL_LITERAL, value)
                        for value in _technical_literal_values(fact.value)
                    )
        for indicator in source.indicators:
            if indicator.artifact_type in {ArtifactType.FILEPATH, ArtifactType.FILENAME}:
                terms.append((SemanticRole.PATH, indicator.value))
            elif (
                indicator.indicator_status is ExtractionIndicatorStatus.CONFIRMED_IOC
                and indicator.artifact_type
                in {
                    ArtifactType.IP,
                    ArtifactType.DOMAIN,
                    ArtifactType.URL,
                    ArtifactType.EMAIL,
                    ArtifactType.HASH,
                }
            ):
                terms.append((SemanticRole.IOC, indicator.value))
    return tuple(dict.fromkeys((role, value) for role, value in terms if value.strip()))


_KIND_FOR_SEMANTIC = {
    SemanticType.ACTOR: RichSpanKind.ACTOR,
    SemanticType.MALWARE: RichSpanKind.MALWARE,
    SemanticType.TOOL: RichSpanKind.TOOL,
    SemanticType.PRODUCT: RichSpanKind.PRODUCT,
    SemanticType.TECHNIQUE: RichSpanKind.TECHNICAL,
    SemanticType.PROTOCOL: RichSpanKind.TECHNICAL,
}

_PRIORITY = {
    RichSpanKind.CITATION: 70,
    RichSpanKind.CODE: 60,
    RichSpanKind.IOC: 50,
    RichSpanKind.TECHNICAL: 40,
    RichSpanKind.ACTOR: 30,
    RichSpanKind.MALWARE: 30,
    RichSpanKind.TOOL: 30,
    RichSpanKind.PRODUCT: 30,
    RichSpanKind.EMPHASIS: 20,
}


class SemanticAnnotator:
    def __init__(self, foreign_terms: ForeignTermDetector | None = None) -> None:
        self._foreign_terms = foreign_terms or EnglishTermDetector()

    def annotate(self, text: str, extraction: TechnicalExtraction) -> RichText:
        candidates: list[_Candidate] = []
        for match in _CITATION.finditer(text):
            candidates.append(
                _Candidate(
                    match.start(),
                    match.end(),
                    RichSpanKind.CITATION,
                    _PRIORITY[RichSpanKind.CITATION],
                    (match.group(1).upper(),),
                    "",
                )
            )

        for item in extraction.items:
            kind = _KIND_FOR_SEMANTIC.get(item.semantic_type)
            replacement = None
            match_values = [item.value]
            if (
                item.semantic_type is SemanticType.INDICATOR
                and item.indicator_status is IndicatorStatus.CONFIRMED_IOC
                and item.artifact_type is not None
                and item.display_policy is DisplayPolicy.BOTH
            ):
                kind = RichSpanKind.IOC
                artifact_type = (
                    item.artifact_type
                    if isinstance(item.artifact_type, ArtifactType)
                    else ArtifactType(item.artifact_type)
                )
                replacement = display_indicator_value(item.value, artifact_type, defanged=True)
                match_values.extend(
                    (
                        display_indicator_value(item.value, artifact_type, defanged=False),
                        replacement,
                    )
                )
            if kind is None and item.category in {"commands", "other_technical"}:
                kind = RichSpanKind.TECHNICAL
            if kind is None or not item.value.strip():
                continue
            aliases = [
                part.strip()
                for value in dict.fromkeys(match_values)
                for part in re.split(r"\s*/\s*", value)
                if part.strip()
            ]
            for alias in aliases:
                for match in _term_pattern(alias).finditer(text):
                    candidates.append(
                        _Candidate(
                            match.start(),
                            match.end(),
                            kind,
                            _PRIORITY[kind],
                            replacement=replacement,
                        )
                    )

        for span in self._foreign_terms.spans(text):
            candidates.append(
                _Candidate(
                    span.start,
                    span.end,
                    RichSpanKind.EMPHASIS,
                    _PRIORITY[RichSpanKind.EMPHASIS],
                )
            )

        # Priority first, then longer values, then stable source position.
        selected: list[_Candidate] = []
        for candidate in sorted(
            candidates, key=lambda item: (-item.priority, -(item.end - item.start), item.start)
        ):
            if any(
                candidate.start < other.end and candidate.end > other.start for other in selected
            ):
                continue
            selected.append(candidate)
        selected.sort(key=lambda item: item.start)

        output: list[RichSpan] = []
        cursor = 0
        for candidate in selected:
            if cursor < candidate.start:
                output.append(RichSpan(RichSpanKind.TEXT, text[cursor : candidate.start]))
            output.append(
                RichSpan(
                    candidate.kind,
                    candidate.replacement
                    if candidate.replacement is not None
                    else text[candidate.start : candidate.end],
                    candidate.source_ids,
                )
            )
            cursor = candidate.end
        if cursor < len(text):
            output.append(RichSpan(RichSpanKind.TEXT, text[cursor:]))
        return tuple(output)

    def annotate_paragraphs(
        self,
        paragraphs: Sequence[tuple[str, str]],
        *,
        entities: Sequence[tuple[SemanticRole, str]],
        proposals: Sequence[SemanticAnnotationProposalV1] = (),
        text_style_overrides: Sequence[TextStyleOverrideV1] = (),
    ) -> tuple[SemanticParagraphV1, ...]:
        """Annotate paragraphs, then propagate every discovered exact term document-wide."""
        paragraph_inputs = tuple(paragraphs)
        initial = tuple(
            self.annotate_paragraph(
                anchor=anchor,
                text=text,
                entities=entities,
                proposals=proposals,
            )
            for anchor, text in paragraph_inputs
        )
        document_terms: dict[str, SemanticRole] = {}
        for paragraph in initial:
            for span in paragraph.spans:
                if span.role is SemanticRole.TEXT:
                    continue
                document_terms[span.text] = _preferred_role(
                    document_terms.get(span.text), span.role
                )
        propagated_terms = tuple((role, term) for term, role in sorted(document_terms.items()))
        return tuple(
            self.annotate_paragraph(
                anchor=anchor,
                text=text,
                entities=entities,
                proposals=proposals,
                propagated_terms=propagated_terms,
                text_style_overrides=text_style_overrides,
            )
            for anchor, text in paragraph_inputs
        )

    def annotate_paragraph(
        self,
        *,
        anchor: str,
        text: str,
        entities: Sequence[tuple[SemanticRole, str]],
        proposals: Sequence[SemanticAnnotationProposalV1] = (),
        propagated_terms: Sequence[tuple[SemanticRole, str]] = (),
        text_style_overrides: Sequence[TextStyleOverrideV1] = (),
    ) -> SemanticParagraphV1:
        """Build full-coverage spans without changing any source character.

        Overrides apply after all automatic and propagated candidates. They replace
        only their targeted interval; automatic candidates keep their roles on any
        fragments outside that interval.
        """
        candidates: list[_RoleCandidate] = []
        for match in _CITATION.finditer(text):
            candidates.append(_RoleCandidate(match.start(), match.end(), SemanticRole.SOURCE))

        for role, value in entities:
            if not value.strip() or role is SemanticRole.TEXT:
                continue
            # A slash surrounded by whitespace separates aliases. Keep slashes
            # inside paths and URLs so they can be annotated as full literals.
            for alias in (part.strip() for part in re.split(r"\s+/\s+", value)):
                if not alias:
                    continue
                for match in _term_pattern(alias).finditer(text):
                    candidates.append(_RoleCandidate(match.start(), match.end(), role))

        for span in self._foreign_terms.spans(text):
            candidates.append(_RoleCandidate(span.start, span.end, SemanticRole.ENGLISH_TERM))

        document_terms: dict[str, SemanticRole] = {}

        def add_document_term(term: str, role: SemanticRole) -> None:
            document_terms[term] = _preferred_role(document_terms.get(term), role)

        for proposal in proposals:
            add_document_term(proposal.text, proposal.role)
        for role, term in propagated_terms:
            if term and role is not SemanticRole.TEXT:
                add_document_term(term, role)
        for term, role in sorted(document_terms.items()):
            candidates.extend(
                _RoleCandidate(span.start, span.end, role)
                for span in _exact_word_matches(text, term)
            )

        candidates.extend(
            _RoleCandidate(span.start, span.end, role)
            for span, role in _technical_literal_spans(text)
        )

        selected: list[_RoleCandidate] = []
        for candidate in sorted(
            candidates,
            key=lambda item: (
                -SEMANTIC_ROLE_PRIORITY[item.role],
                -(item.end - item.start),
                item.start,
                item.role.value,
            ),
        ):
            if any(
                candidate.start < other.end and candidate.end > other.start for other in selected
            ):
                continue
            selected.append(candidate)
        selected.sort(key=lambda item: item.start)

        override_segments = _resolved_override_segments(
            anchor=anchor,
            text=text,
            overrides=text_style_overrides,
        )
        partition: list[tuple[int, int, SemanticRole, bool]] = []
        for candidate in selected:
            fragments = [(candidate.start, candidate.end)]
            for override_start, override_end, _role in override_segments:
                fragments = _subtract_interval(fragments, (override_start, override_end))
            partition.extend(
                (start, end, candidate.role, False) for start, end in fragments if start < end
            )
        partition.extend((start, end, role, True) for start, end, role in override_segments)
        partition.sort(key=lambda item: (item[0], item[1], not item[3], item[2].value))

        spans: list[SemanticTextSpanV1] = []
        cursor = 0
        for start, end, role, forced in partition:
            if cursor < start:
                spans.append(SemanticTextSpanV1(SemanticRole.TEXT, text[cursor:start]))
            spans.append(SemanticTextSpanV1(role, text[start:end], forced=forced))
            cursor = end
        if cursor < len(text):
            spans.append(SemanticTextSpanV1(SemanticRole.TEXT, text[cursor:]))
        if not spans:
            spans.append(SemanticTextSpanV1(SemanticRole.TEXT, text))
        return SemanticParagraphV1(anchor=anchor, spans=tuple(spans))


def _resolved_override_segments(
    *,
    anchor: str,
    text: str,
    overrides: Sequence[TextStyleOverrideV1],
) -> list[tuple[int, int, SemanticRole]]:
    """Resolve exact targets; earlier deterministic overrides own any overlap."""
    targets: list[tuple[int, int, TextStyleOverrideV1]] = []
    for override in overrides:
        if override.paragraph_anchor != anchor:
            continue
        occurrences = term_occurrence_spans(text, override.term)
        if override.occurrence_index >= len(occurrences):
            continue
        start, end = occurrences[override.occurrence_index]
        targets.append((start, end, override))

    # Distinct terms can target overlapping text. Keep this projection deterministic:
    # earlier start wins, then the longer exact target, then lexical override identity.
    targets.sort(
        key=lambda item: (
            item[0],
            -(item[1] - item[0]),
            item[2].term,
            item[2].occurrence_index,
            "" if item[2].role is None else item[2].role.value,
        )
    )
    resolved: list[tuple[int, int, SemanticRole]] = []
    for start, end, override in targets:
        fragments = [(start, end)]
        for occupied_start, occupied_end, _role in resolved:
            fragments = _subtract_interval(fragments, (occupied_start, occupied_end))
        role = SemanticRole.TEXT if override.role is None else override.role
        resolved.extend(
            (fragment_start, fragment_end, role) for fragment_start, fragment_end in fragments
        )
    return sorted(resolved, key=lambda item: (item[0], item[1], item[2].value))


def _subtract_interval(
    fragments: Sequence[tuple[int, int]], blocked: tuple[int, int]
) -> list[tuple[int, int]]:
    """Return the parts of ranges not covered by one interval."""
    blocked_start, blocked_end = blocked
    remaining: list[tuple[int, int]] = []
    for start, end in fragments:
        if start >= blocked_end or end <= blocked_start:
            remaining.append((start, end))
            continue
        if start < blocked_start:
            remaining.append((start, blocked_start))
        if end > blocked_end:
            remaining.append((blocked_end, end))
    return remaining
