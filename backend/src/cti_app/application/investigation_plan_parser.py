"""Tolerant text parser for the canonical ``investigation-plan.v1`` content.

Bridge answers in free text: Markdown, bold labels, numbered or headed leads,
sometimes a fenced JSON object, often a mix of French and English, and rarely
every one of the twelve lead fields.  This module turns that material into
:class:`InvestigationLeadV1` values with a per-field partial result; it never
invents fields and never promotes silence into a plan.

Only an answer that yields at least one identifiable lead can become a plan.
Per ADR-0011 D2, ``unparsed`` stays advisory: :meth:`to_plan` returns ``None``
so the caller records no canonical version.  ``parsed`` means every lead has
the eleven mandatory fields; ``partially_parsed`` means at least one field of
at least one lead is missing.  ``depends_on`` is optional by contract and may
be French or English prose ("Pistes 1 et 2"): only recognised lead references
become dependencies, and a prose condition that names no lead is kept as a
readable precondition instead of refusing the whole plan.

Lead detection is deliberately conservative.  A declared marker ("Piste 2 — …",
"Lead 3 — …") is trusted, while inferred title lines (Markdown headings, bold
lines, numbered items) must carry a plausible, non-narrative title and appear
at the plan's own heading level or inside its declared plan section.  Narrative
sections (orientation, evidence state, competing hypotheses, confidence,
missing information, ordering, stop criteria, new contributions, conclusion)
and prose fragments never become leads: they remain part of the raw observation
and a plan built from headings alone must not materialise empty tasks.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from cti_app.domain.investigation import canonical_json_bytes
from cti_app.domain.investigation_plan import InvestigationLeadV1, InvestigationPlanV1

LEAD_FIELDS: tuple[str, ...] = (
    "title",
    "objective",
    "cti_justification",
    "claim_refs",
    "start_evidence_refs",
    "sample_refs",
    "tools",
    "preconditions",
    "interest",
    "conclusion_criteria",
    "limits",
    "depends_on",
)
_MANDATORY_FIELDS = tuple(name for name in LEAD_FIELDS if name != "depends_on")
_TEXT_FIELDS = frozenset(
    {
        "title",
        "objective",
        "cti_justification",
        "interest",
        "conclusion_criteria",
        "limits",
    }
)
_REF_FIELDS = frozenset(
    {
        "claim_refs",
        "start_evidence_refs",
        "sample_refs",
        "tools",
        "preconditions",
        "depends_on",
    }
)
_ADVISORY_PREFIX = "[UNTRUSTED ADVISORY]"

_FIELD_ALIASES: Mapping[str, tuple[str, ...]] = {
    "title": ("title", "titre", "intitulé", "intitule", "heading"),
    "objective": ("objective", "objectif", "but", "goal", "aim"),
    "cti_justification": (
        "cti justification",
        "justification cti",
        "justification",
        "rationale",
        "cti rationale",
        "valeur cti",
        "cti value",
        "value cti",
        "why",
        "pourquoi",
    ),
    "claim_refs": (
        "claim refs",
        "claim ref",
        "claims",
        "claim",
        "références de claims",
        "references de claims",
        "reference de claims",
        "référence de claims",
        "affirmations",
        "claim references",
    ),
    "start_evidence_refs": (
        "start evidence refs",
        "start evidence references",
        "start refs",
        "starting refs",
        "starting evidence",
        "preuves de départ",
        "preuves de depart",
        "observations de départ",
        "observations de depart",
        "références de preuve de départ",
        "references de preuve de depart",
        "evidence refs",
        "evidence references",
        "evidence",
        "preuves initiales",
        "preuves",
        "preuve",
    ),
    "sample_refs": (
        "sample refs",
        "samples",
        "sample",
        "sample hashes",
        "échantillons",
        "echantillons",
        "échantillon",
        "echantillon",
        "hashes",
        "hash",
    ),
    "tools": ("tools", "tool", "outils", "outil", "tooling", "outils prévus", "outils prevus"),
    "preconditions": (
        "preconditions",
        "préconditions",
        "conditions préalables",
        "conditions prealables",
        "prerequis",
        "prérequis",
    ),
    "interest": (
        "interest",
        "intérêt",
        "interet",
        "priority",
        "priorité",
        "priorite",
        "value",
        "valeur",
    ),
    "conclusion_criteria": (
        "conclusion criteria",
        "critères de conclusion",
        "criteres de conclusion",
        "critère de conclusion",
        "critere de conclusion",
        "success criteria",
        "critères de succès",
        "criteres de succes",
        "critères de réussite",
        "criteres de reussite",
        "critères d'arrêt",
        "criteres d'arret",
        "critère d'arrêt",
        "critere d'arret",
        "stop criteria",
        "stopping criteria",
        "done when",
    ),
    "limits": (
        "limits",
        "limit",
        "limites",
        "limite",
        "limitations",
        "risks",
        "risques",
        "limites et risques",
        "constraints",
        "contraintes",
    ),
    "depends_on": (
        "depends on",
        "dependencies",
        "dependances",
        "dépendances",
        "dépend de",
        "depend de",
        "after",
        "après",
        "apres",
        "prerequisites",
    ),
}
_LEAD_ID_ALIASES = frozenset({"lead id", "leadid", "id", "identifiant", "piste id"})

_DOCUMENT_TITLES = frozenset(
    {
        "analyse",
        "analysis",
        "answer",
        "contexte",
        "context",
        "introduction",
        "investigation plan",
        "leads",
        "notes",
        "pistes",
        "plan",
        "plan d'investigation",
        "plan d investigation",
        "plan proposé",
        "plan propose",
        "priorités",
        "priorites",
        "proposal",
        "proposition",
        "proposed plan",
        "réponse",
        "reponse",
        "remarks",
        "résumé",
        "resume",
        "summary",
        "synthèse",
        "synthese",
    }
)

_CLAIM_RE = re.compile(r"(?i)\b(?:S\d+P\d+(?:\.\d+)?|L\d+(?:\.\d+)?|T\d+)\b")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HASH_RE = re.compile(r"\b(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})\b", re.I)

# Narrative sections are never leads, even when they are headings that carry
# labelled-looking prose.  Patterns are matched against ``_label_key`` output,
# so they are casefolded and stripped of Markdown emphasis.
_NARRATIVE_SECTION_RE = re.compile(
    r"(?i)^(?:"
    r"orientation\b"
    r"|(?:état|etat)\b[^.:;!?]{0,80}\bpreuves?\b"
    r"|hypothèses?\b|hypotheses?\b"
    r"|niveau de confiance\b"
    r"|informations? manquantes?\b|missing information\b"
    r"|ordonnancement\b|priorisation\b|roadmap\b|planification\b|scheduling\b"
    r"|critères? d['\u2019 ]arrêt\b|criteres? d['\u2019 ]arret\b"
    r"|stop(?:ping)? criteria\b"
    r"|contributions?\b[^.:;!?]{0,80}\bnouvelles?\b|new contributions?\b"
    r"|conclusion\b|synthèse\b|synthese\b|summary\b|synthesis\b"
    r"|résumé\b|resume\b"
    r"|plan d['\u2019 ]investigation\b|investigation plan\b"
    r"|une?\s+distinction\b"
    r"|introduction\b|contexte\b|context\b|notes?\b|remarks?\b"
    r")"
)
_WORD_RE = re.compile(r"[0-9A-Za-zÀ-ÖØ-öø-ÿ]+(?:['\u2019\-][0-9A-Za-zÀ-ÖØ-öø-ÿ]+)*")
_TRAILING_CONNECTORS = frozenset(
    {
        "de",
        "du",
        "des",
        "et",
        "ou",
        "à",
        "au",
        "aux",
        "pour",
        "par",
        "sur",
        "sous",
        "avec",
        "sans",
        "dans",
        "the",
        "of",
        "and",
        "or",
        "to",
        "for",
        "with",
        "in",
        "on",
        "by",
        "from",
    }
)
# A title that opens with a lowercase function word is a prose fragment, not a
# lead ("de corrélation, pas nécessairement …").
_LEADING_CONNECTORS = _TRAILING_CONNECTORS | frozenset(
    {"la", "le", "les", "un", "une", "en", "l", "a", "an", "ce", "ces", "cette", "these", "this"}
)

# A plan section bounds lead detection: within it only its own sub-elements are
# candidates; outside it nothing starts a lead.
_PLAN_SECTION_RE = re.compile(
    r"(?i)^(?:"
    r"plan d['\u2019 ]?investigation(?: prioris[ée]e?)?"
    r"|plan d['\u2019 ]?enqu[êe]te"
    r"|plan propos[ée]e?"
    r"|plan prioris[ée]e?"
    r"|proposed plan"
    r"|proposed investigation plan"
    r"|investigation plan"
    r"|pistes?(?: propos[ée]es?)?"
    r"|leads?(?: propos[ée]s?)?"
    r"|axes?(?: d['\u2019 ]?investigation)?"
    r"|investigation leads?"
    r"|investigation prioris[ée]e?"
    r"|prioritized investigation(?: plan)?"
    r")(?:\b|$)"
)
_PLURAL_PLAN_WORDS = frozenset({"pistes", "leads", "axes"})

# French/English plan labels use typographic separators (en dash, em dash,
# fullwidth colon). Named escapes keep this source ASCII while the compiled
# patterns still match them.
_EN_DASH = "\N{EN DASH}"
_EM_DASH = "\N{EM DASH}"
_FULLWIDTH_COLON = "\N{FULLWIDTH COLON}"
_DASH_CHARS = _EN_DASH + _EM_DASH
_FIELD_SEPARATOR_CHARS = ":" + _FULLWIDTH_COLON + "="
_FIELD_LINE_RE = re.compile(
    r"^(?P<label>.{1,80}?)\s*(?:["
    + _FIELD_SEPARATOR_CHARS
    + r"]|\s["
    + _DASH_CHARS
    + r"]\s)\s*(?P<value>.*)$"
)
_INLINE_FIELD_SPLIT_RE = re.compile(
    r"\s+[|;·]\s+(?=[^|;·]{2,60}?\s*(?:["
    + _FIELD_SEPARATOR_CHARS
    + r"]|\s["
    + _DASH_CHARS
    + r"]\s))"
)


_LEAD_MARKER_RE = re.compile(
    r"(?i)^(?:lead|piste|axe|étape|etape|step|task|tâche|tache)\s*[-_:#]?\s*"
    r"(?P<marker>[0-9]{1,2}[a-z]?|[a-z])\b\s*(?:[-" + _DASH_CHARS + r":.)]\s*)?(?P<title>.*)$"
)
_NUMBERED_HEADING_RE = re.compile(r"^(?P<number>\d{1,2})[.)]\s+(?P<title>.+)$")
_MARKDOWN_HEADING_RE = re.compile(r"^\s{0,3}(?P<hashes>#{1,6})\s+(?P<content>.*?)\s*#*\s*$")
_BOLD_LINE_RE = re.compile(r"^\s*(?:\*\*|__)(?P<content>.+?)(?:\*\*|__)\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\(?\d{1,2}[.)])\s+")
_MARKDOWN_CHARS = re.compile(r"[*_`]")


class PlanTextParseStatus(StrEnum):
    PARSED = "parsed"
    PARTIALLY_PARSED = "partially_parsed"
    UNPARSED = "unparsed"


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedLeadStatusV1:
    """Per-lead field coverage, so a partial plan is auditable field by field."""

    lead_id: str | None
    title: str
    present_fields: tuple[str, ...]
    missing_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class InvestigationPlanParseResultV1:
    parse_status: PlanTextParseStatus
    leads: tuple[InvestigationLeadV1, ...]
    lead_statuses: tuple[ParsedLeadStatusV1, ...]
    reason: str | None = None

    def to_plan(self, *, investigation_id: UUID, version: int) -> InvestigationPlanV1 | None:
        """Build canonical content, or ``None`` when the answer stayed advice."""
        if self.parse_status is PlanTextParseStatus.UNPARSED or not self.leads:
            return None
        return InvestigationPlanV1(
            investigation_id=investigation_id,
            version=version,
            leads=self.leads,
        )


def _label_key(value: str) -> str:
    normalized = _MARKDOWN_CHARS.sub("", value)
    normalized = re.sub(r"[\s_\-]+", " ", normalized.casefold()).strip()
    return normalized.strip(" .:" + _FULLWIDTH_COLON + _DASH_CHARS)


_FIELD_BY_ALIAS: dict[str, str] = {
    alias: field_name
    for field_name, aliases in _FIELD_ALIASES.items()
    for alias in (_label_key(alias) for alias in (field_name, *aliases))
}


def _clean_text(value: str) -> str:
    normalized = re.sub(r"^[\s\-" + _DASH_CHARS + r":•]+", "", value.strip())
    normalized = re.sub(r"^(?:\*\*|__|`|\*|_)+", "", normalized)
    normalized = re.sub(r"(?:\*\*|__|`|\*|_)+$", "", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.strip("\"'")


def _clean_ref_text(value: str) -> str:
    """Strip bullets and surrounding emphasis without altering identifiers."""
    normalized = re.sub(r"^[\s\-" + _DASH_CHARS + r":•]+", "", value.strip())
    normalized = re.sub(r"^(?:\*\*|__|`)+|(?:\*\*|__|`)+$", "", normalized)
    return normalized.strip().strip("\"'")


_TABLE_SEPARATOR_CELL_RE = re.compile(r"^:?-{2,}:?$")


def _table_field_rows(line: str) -> list[tuple[str, str]] | None:
    """Return labelled ``(field, value)`` cells for a Markdown table row.

    ``None`` means the line is not a table row; an empty list means it is table
    syntax that carries no field (header or ``|---|`` separator).  Only the
    first cell is interpreted as a label, which is the shape Bridge uses for
    per-lead field tables.
    """
    stripped = line.strip()
    if not stripped.startswith("|") or not stripped.endswith("|"):
        return None
    cells = [cell.strip() for cell in stripped[1:-1].split("|")]
    non_empty = [cell.replace(" ", "") for cell in cells if cell]
    if non_empty and all(_TABLE_SEPARATOR_CELL_RE.fullmatch(cell) for cell in non_empty):
        return []
    if not cells:
        return []
    field_name = _FIELD_BY_ALIAS.get(_label_key(cells[0]))
    if field_name is None:
        return []
    value = " | ".join(cell for cell in cells[1:] if cell).strip()
    if not value:
        return []
    return [(field_name, value)]


def _match_field_line(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if stripped.startswith("#"):
        stripped = re.sub(r"^#{1,6}\s+", "", stripped)
    stripped = _BULLET_RE.sub("", stripped, count=1)
    if not stripped:
        return None
    match = _FIELD_LINE_RE.match(stripped)
    if match is not None:
        field_name = _FIELD_BY_ALIAS.get(_label_key(match.group("label")))
        if field_name is not None:
            return field_name, match.group("value").strip()
    key = _label_key(stripped)
    field_name = _FIELD_BY_ALIAS.get(key)
    if field_name is not None and len(stripped) <= 80:
        return field_name, ""
    return None


def _split_inline_fields(value: str) -> list[tuple[str | None, str]]:
    if not re.search(r"\s[|;·]\s", value):
        return [(None, value)]
    parts = _INLINE_FIELD_SPLIT_RE.split(value)
    segments: list[tuple[str | None, str]] = []
    for part in parts:
        matched = _match_field_line(part)
        if matched is not None:
            segments.append(matched)
        else:
            segments.append((None, part))
    return segments


def _split_ref_values(field_name: str, value: str) -> list[str]:
    cleaned = _clean_ref_text(value)
    if not cleaned:
        return []
    if field_name == "claim_refs":
        claims = _CLAIM_RE.findall(cleaned)
        if claims:
            return list(dict.fromkeys(claims))
    if field_name in {"start_evidence_refs", "sample_refs"}:
        references = _UUID_RE.findall(cleaned) + _HASH_RE.findall(cleaned)
        if references:
            return list(dict.fromkeys(references))
    if field_name == "tools":
        parts = [token for part in re.split(r"[,;·]", cleaned) if (token := _clean_ref_text(part))]
        if len(parts) == 1:
            tokens = parts[0].split()
            if len(tokens) > 1 and all(
                re.fullmatch(r"[A-Za-z][\w.-]*[._][\w.-]*", token) for token in tokens
            ):
                return list(dict.fromkeys(tokens))
        return list(dict.fromkeys(parts))
    if field_name == "depends_on":
        parts = [part.strip() for part in re.split(r"[,;·]", cleaned) if part.strip()]
        return list(dict.fromkeys(parts))
    parts = [part.strip() for part in re.split(r"[,;·]", cleaned) if part.strip()]
    return list(dict.fromkeys(parts))


@dataclass(slots=True)
class _MutableLead:
    ordinal: int
    lead_id: str | None
    title: str
    values: dict[str, list[str]] = field(default_factory=dict)

    def add(self, field_name: str, value: str) -> None:
        if field_name == "title":
            cleaned = _clean_text(value)
            if cleaned and not self.title:
                self.title = cleaned
            return
        if field_name in _REF_FIELDS:
            self.values.setdefault(field_name, []).extend(_split_ref_values(field_name, value))
            return
        cleaned = _clean_text(value)
        if cleaned:
            self.values.setdefault(field_name, []).append(cleaned)


def _strip_advisory_prefix(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    while lines and (
        not lines[0].strip() or lines[0].strip().casefold() == _ADVISORY_PREFIX.casefold()
    ):
        lines.pop(0)
    return "\n".join(lines)


def _title_from_heading(text: str) -> str:
    return _clean_text(text).strip(" :-" + _DASH_CHARS)


def _lead_heading(text: str) -> tuple[str | None, str] | None:
    cleaned = _title_from_heading(text)
    if not cleaned:
        return None
    marker = _LEAD_MARKER_RE.match(cleaned)
    if marker is not None:
        lead_id = f"lead-{marker.group('marker').casefold()}"
        title = marker.group("title").strip(" :-" + _DASH_CHARS)
        return lead_id, title or cleaned
    numbered = _NUMBERED_HEADING_RE.match(cleaned)
    if numbered is not None:
        title = numbered.group("title").strip()
        words = [word for word in re.split(r"\s+", title) if word]
        if len(words) >= 2 or "*" in text or "_" in text:
            return f"lead-{numbered.group('number')}", title
    return None


def _is_narrative_section_title(title: str) -> bool:
    key = _label_key(title)
    if not key or key in _DOCUMENT_TITLES:
        return True
    return _NARRATIVE_SECTION_RE.match(key) is not None


def _is_plausible_lead_title(title: str) -> bool:
    """Reject ratios, fragments, one-word labels and narrative section titles."""
    cleaned = _clean_text(title)
    if not cleaned or _is_narrative_section_title(cleaned):
        return False
    if re.fullmatch(r"[\d\s/:.,%()\-]+", cleaned) is not None:
        return False
    if ":" in cleaned or _FULLWIDTH_COLON in cleaned:
        # "Hypothèse A : …" is a label or a sentence, not a lead title.
        return False
    words = _WORD_RE.findall(cleaned)
    useful = [word for word in words if sum(char.isalpha() for char in word) >= 2]
    if len(useful) < 3:
        return False
    first_word = words[0] if words else ""
    if first_word[:1].islower() and first_word.casefold() in _LEADING_CONNECTORS:
        return False
    if cleaned[-1] in ".,;:":
        return False
    if words and words[-1].casefold() in _TRAILING_CONNECTORS:
        return False
    return True


@dataclass(frozen=True, slots=True)
class _TitleLine:
    kind: str
    raw: str
    title: str
    level: int | None = None


def _classify_title_content(
    content: str, *, level: int | None, plain_kind: str
) -> _TitleLine | None:
    cleaned = _title_from_heading(content)
    if not cleaned:
        return None
    matched = _lead_heading(cleaned)
    if matched is not None:
        if _LEAD_MARKER_RE.match(cleaned) is not None:
            return _TitleLine("marker", cleaned, matched[1] or cleaned, level)
        return _TitleLine("numbered", cleaned, matched[1], level)
    return _TitleLine(plain_kind, cleaned, cleaned, level)


def _title_line(line: str) -> _TitleLine | None:
    markdown = _MARKDOWN_HEADING_RE.match(line)
    if markdown is not None:
        content = markdown.group("content")
        if _match_field_line(content) is not None:
            return None
        return _classify_title_content(
            content, level=len(markdown.group("hashes")), plain_kind="heading"
        )
    bold = _BOLD_LINE_RE.match(line)
    if bold is not None:
        content = bold.group("content")
        if _match_field_line(content) is not None:
            return None
        cleaned = _title_from_heading(content)
        if not cleaned or len(cleaned) > 160:
            return None
        return _classify_title_content(cleaned, level=None, plain_kind="bold")
    return None


def _plain_title_line(line: str, *, previous_blank: bool) -> _TitleLine | None:
    """Classify unmarked title-like lines (declared markers, numbered items)."""
    cleaned = _title_from_heading(line)
    if not cleaned:
        return None
    if _LEAD_MARKER_RE.match(cleaned) is not None:
        matched = _lead_heading(cleaned)
        if matched is None:
            return None
        return _TitleLine("marker", cleaned, matched[1] or cleaned)
    if previous_blank and _NUMBERED_HEADING_RE.match(cleaned) is not None:
        matched = _lead_heading(cleaned)
        if matched is not None:
            return _TitleLine("numbered", cleaned, matched[1])
    return None


def _is_plan_section_heading(content: str) -> bool:
    cleaned = _title_from_heading(content)
    key = _label_key(cleaned)
    if not key:
        return False
    if key == "plan":
        return True
    marker = _LEAD_MARKER_RE.match(cleaned)
    if marker is not None and key.split()[0] not in _PLURAL_PLAN_WORDS:
        # "Piste 1 — …" / "Lead 3 — …" declares a lead, not a container.
        return False
    return _PLAN_SECTION_RE.match(key) is not None


def _plan_sections(lines: Sequence[str]) -> list[tuple[int, int, int]]:
    """Return ``(start, end, level)`` for each declared plan container."""
    sections: list[tuple[int, int, int]] = []
    for index, line in enumerate(lines):
        markdown = _MARKDOWN_HEADING_RE.match(line)
        if markdown is None or not _is_plan_section_heading(markdown.group("content")):
            continue
        level = len(markdown.group("hashes"))
        end = len(lines)
        for candidate in range(index + 1, len(lines)):
            other = _MARKDOWN_HEADING_RE.match(lines[candidate])
            if other is not None and len(other.group("hashes")) <= level:
                end = candidate
                break
        sections.append((index, end, level))
    return sections


def _inside_plan_section(index: int, sections: Sequence[tuple[int, int, int]]) -> bool:
    return any(start < index < end for start, end, _level in sections)


def _plan_section_lead_level(
    lines: Sequence[str], sections: Sequence[tuple[int, int, int]]
) -> int | None:
    counts: Counter[int] = Counter()
    for start, end, container_level in sections:
        for index in range(start + 1, end):
            markdown = _MARKDOWN_HEADING_RE.match(lines[index])
            if markdown is None:
                continue
            level = len(markdown.group("hashes"))
            if level <= container_level:
                continue
            if _match_field_line(markdown.group("content")) is not None:
                continue
            counts[level] += 1
    if not counts:
        return None
    return max(counts.items(), key=lambda item: (item[1], -item[0]))[0]


def _is_potential_title_line(line: str) -> bool:
    if _MARKDOWN_HEADING_RE.match(line) is not None:
        return True
    if _BOLD_LINE_RE.match(line) is not None and _match_field_line(line) is None:
        return True
    cleaned = _title_from_heading(line)
    if not cleaned:
        return False
    if _LEAD_MARKER_RE.match(cleaned) is not None:
        return True
    return _NUMBERED_HEADING_RE.match(cleaned) is not None and _lead_heading(cleaned) is not None


def _block_has_labeled_field(lines: Sequence[str], index: int, limit: int) -> bool:
    for candidate in range(index + 1, limit):
        line = lines[candidate]
        if not line.strip():
            continue
        if _match_field_line(line) is not None:
            return True
        if _table_field_rows(line):
            return True
        if _is_potential_title_line(line):
            return False
    return False


def _fallback_lead_level(lines: Sequence[str]) -> int | None:
    """Most frequent heading level whose block carries labelled fields."""
    counts: Counter[int] = Counter()
    for index, line in enumerate(lines):
        markdown = _MARKDOWN_HEADING_RE.match(line)
        if markdown is None:
            continue
        if _match_field_line(markdown.group("content")) is not None:
            continue
        level = len(markdown.group("hashes"))
        end = len(lines)
        for candidate in range(index + 1, len(lines)):
            other = _MARKDOWN_HEADING_RE.match(lines[candidate])
            if other is not None and len(other.group("hashes")) <= level:
                end = candidate
                break
        if _block_has_labeled_field(lines, index, end):
            counts[level] += 1
    if any(level >= 2 for level in counts):
        counts = Counter({level: count for level, count in counts.items() if level >= 2})
    if not counts:
        return None
    return max(counts.items(), key=lambda item: (item[1], -item[0]))[0]


def _block_limit(index: int, lines: Sequence[str], sections: Sequence[tuple[int, int, int]]) -> int:
    for start, end, _level in sections:
        if start < index < end:
            return end
    return len(lines)


def _accept_title(
    title_line: _TitleLine,
    *,
    index: int,
    lines: Sequence[str],
    plan_mode: bool,
    lead_level: int | None,
    block_limit: int,
) -> tuple[str | None, str] | None:
    """Return ``(lead_id, title)`` when the line may start a lead."""
    if title_line.kind == "marker":
        matched = _lead_heading(title_line.raw)
        if matched is None:
            return None
        lead_id, title = matched
        if _is_narrative_section_title(title):
            return None
        return lead_id, title or title_line.title
    title = title_line.title
    if title_line.level is not None and lead_level is not None and title_line.level != lead_level:
        return None
    if not _is_plausible_lead_title(title):
        return None
    if (
        not plan_mode
        and title_line.kind in {"bold", "numbered"}
        and not _block_has_labeled_field(lines, index, block_limit)
    ):
        # Without a declared plan section, only a title block that carries at
        # least one labelled field is coherent enough to start a lead.
        return None
    if title_line.kind == "numbered":
        matched = _lead_heading(title_line.raw) or (None, title)
        return matched[0], matched[1] or title
    return None, title


def _json_candidates(text: str) -> list[Any]:
    candidates: list[Any] = []
    for block in re.findall(r"```(?:json)?\s*\n?(.*?)```", text, re.S | re.I):
        parsed = _decode_json(block)
        if parsed is not None:
            candidates.append(parsed)
    decoder = json.JSONDecoder()
    for opener in ("{", "["):
        start = text.find(opener)
        while start != -1:
            try:
                parsed, _end = decoder.raw_decode(text[start:])
            except json.JSONDecodeError:
                start = text.find(opener, start + 1)
                continue
            candidates.append(parsed)
            break
    return candidates


def _decode_json(candidate: str) -> Any:
    stripped = candidate.strip()
    if not stripped:
        return None
    for attempt in (stripped, re.sub(r",\s*([}\]])", r"\1", stripped)):
        try:
            return json.loads(attempt)
        except json.JSONDecodeError:
            continue
    return None


def _json_lead_rows(value: Any) -> list[Mapping[str, Any]] | None:
    if isinstance(value, Mapping):
        for key in ("leads", "pistes", "lead"):
            if key in value and isinstance(value[key], (list, tuple)):
                return [item for item in value[key] if isinstance(item, Mapping)]
        for key in ("plan", "investigation_plan", "proposal", "proposition"):
            if key in value:
                return _json_lead_rows(value[key])
        if any(
            _label_key(str(candidate)) in _FIELD_BY_ALIAS
            or _label_key(str(candidate)) in _LEAD_ID_ALIASES
            for candidate in value
        ):
            return [value]
        return None
    if isinstance(value, (list, tuple)):
        rows = [item for item in value if isinstance(item, Mapping)]
        return rows or None
    return None


def _json_scalar(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _lead_from_json(row: Mapping[str, Any]) -> _MutableLead | None:
    values: dict[str, list[str]] = {}
    lead_id: str | None = None
    title = ""
    for raw_key, raw_value in row.items():
        key = _label_key(str(raw_key))
        if key in _LEAD_ID_ALIASES:
            lead_id = _clean_text(_json_scalar(raw_value)) or None
            continue
        field_name = _FIELD_BY_ALIAS.get(key)
        if field_name is None:
            continue
        if isinstance(raw_value, (list, tuple)):
            entries = [_json_scalar(item) for item in raw_value]
            entries = [entry for entry in entries if entry.strip()]
        else:
            entries = [_json_scalar(raw_value)]
        for entry in entries:
            if not entry.strip():
                continue
            if field_name == "title":
                title = _clean_text(entry) or title
            elif field_name in _REF_FIELDS:
                values.setdefault(field_name, []).extend(_split_ref_values(field_name, entry))
            else:
                cleaned = _clean_text(entry)
                if cleaned:
                    values.setdefault(field_name, []).append(cleaned)
    if not title:
        return None
    return _MutableLead(ordinal=0, lead_id=lead_id, title=title, values=values)


def _mutables_from_json(text: str) -> list[_MutableLead]:
    for candidate in _json_candidates(text):
        rows = _json_lead_rows(candidate)
        if not rows:
            continue
        leads: list[_MutableLead] = []
        for row in rows:
            lead = _lead_from_json(row)
            if lead is not None:
                lead.ordinal = len(leads) + 1
                leads.append(lead)
        if leads:
            return leads
    return []


def _mutables_from_text(text: str) -> list[_MutableLead]:
    lines = text.split("\n")
    sections = _plan_sections(lines)
    plan_mode = bool(sections)
    lead_level = (
        _plan_section_lead_level(lines, sections) if plan_mode else _fallback_lead_level(lines)
    )
    leads: list[_MutableLead] = []
    current: _MutableLead | None = None
    current_field: str | None = None
    previous_blank = True
    for index, raw_line in enumerate(lines):
        line = raw_line.rstrip()
        if not line.strip():
            previous_blank = True
            continue
        if plan_mode and not _inside_plan_section(index, sections):
            # Outside the declared plan, narrative prose never starts a lead.
            current = None
            current_field = None
            previous_blank = False
            continue
        table_fields = _table_field_rows(line)
        if table_fields is not None:
            if current is not None:
                for field_name, table_value in table_fields:
                    current.add(field_name, table_value)
            previous_blank = False
            continue
        matched_field = _match_field_line(line)
        if matched_field is not None:
            field_name, value = matched_field
            if current is None:
                previous_blank = False
                continue
            active = field_name
            for part_index, (inline_field, inline_value) in enumerate(_split_inline_fields(value)):
                if part_index == 0 and inline_field is None:
                    current.add(active, inline_value)
                    continue
                target = inline_field or active
                active = target
                current.add(target, inline_value)
            current_field = active
            previous_blank = False
            continue
        title_line = _title_line(line) or _plain_title_line(
            line, previous_blank=previous_blank or plan_mode
        )
        if title_line is not None:
            block_limit = _block_limit(index, lines, sections) if plan_mode else len(lines)
            accepted = _accept_title(
                title_line,
                index=index,
                lines=lines,
                plan_mode=plan_mode,
                lead_level=lead_level,
                block_limit=block_limit,
            )
            if accepted is not None:
                lead_id, title = accepted
                current = _MutableLead(
                    ordinal=len(leads) + 1,
                    lead_id=_lead_id_from_text(lead_id),
                    title=title,
                )
                leads.append(current)
            else:
                current = None
            current_field = None
            previous_blank = False
            continue
        if current is not None and current_field is not None:
            current.add(current_field, line)
        previous_blank = False
    return leads


def _lead_id_from_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = _clean_ref_text(value)
    return cleaned or None


def normalize_dependency_reference(token: str) -> str:
    cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", _clean_ref_text(token)).strip()
    marker = _LEAD_MARKER_RE.match(cleaned)
    if marker is not None and not marker.group("title").strip(" :-" + _DASH_CHARS):
        return f"lead-{marker.group('marker').casefold()}"
    if re.fullmatch(r"\d{1,2}", cleaned):
        return f"lead-{cleaned}"
    return cleaned


# Bridge writes ``depends_on`` as French or English prose, not identifiers:
# "Piste 1", "Pistes 1 et 2", "Pistes 2, 3 et 7", "lead-2", "Lead 3",
# "piste n°4", "Track/Lead 5".  The optional number sign and separators are
# tolerated so one dependency value may name several leads.  ``(?!\w)`` keeps
# "Piste 123" or a ``lead-<hash>`` task key from being truncated to a lead
# number: it stays an explicit, so unresolvable, reference.
_DEPENDENCY_LEAD_RE = re.compile(
    r"(?i)\b(?:piste|lead|track|axe|étape|etape|step|tâche|tache)s?"
    r"\s*(?:n[°ºo]\s*|#\s*|num[ée]ro\s*)?[-_:#]?\s*"
    r"(?P<list>\d{1,2}(?!\w)(?:\s*(?:,|et|and|&|ou|or|/)\s*"
    r"(?:n[°ºo]\s*)?\d{1,2}(?!\w))*)"
)
_BARE_LEAD_NUMBERS_RE = re.compile(
    r"(?i)^\s*(?P<list>\d{1,2}(?!\w)(?:\s*(?:,|et|and|&|ou|or|/)\s*"
    r"(?:n[°ºo]\s*)?\d{1,2}(?!\w))*)\s*\.?\s*$"
)
# A comma-split dependency list leaves fragments such as "3 et 7." that only
# make sense as a continuation of the previous "Pistes 2" value.
_LEAD_NUMBER_PREFIX_RE = re.compile(
    r"(?i)^\s*(?P<list>\d{1,2}(?!\w)(?:\s*(?:,|et|and|&|ou|or|/)\s*"
    r"(?:n[°ºo]\s*)?\d{1,2}(?!\w))*)"
)
_DEPENDENCY_NUMBER_RE = re.compile(r"\d{1,2}")
# A later plan version may name an existing plan task by its deterministic
# ``task_key``; the parser cannot resolve it (it has no task repository) and
# keeps it verbatim for the materialiser.
_TASK_KEY_REFERENCE_RE = re.compile(r"(?i)^lead-[0-9a-f]{24}$")
_NO_DEPENDENCY_RE = re.compile(
    r"(?i)^(?:aucune?|none|sans|"
    r"no\s+(?:dependency|dependencies|d[ée]pendance|d[ée]pendances))\b"
)
_LEADING_DEPENDENCY_CONNECTOR_RE = re.compile(
    r"(?i)^\s*(?:(?:[,;:.]\s*)|(?:(?:et|and|ou|or)\b\s*))+"
)
_UNRESOLVED_DEPENDENCY_PREFIX = "Dépendance non résolue : "


def dependency_reference_tokens(value: str) -> tuple[str, ...]:
    """Lead references named inside one ``depends_on`` value.

    Returns the normalized ``lead-N`` references in declaration order, an
    empty tuple for an explicit "no dependency" statement and an empty tuple
    for prose that names no lead at all (an environment or availability
    condition).  Only prose that *does* name a lead becomes a dependency, so a
    valid Bridge plan is never refused for describing a condition.
    """
    cleaned = _clean_ref_text(value)
    if not cleaned or _NO_DEPENDENCY_RE.match(cleaned):
        return ()
    numbers = [
        number
        for match in _DEPENDENCY_LEAD_RE.finditer(cleaned)
        for number in _DEPENDENCY_NUMBER_RE.findall(match.group("list"))
    ]
    if not numbers:
        bare = _BARE_LEAD_NUMBERS_RE.match(cleaned)
        if bare is not None:
            numbers = _DEPENDENCY_NUMBER_RE.findall(bare.group("list"))
    return tuple(dict.fromkeys(f"lead-{number}" for number in numbers))


def _dependency_prose_residual(value: str) -> str:
    """The part of one dependency value no lead reference accounted for."""
    cleaned = _clean_ref_text(value)
    if not cleaned or _NO_DEPENDENCY_RE.match(cleaned):
        return ""
    residual = _DEPENDENCY_LEAD_RE.sub(" ", cleaned)
    if residual == cleaned and _BARE_LEAD_NUMBERS_RE.match(cleaned) is not None:
        return ""
    residual = _LEADING_DEPENDENCY_CONNECTOR_RE.sub("", residual)
    residual = re.sub(r"\s+", " ", residual).strip(" ,;:" + _DASH_CHARS)
    return residual if any(char.isalnum() for char in residual) else ""


def _leading_lead_references(value: str) -> tuple[tuple[str, ...], str]:
    """Reconstitute a comma-split list fragment ("3 et 7." after "Pistes 2")."""
    cleaned = _clean_ref_text(value)
    match = _LEAD_NUMBER_PREFIX_RE.match(cleaned)
    if match is None:
        return (), ""
    numbers = _DEPENDENCY_NUMBER_RE.findall(match.group("list"))
    references = tuple(dict.fromkeys(f"lead-{number}" for number in numbers))
    residual = _LEADING_DEPENDENCY_CONNECTOR_RE.sub("", cleaned[match.end() :])
    residual = re.sub(r"\s+", " ", residual).strip(" ,;:" + _DASH_CHARS)
    return references, residual if any(char.isalnum() for char in residual) else ""


def _dependency_target(
    token: str,
    by_lead_id: Mapping[str, _MutableLead],
    by_title: Mapping[str, list[_MutableLead]],
) -> _MutableLead | None:
    target = by_lead_id.get(token.casefold())
    if target is not None:
        return target
    candidates = by_title.get(_label_key(token), [])
    return candidates[0] if len(candidates) == 1 else None


def _append_dependency(
    lead: _MutableLead,
    token: str,
    target: _MutableLead | None,
    tokens: list[str],
) -> bool:
    """Append one reference; return ``True`` when a self-reference is dropped."""
    if target is lead:
        fallback = lead.title if lead.title and lead.title != lead.lead_id else None
        if fallback is not None and fallback not in tokens:
            tokens.append(fallback)
            return False
        return True
    if target is not None:
        value = target.lead_id or target.title
        if value and value not in tokens:
            tokens.append(value)
        return False
    if token not in tokens:
        tokens.append(token)
    return False


def _record_unresolved_dependency_prose(lead: _MutableLead, residual: str) -> None:
    """Preserve a dependency that names no lead as a readable precondition."""
    if not residual:
        return
    entry = f"{_UNRESOLVED_DEPENDENCY_PREFIX}{residual}"
    preconditions = lead.values.setdefault("preconditions", [])
    if entry not in preconditions:
        preconditions.append(entry)


def _resolve_dependencies(
    leads: Sequence[_MutableLead],
) -> tuple[list[list[str]], bool]:
    by_lead_id: dict[str, _MutableLead] = {}
    by_title: dict[str, list[_MutableLead]] = {}
    for lead in leads:
        if lead.lead_id:
            by_lead_id.setdefault(lead.lead_id.casefold(), lead)
        title_key = _label_key(lead.title)
        if title_key:
            by_title.setdefault(title_key, []).append(lead)
    resolved: list[list[str]] = []
    dropped_self_dependency = False
    for lead in leads:
        tokens: list[str] = []
        previous_value_named_leads = False
        for raw in lead.values.get("depends_on", ()):
            references = dependency_reference_tokens(raw)
            residual = _dependency_prose_residual(raw) if references else ""
            if not references and previous_value_named_leads:
                references, residual = _leading_lead_references(raw)
            if references:
                for reference in references:
                    target = _dependency_target(reference, by_lead_id, by_title)
                    if _append_dependency(lead, reference, target, tokens):
                        dropped_self_dependency = True
                _record_unresolved_dependency_prose(lead, residual)
                previous_value_named_leads = True
                continue
            token = normalize_dependency_reference(raw)
            target = _dependency_target(token, by_lead_id, by_title)
            previous_value_named_leads = target is not None
            if target is None:
                if _TASK_KEY_REFERENCE_RE.match(token):
                    if token not in tokens:
                        tokens.append(token)
                    continue
                _record_unresolved_dependency_prose(lead, _dependency_prose_residual(raw))
                continue
            if _append_dependency(lead, token, target, tokens):
                dropped_self_dependency = True
        resolved.append(tokens)
    return resolved, dropped_self_dependency


def _lead_status(lead: InvestigationLeadV1, present: frozenset[str]) -> ParsedLeadStatusV1:
    missing = tuple(name for name in _MANDATORY_FIELDS if name not in present)
    return ParsedLeadStatusV1(
        lead_id=lead.lead_id,
        title=lead.title,
        present_fields=tuple(name for name in LEAD_FIELDS if name in present),
        missing_fields=missing,
    )


def _finalize(
    mutables: Sequence[_MutableLead],
) -> tuple[tuple[InvestigationLeadV1, ...], tuple[ParsedLeadStatusV1, ...], str | None]:
    structural_issue = False
    prepared_leads: list[tuple[_MutableLead, str, str | None]] = []
    seen_lead_ids: set[str] = set()
    for mutable in mutables:
        title = _clean_text(mutable.title)
        lead_id = mutable.lead_id
        if lead_id is not None:
            if lead_id.casefold() in seen_lead_ids:
                lead_id = None
                structural_issue = True
            else:
                seen_lead_ids.add(lead_id.casefold())
        if not title:
            title = lead_id or ""
        if not title:
            structural_issue = True
            continue
        prepared_leads.append((mutable, title, lead_id))

    # Resolution may append an unresolved prose dependency to ``preconditions``,
    # so it must run before the field values are materialised.
    dependencies, dropped_self = _resolve_dependencies(
        [mutable for mutable, _title, _lead_id in prepared_leads]
    )
    structural_issue = structural_issue or dropped_self

    leads: list[InvestigationLeadV1] = []
    statuses: list[ParsedLeadStatusV1] = []
    identities: set[tuple[Any, ...]] = set()
    for (mutable, title, lead_id), depends_on in zip(prepared_leads, dependencies, strict=True):
        values: dict[str, Any] = {"title": title, "lead_id": lead_id}
        present: set[str] = {"title"}
        for field_name in LEAD_FIELDS:
            if field_name == "title":
                continue
            raw_values = mutable.values.get(field_name, [])
            if not raw_values:
                continue
            if field_name in _REF_FIELDS:
                deduped = tuple(dict.fromkeys(item for item in raw_values if item.strip()))
                values[field_name] = deduped
                if deduped:
                    present.add(field_name)
            else:
                joined = " ".join(item for item in raw_values if item.strip()).strip()
                values[field_name] = joined
                if joined:
                    present.add(field_name)
        values["depends_on"] = tuple(depends_on)
        if depends_on:
            present.add("depends_on")
        try:
            lead = InvestigationLeadV1(
                title=values["title"],
                objective=values.get("objective", ""),
                cti_justification=values.get("cti_justification", ""),
                claim_refs=values.get("claim_refs", ()),
                start_evidence_refs=values.get("start_evidence_refs", ()),
                sample_refs=values.get("sample_refs", ()),
                tools=values.get("tools", ()),
                preconditions=values.get("preconditions", ()),
                interest=values.get("interest", ""),
                conclusion_criteria=values.get("conclusion_criteria", ""),
                limits=values.get("limits", ""),
                depends_on=values.get("depends_on", ()),
                lead_id=values.get("lead_id"),
            )
        except (TypeError, ValueError):
            structural_issue = True
            continue
        if lead.identity_key in identities:
            structural_issue = True
            continue
        identities.add(lead.identity_key)
        leads.append(lead)
        statuses.append(_lead_status(lead, frozenset(present)))

    if structural_issue:
        reason = "some leads were deduplicated or could not be built"
    else:
        reason = None
    return tuple(leads), tuple(statuses), reason


def parse_investigation_plan_text(text: str) -> InvestigationPlanParseResultV1:
    """Parse Bridge's free-form answer; never raises on unstructured prose."""
    if not isinstance(text, str):
        raise TypeError("plan text must be a string")
    normalized = _strip_advisory_prefix(text)
    mutables = _mutables_from_json(normalized)
    if not mutables:
        mutables = _mutables_from_text(normalized)
    leads, statuses, reason = _finalize(mutables)
    if not leads:
        return InvestigationPlanParseResultV1(
            parse_status=PlanTextParseStatus.UNPARSED,
            leads=(),
            lead_statuses=(),
            reason="no identifiable lead",
        )
    complete = all(not status.missing_fields for status in statuses)
    if complete and reason is None:
        parse_status = PlanTextParseStatus.PARSED
    else:
        parse_status = PlanTextParseStatus.PARTIALLY_PARSED
    return InvestigationPlanParseResultV1(
        parse_status=parse_status,
        leads=leads,
        lead_statuses=statuses,
        reason=reason,
    )


def plan_lead_identity_bytes(lead: InvestigationLeadV1) -> bytes:
    """The E10 ``lead_identity`` bytes used by the deterministic task key."""
    identity = lead.identity_key
    if identity[0] == "lead_id":
        return str(identity[1]).encode("utf-8")
    _kind, title, start_refs, sample_refs = identity
    return canonical_json_bytes(
        {
            "start_evidence_refs": list(sorted(start_refs)),
            "sample_refs": list(sorted(sample_refs)),
            "title": title,
        }
    )
