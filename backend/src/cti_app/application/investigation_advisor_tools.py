"""Bounded, non-authoritative Bridge consultations for operator-led cases.

The host retains its existing Bridge transport; the v4 parser is local and makes
no egress calls.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import math
import re
import time
import traceback
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from cti_app.application.advisor_checkpoint import derive_advisor_consult_status
from cti_app.application.advisor_contracts import (
    ADVISOR_RESPONSE_SCHEMA_V3,
    ADVISOR_SOURCE_PARSER_VERSION,
    extract_json_object,
    parse_typed_advisor_response,
)
from cti_app.application.advisor_dossier import (
    AdvisorDossier,
    _measurement_explicitly_targeted,
    _sample_disclosure_restriction_sources,
    _terms,
    advisor_preflight_context_gaps,
    build_advisor_dossier,
    evaluate_advisor_evidence_preflight,
    extract_content_excerpts,
)
from cti_app.application.advisor_prompt import (
    _humanize_advisor_label,
    render_advisor_prompt,
)
from cti_app.application.advisor_semantic_parser import (
    ADVISOR_RESPONSE_SCHEMA_V4,
    ADVISOR_SOURCE_PARSER_VERSION_V4,
    parse_advisor_semantic_response,
)
from cti_app.application.advisor_wire import (
    advisor_wire_aliases,
    parse_advisor_wire,
)
from cti_app.application.bridge_investigator import (
    InvestigationTurnTransport,
    TurnSubmission,
    TurnSubmissionStatus,
    submit_bridge_consultation_once,
)
from cti_app.application.content_pivot_candidates import (
    ContentPatternMeasurement,
    _typed_measurements,
    verify_content_pattern_candidates,
)
from cti_app.application.evidence_recorder import ProductionEvidenceRecorder
from cti_app.application.external_effects import (
    RESTRICTED_SAMPLE_PROMPT_AUDIT_NOTE,
    VIRUSTOTAL_OBSERVATION_SOURCE,
    BridgeVTFileReportHashes,
    RestrictedSampleInventoryUnavailable,
    RestrictedSamplePromptLeak,
    advisor_disclosure_policy,
    prompt_leaks_restricted,
    redact_restricted_prompt,
    resolve_bridge_vt_file_report_hashes,
    restricted_sample_identifiers,
)
from cti_app.application.investigation_consultations import MAX_CONSULTATION_RESPONSE_BYTES
from cti_app.application.investigation_persistence import InvestigationTaskLockBusyError
from cti_app.application.investigation_service import InvestigationService
from cti_app.application.investigation_tools import (
    ToolConfidentiality,
    ToolDefinition,
    ToolEffect,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
    _authorize_framework_refusal_proof_adapter,
    validate_json_schema,
)
from cti_app.application.operator_tool_invocation import _require_safe_operator_payload
from cti_app.application.opinion_note_proposals import NoteProposalError
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.application.publication_secret_guard import (
    JsonPathKey,
    PublicationSecretFinding,
    configured_operational_secret_values,
    contains_operational_secrets,
    redact_explicit_operational_secrets,
    redact_operational_secrets_with_findings,
    safe_json_path,
)
from cti_app.application.research_context_builder import ArticleSnapshotPort
from cti_app.config import Settings
from cti_app.domain.analyst_opinion import (
    OpinionBlockType,
    investigation_opinion_id,
    render_implant_materials_text,
)
from cti_app.domain.errors import BlobIntegrityError
from cti_app.domain.external_effects import EvidenceReference
from cti_app.domain.investigation import (
    BudgetDimension,
    BudgetReservation,
    BudgetReservationStatus,
    EvidenceKind,
    EvidenceObservation,
    FrameworkPreSubmissionProof,
    InvestigationEnvelope,
    ToolInvocationStatus,
    canonical_json_bytes,
    thaw_json,
)

_DOCUMENTED_PROTOCOL_FACT_LIMIT = 48
_EDITORIAL_CONSULTATION_TYPES = frozenset({"draft_text", "review_text"})
_SAMPLE_HASH_OBJECT_TYPES = frozenset({"sample", "file", "sample_observation", "sha256"})
ADVISOR_TOOL_NAME = "advisor.consult"
ADVISOR_RESPONSE_SOURCE = "advisor.consult.response"
ADVISOR_SCHEMA_VERSION = "advisor-consult.v1"
ADVISOR_REPARSE_TOOL_NAME = "advisor.reparse"
ADVISOR_REPARSE_SCHEMA_VERSION = "advisor-reparse.v1"
ADVISOR_OPERATOR_TOOL_NAMES = frozenset({ADVISOR_TOOL_NAME, ADVISOR_REPARSE_TOOL_NAME})
_UUID = re.compile(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _vt_file_report_has_unconfirmed_marker(payload: object) -> bool:
    if not isinstance(payload, Mapping):
        return False
    status = payload.get("status")
    return (
        payload.get("external_effect_unconfirmed") is True
        or payload.get("needs_review") is True
        or payload.get("adapter_output_archived") is False
        or (isinstance(status, str) and status.casefold() in {"needs_review", "unconfirmed"})
    )


_UUID_REFERENCE_IN_QUESTION = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)
_UUID_OBSERVATION_REFERENCE_IN_QUESTION = re.compile(
    r"(?i)\b(?:observation|evidence|référence|reference|ref)\s*[:=#]?\s*"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b"
)
_UUID_FINDING_REFERENCE_IN_QUESTION = re.compile(
    r"(?i)\bfinding\s*[:=#]?\s*"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b"
)
_ARTICLE_CLAIM_TOKEN_CANDIDATE = re.compile(r"\b(?:S\d+P\d+(?:\.\d+)?|L\d+(?:\.\d+)?|T\d+)\b", re.I)
_ARTICLE_CLAIM_ID = re.compile(
    r"(?i)\b(?:S[1-9]\d*P[1-9]\d*(?:\.[1-9]\d*)?|L[1-9]\d*(?:\.[1-9]\d*)?|T[1-9]\d*)\b"
)
ADVISOR_RESPONSE_SCHEMA_V2 = "advisor-response.v2"
ADVISOR_RESPONSE_SCHEMA = ADVISOR_RESPONSE_SCHEMA_V2
_TYPED_CONSULTATION_TYPES = frozenset(
    {"draft_text", "review_text", "yara_draft", "suricata_draft", "figure_plan"}
)
# ADR-0011 D9: interpretation/critique are accepted untyped consultations.
ACCEPTED_CONSULTATION_TYPES = frozenset(
    {
        "plan_investigation",
        "pivot_strategy",
        "yara_draft",
        "review_text",
        "draft_text",
        "suricata_draft",
        "figure_plan",
        "interpretation",
        "critique",
    }
)
_OPTIONAL_FIELD_CONSULTATIONS: Mapping[str, frozenset[str]] = {
    "opinion_id": frozenset({"review_text"}),
    "opinion_version": frozenset({"review_text"}),
    "form": frozenset({"draft_text", "review_text"}),
    "anchor": frozenset({"draft_text", "review_text"}),
    "block_type": frozenset({"draft_text", "review_text"}),
    "assertions": frozenset({"draft_text"}),
    "finding_refs": frozenset({"draft_text", "figure_plan", "interpretation", "critique"}),
}


def _supported_optional_fields(consultation_type: str) -> frozenset[str]:
    """The editorial fields a consultation type may target (D9)."""
    return frozenset(
        field
        for field, supported_types in _OPTIONAL_FIELD_CONSULTATIONS.items()
        if consultation_type in supported_types
    )


MAX_ADVISOR_TOOL_SECONDS = 3_600
# Verify each complete quarantine blob; there is no sample-fragment byte cap.
# Keep and strengthen the prior admission floor by deriving it from the Bridge
# phase envelope: maximum paced wait + connect + capabilities + the larger of
# the archive timeout and the 35s advisor preparation/scheduling margin. This
# covers the bounded phases inside the transport and preserves extra room for
# local dossier and prompt preparation. Configured phase limits can only raise it.
DEFAULT_ADVISOR_PACING_SECONDS = 20
DEFAULT_ADVISOR_CONNECT_SECONDS = 3
DEFAULT_ADVISOR_CAPABILITIES_SECONDS = 2
DEFAULT_ADVISOR_ARCHIVE_SECONDS = 60
MIN_ADVISOR_PREPARATION_MARGIN_SECONDS = 35
_SECRET = re.compile(
    r"(?i)\b(api[_ -]?key|private[_ -]?key|access[_ -]?token|client[_ -]?secret|"
    r"authorization|credential|password|secret)\s*[:=]\s*[^\s,;]+"
)
_REDACTED_SECRET = "[clé masquée]"


logger = logging.getLogger(__name__)

_REFERENCE_PAYLOAD_CACHE_ENTRIES = 48
_REFERENCE_ANSWER_CACHE_ENTRIES = 50_000


def _requested_observation_ids(question: str) -> tuple[UUID, ...]:
    return tuple(
        dict.fromkeys(
            UUID(value) for value in _UUID_OBSERVATION_REFERENCE_IN_QUESTION.findall(question)
        )
    )


def _requested_uuid_references(question: str) -> tuple[UUID, ...]:
    return tuple(
        dict.fromkeys(UUID(value) for value in _UUID_REFERENCE_IN_QUESTION.findall(question))
    )


def _requested_finding_ids(question: str) -> tuple[UUID, ...]:
    return tuple(
        dict.fromkeys(
            UUID(value) for value in _UUID_FINDING_REFERENCE_IN_QUESTION.findall(question)
        )
    )


def _sanitize_malformed_claim_tokens(question: str) -> tuple[str, tuple[str, ...]]:
    valid_tokens = {item.casefold() for item in _ARTICLE_CLAIM_ID.findall(question)}
    ignored: list[str] = []

    def replace_token(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.casefold() in valid_tokens:
            return token
        ignored.append(token)
        return ""

    return _ARTICLE_CLAIM_TOKEN_CANDIDATE.sub(replace_token, question), tuple(ignored)


def _safe_ignored_advisor_field(value: object) -> str:
    field = str(value)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", field) is None:
        return "<invalid-field-name>"
    if re.search(r"(?i)(?:api[_ -]?key|token|password|secret|credential|authorization)", field):
        return "<sensitive-field>"
    return field


def _valid_optional_advisor_field(field: str, value: object) -> bool:
    if field == "opinion_id":
        return isinstance(value, str) and _UUID.fullmatch(value) is not None
    if field == "opinion_version":
        return type(value) is int and value >= 1
    if field == "form":
        return isinstance(value, str) and value in {"body", "analyst_note"}
    if field == "anchor":
        return isinstance(value, str) and 0 < len(value) <= 128
    if field == "block_type":
        return isinstance(value, str) and value in {item.value for item in OpinionBlockType}
    return True


# F4-D B2: a human consultation may carry the context of *its own* task.
# The field is ids, hashes and bounded titles only -- never a second free-form
# dossier -- and it is described to Bridge as non-evidence.
# A caller that sanitised the context before invocation (the human routes, so
# the outer operator payload veto sees no credential) passes the resulting
# omission warnings here; they are merged into the observable input warnings.
TASK_CONTEXT_WARNINGS_ARGUMENT = "task_context_warnings"
MAX_TASK_CONTEXT_TEXT_CHARS = 2_000
MAX_TASK_CONTEXT_LABEL_CHARS = 256
MAX_TASK_CONTEXT_REF_CHARS = 256
MAX_TASK_CONTEXT_REFS = 64
MAX_TASK_CONTEXT_RESULT_REFS = 32
MAX_TASK_CONTEXT_CONTRIBUTIONS = 32
_MAX_TASK_CONTEXT_RESULT_VALUE_CHARS = 512
_MAX_TASK_CONTEXT_RELPATH_CHARS = 512
_TASK_CONTEXT_FIELDS = frozenset(
    {
        "investigation_id",
        "task_id",
        "task_key",
        "title",
        "question",
        "objective",
        "status",
        "priority",
        "claim_refs",
        "evidence_refs",
        "sample_refs",
        "expected_outputs",
        "result_refs",
        "assigned_actor",
        "human_contributions",
        "previous_consultation",
        "editorial_anchor",
    }
)
_TASK_CONTEXT_LABEL_FIELDS = ("task_key", "title", "status", "priority")
_TASK_CONTEXT_TEXT_FIELDS = ("question", "objective")
_TASK_CONTEXT_REF_FIELDS = ("claim_refs", "evidence_refs", "sample_refs", "expected_outputs")
_TASK_CONTEXT_CONTRIBUTION_FIELDS = (
    "id",
    "category",
    "file_relpath",
    "file_sha256",
    "origin",
    "import_status",
)
_TASK_CONTEXT_PREVIOUS_FIELDS = (
    "invocation_id",
    "type",
    "question",
    "output_sha256",
    "parse_status",
    "response_text",
    "response_text_truncated",
)
_TASK_CONTEXT_ANCHOR = re.compile(r"[a-z][a-z0-9:_-]{0,127}")
_TASK_CONTEXT_SHA256 = re.compile(r"[0-9a-f]{64}")
_TASK_CONTEXT_RESULT_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")


def _task_context_warning(
    warnings: list[dict[str, str]],
    field: str,
    code: str,
    detail_safe: str,
) -> None:
    warning = {
        "field": f"task_context.{_safe_ignored_advisor_field(field)}",
        "code": code,
        "detail_safe": detail_safe,
    }
    if warning not in warnings:
        warnings.append(warning)


_TASK_CONTEXT_WARNING_FIELD = re.compile(r"task_context\.[A-Za-z0-9_.<>-]{1,128}")
_TASK_CONTEXT_WARNING_CODES = frozenset(
    {
        "task_context_invalid",
        "task_context_field_invalid",
        "task_context_field_omitted",
        "task_context_field_omitted_sensitive",
        "task_context_field_truncated",
        "task_context_list_truncated",
        "task_context_reference_invalid",
        "task_context_investigation_mismatch",
    }
)


def _task_context_argument_warnings(value: object) -> list[dict[str, str]]:
    """Omission warnings established when a caller sanitised ``task_context``.

    The human routes sanitise before invoking so the operator payload veto
    accepts the request; the same warnings are replayed here to stay
    observable.  Anything outside the fixed warning vocabulary is dropped.
    """
    if not isinstance(value, (list, tuple)):
        return []
    warnings: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        field = item.get("field")
        code = item.get("code")
        detail_safe = item.get("detail_safe")
        if (
            not isinstance(field, str)
            or _TASK_CONTEXT_WARNING_FIELD.fullmatch(field) is None
            or not isinstance(code, str)
            or code not in _TASK_CONTEXT_WARNING_CODES
            or not isinstance(detail_safe, str)
            or len(detail_safe) > 300
        ):
            continue
        warnings.append({"field": field, "code": code, "detail_safe": detail_safe})
    return warnings


def _task_context_safe_text(
    value: object,
    *,
    field: str,
    limit: int,
    warnings: list[dict[str, str]],
    allow_empty: bool = False,
) -> str | None:
    """One bounded, credential-free task-context text field."""
    if value is None:
        return None
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        _task_context_warning(
            warnings,
            field,
            "task_context_field_invalid",
            "A task-context text field was malformed and was omitted.",
        )
        return None
    try:
        _require_safe_operator_payload(value)
    except ValueError:
        _task_context_warning(
            warnings,
            field,
            "task_context_field_omitted_sensitive",
            "A task-context field contained credential-like material and was omitted.",
        )
        return None
    text = _truncate_context_text(value, limit)
    if len(value.strip()) > limit:
        _task_context_warning(
            warnings,
            field,
            "task_context_field_truncated",
            "A task-context field exceeded its bounded length and was shortened.",
        )
    return text


def _task_context_hash(value: object, *, field: str, warnings: list[dict[str, str]]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _TASK_CONTEXT_SHA256.fullmatch(value) is None:
        _task_context_warning(
            warnings,
            field,
            "task_context_field_invalid",
            "A task-context hash was malformed and was omitted.",
        )
        return None
    return value


def _task_context_reference_list(
    value: object, *, field: str, warnings: list[dict[str, str]]
) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        _task_context_warning(
            warnings,
            field,
            "task_context_field_invalid",
            "A task-context reference list was malformed and was omitted.",
        )
        return None
    references: list[str] = []
    for index, item in enumerate(value):
        if index >= MAX_TASK_CONTEXT_REFS:
            _task_context_warning(
                warnings,
                field,
                "task_context_list_truncated",
                "A task-context reference list exceeded its bounded length.",
            )
            break
        text = str(item).strip() if isinstance(item, (str, UUID)) else ""
        if not text:
            _task_context_warning(
                warnings,
                field,
                "task_context_reference_invalid",
                "A task-context reference was malformed and was omitted.",
            )
            continue
        try:
            _require_safe_operator_payload(text)
        except ValueError:
            _task_context_warning(
                warnings,
                field,
                "task_context_field_omitted_sensitive",
                "A task-context reference contained credential-like material and was omitted.",
            )
            continue
        text = _truncate_context_text(text, MAX_TASK_CONTEXT_REF_CHARS)
        if text not in references:
            references.append(text)
    return references


def _task_context_result_refs(
    value: object, *, warnings: list[dict[str, str]]
) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        _task_context_warning(
            warnings,
            "result_refs",
            "task_context_field_invalid",
            "The task result references were malformed and were omitted.",
        )
        return None
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if index >= MAX_TASK_CONTEXT_RESULT_REFS:
            _task_context_warning(
                warnings,
                "result_refs",
                "task_context_list_truncated",
                "The task result references exceeded their bounded length.",
            )
            break
        if not isinstance(item, Mapping):
            _task_context_warning(
                warnings,
                "result_refs",
                "task_context_reference_invalid",
                "A task result reference was malformed and was omitted.",
            )
            continue
        row: dict[str, Any] = {}
        for key, raw in item.items():
            if not isinstance(key, str) or _TASK_CONTEXT_RESULT_KEY.fullmatch(key) is None:
                _task_context_warning(
                    warnings,
                    "result_refs",
                    "task_context_field_omitted",
                    "A task result reference field was unsupported and was omitted.",
                )
                continue
            if isinstance(raw, str):
                try:
                    _require_safe_operator_payload({key: raw})
                except ValueError:
                    _task_context_warning(
                        warnings,
                        f"result_refs.{key}",
                        "task_context_field_omitted_sensitive",
                        "A task result reference contained credential-like material "
                        "and was omitted.",
                    )
                    continue
                row[key] = _truncate_context_text(raw, _MAX_TASK_CONTEXT_RESULT_VALUE_CHARS)
            elif raw is None or isinstance(raw, (bool, int, float)):
                row[key] = raw
            else:
                _task_context_warning(
                    warnings,
                    f"result_refs.{key}",
                    "task_context_field_omitted",
                    "A nested task result reference value was unsupported and was omitted.",
                )
        if row:
            rows.append(row)
    return rows


def _task_context_assigned_actor(
    value: object, *, warnings: list[dict[str, str]]
) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        _task_context_warning(
            warnings,
            "assigned_actor",
            "task_context_field_invalid",
            "The assigned actor was malformed and was omitted.",
        )
        return None
    kind = _task_context_safe_text(
        value.get("kind"),
        field="assigned_actor.kind",
        limit=32,
        warnings=warnings,
    )
    actor_id = _task_context_safe_text(
        value.get("actor_id"),
        field="assigned_actor.actor_id",
        limit=MAX_TASK_CONTEXT_LABEL_CHARS,
        warnings=warnings,
    )
    if kind is None or actor_id is None:
        return None
    return {"kind": kind, "actor_id": actor_id}


def _task_context_contributions(
    value: object, *, warnings: list[dict[str, str]]
) -> list[dict[str, str]] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        _task_context_warning(
            warnings,
            "human_contributions",
            "task_context_field_invalid",
            "The task contributions were malformed and were omitted.",
        )
        return None
    limits = {
        "id": 64,
        "category": 64,
        "file_relpath": _MAX_TASK_CONTEXT_RELPATH_CHARS,
        "file_sha256": 64,
        "origin": 64,
        "import_status": 64,
    }
    rows: list[dict[str, str]] = []
    for index, item in enumerate(value):
        if index >= MAX_TASK_CONTEXT_CONTRIBUTIONS:
            _task_context_warning(
                warnings,
                "human_contributions",
                "task_context_list_truncated",
                "The task contributions exceeded their bounded length.",
            )
            break
        if not isinstance(item, Mapping):
            _task_context_warning(
                warnings,
                "human_contributions",
                "task_context_reference_invalid",
                "A task contribution was malformed and was omitted.",
            )
            continue
        for unsupported in sorted(set(item) - set(_TASK_CONTEXT_CONTRIBUTION_FIELDS), key=str):
            _task_context_warning(
                warnings,
                f"human_contributions.{unsupported}",
                "task_context_field_omitted",
                "An unsupported task-contribution field was omitted.",
            )
        row: dict[str, str] = {}
        for contribution_field in _TASK_CONTEXT_CONTRIBUTION_FIELDS:
            raw = item.get(contribution_field)
            if raw is None:
                continue
            field_limit = limits[contribution_field]
            if contribution_field == "file_sha256":
                sha256 = _task_context_hash(
                    raw,
                    field=f"human_contributions.{contribution_field}",
                    warnings=warnings,
                )
                if sha256 is not None:
                    row[contribution_field] = sha256
                continue
            text = _task_context_safe_text(
                raw,
                field=f"human_contributions.{contribution_field}",
                limit=field_limit,
                warnings=warnings,
            )
            if text is not None:
                row[contribution_field] = text
        if row:
            rows.append(row)
    return rows


def _task_context_previous_consultation(
    value: object, *, warnings: list[dict[str, str]]
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        _task_context_warning(
            warnings,
            "previous_consultation",
            "task_context_field_invalid",
            "The previous consultation was malformed and was omitted.",
        )
        return None
    raw_invocation_id = value.get("invocation_id")
    invocation_id = (
        str(raw_invocation_id).strip() if isinstance(raw_invocation_id, (str, UUID)) else ""
    )
    if _UUID.fullmatch(invocation_id) is None:
        _task_context_warning(
            warnings,
            "previous_consultation.invocation_id",
            "task_context_field_invalid",
            "The previous consultation reference was malformed and was omitted.",
        )
        return None
    consultation_type = _task_context_safe_text(
        value.get("type"),
        field="previous_consultation.type",
        limit=64,
        warnings=warnings,
        allow_empty=True,
    )
    parse_status = _task_context_safe_text(
        value.get("parse_status"),
        field="previous_consultation.parse_status",
        limit=64,
        warnings=warnings,
        allow_empty=True,
    )
    output_sha256 = _task_context_hash(
        value.get("output_sha256"),
        field="previous_consultation.output_sha256",
        warnings=warnings,
    )
    question = _task_context_safe_text(
        value.get("question"),
        field="previous_consultation.question",
        limit=MAX_TASK_CONTEXT_TEXT_CHARS,
        warnings=warnings,
        allow_empty=True,
    )
    raw_response_text = value.get("response_text")
    response_text: str | None = None
    response_text_truncated = value.get("response_text_truncated") is True
    if raw_response_text is not None:
        if not isinstance(raw_response_text, str):
            _task_context_warning(
                warnings,
                "previous_consultation.response_text",
                "task_context_field_invalid",
                "The previous Bridge response was malformed and was omitted.",
            )
        else:
            try:
                _require_safe_operator_payload(raw_response_text)
            except ValueError:
                _task_context_warning(
                    warnings,
                    "previous_consultation.response_text",
                    "task_context_field_omitted_sensitive",
                    "The previous Bridge response contained credential-like material "
                    "and was omitted.",
                )
            else:
                encoded_response = raw_response_text.encode("utf-8")
                if len(encoded_response) > MAX_CONSULTATION_RESPONSE_BYTES:
                    raw_response_text = encoded_response[:MAX_CONSULTATION_RESPONSE_BYTES].decode(
                        "utf-8", "ignore"
                    )
                    response_text_truncated = True
                    _task_context_warning(
                        warnings,
                        "previous_consultation.response_text",
                        "task_context_field_truncated",
                        "The previous Bridge response exceeded its 64 KiB bound and was shortened.",
                    )
                response_text = raw_response_text
    result: dict[str, Any] = {
        "invocation_id": invocation_id,
        "type": consultation_type,
        "question": question,
        "output_sha256": output_sha256,
        "parse_status": parse_status,
        "advisory_only": True,
        "is_evidence": False,
    }
    if response_text is not None:
        result["response_text"] = response_text
    if response_text_truncated:
        result["response_text_truncated"] = True
    return result


def _task_context_editorial_anchor(
    value: object, *, warnings: list[dict[str, str]]
) -> dict[str, str | None] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        _task_context_warning(
            warnings,
            "editorial_anchor",
            "task_context_field_invalid",
            "The editorial anchor was malformed and was omitted.",
        )
        return None
    raw_anchor = value.get("anchor")
    anchor = raw_anchor.strip() if isinstance(raw_anchor, str) else ""
    if _TASK_CONTEXT_ANCHOR.fullmatch(anchor) is None:
        _task_context_warning(
            warnings,
            "editorial_anchor.anchor",
            "task_context_field_invalid",
            "The editorial anchor was malformed and was omitted.",
        )
        return None
    excerpt = _task_context_safe_text(
        value.get("excerpt"),
        field="editorial_anchor.excerpt",
        limit=MAX_TASK_CONTEXT_TEXT_CHARS,
        warnings=warnings,
        allow_empty=True,
    )
    text_sha256 = _task_context_hash(
        value.get("text_sha256"),
        field="editorial_anchor.text_sha256",
        warnings=warnings,
    )
    return {"anchor": anchor, "excerpt": excerpt, "text_sha256": text_sha256}


def sanitize_advisor_task_context(
    raw: object,
    *,
    investigation_id: UUID,
    warnings: list[dict[str, str]],
) -> dict[str, Any] | None:
    """Bound and credential-check the additive ``task_context`` field.

    The field only locates the human request inside its own task.  It is never
    evidence: the dossier renders it as non-evidence context and the prompt
    names it as such.  Every shortened, unsupported or sensitive value is
    reported once in the consultation's observable input warnings.
    """
    if not isinstance(raw, Mapping):
        _task_context_warning(
            warnings,
            "task_context",
            "task_context_invalid",
            "The task context was not an object and was omitted.",
        )
        return None
    for unsupported in sorted(set(raw) - _TASK_CONTEXT_FIELDS, key=str):
        _task_context_warning(
            warnings,
            str(unsupported),
            "task_context_field_omitted",
            "An unsupported task-context field was omitted.",
        )
    result: dict[str, Any] = {}
    declared_investigation_id = raw.get("investigation_id")
    if declared_investigation_id is not None:
        try:
            parsed_investigation_id = UUID(str(declared_investigation_id))
        except (TypeError, ValueError):
            _task_context_warning(
                warnings,
                "investigation_id",
                "task_context_field_invalid",
                "The task-context investigation reference was malformed; the context was omitted.",
            )
            return None
        if parsed_investigation_id != investigation_id:
            _task_context_warning(
                warnings,
                "investigation_id",
                "task_context_investigation_mismatch",
                "The task context names another investigation; the context was omitted.",
            )
            return None
        result["investigation_id"] = str(parsed_investigation_id)
    raw_task_id = raw.get("task_id")
    if raw_task_id is not None:
        try:
            result["task_id"] = str(UUID(str(raw_task_id)))
        except (TypeError, ValueError):
            _task_context_warning(
                warnings,
                "task_id",
                "task_context_field_invalid",
                "The task-context task reference was malformed and was omitted.",
            )
    for context_field in _TASK_CONTEXT_LABEL_FIELDS:
        text = _task_context_safe_text(
            raw.get(context_field),
            field=context_field,
            limit=MAX_TASK_CONTEXT_LABEL_CHARS,
            warnings=warnings,
            allow_empty=True,
        )
        if text is not None:
            result[context_field] = text
    for context_field in _TASK_CONTEXT_TEXT_FIELDS:
        text = _task_context_safe_text(
            raw.get(context_field),
            field=context_field,
            limit=MAX_TASK_CONTEXT_TEXT_CHARS,
            warnings=warnings,
            allow_empty=True,
        )
        if text is not None:
            result[context_field] = text
    for context_field in _TASK_CONTEXT_REF_FIELDS:
        references = _task_context_reference_list(
            raw.get(context_field), field=context_field, warnings=warnings
        )
        if references is not None:
            result[context_field] = references
    result_refs = _task_context_result_refs(raw.get("result_refs"), warnings=warnings)
    if result_refs is not None:
        result["result_refs"] = result_refs
    assigned_actor = _task_context_assigned_actor(raw.get("assigned_actor"), warnings=warnings)
    if assigned_actor is not None:
        result["assigned_actor"] = assigned_actor
    contributions = _task_context_contributions(raw.get("human_contributions"), warnings=warnings)
    if contributions is not None:
        result["human_contributions"] = contributions
    previous_consultation = _task_context_previous_consultation(
        raw.get("previous_consultation"), warnings=warnings
    )
    if previous_consultation is not None:
        result["previous_consultation"] = previous_consultation
    editorial_anchor = _task_context_editorial_anchor(
        raw.get("editorial_anchor"), warnings=warnings
    )
    if editorial_anchor is not None:
        result["editorial_anchor"] = editorial_anchor
    return result or None


class _AdvisorStageTiming:
    """Capture advisor stage times without retaining any stage input data."""

    def __init__(self) -> None:
        started_at = time.perf_counter()
        self.stage_timestamps_utc: dict[str, str] = {"advisor_started": self._utc_timestamp()}
        self.durations_ms: dict[str, int] = {}
        self.counters: Counter[str] = Counter()
        self._started_at: dict[str, float] = {"advisor_started": started_at}

    @staticmethod
    def _utc_timestamp() -> str:
        return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def mark(
        self,
        stage: str,
        *,
        duration_name: str | None = None,
        from_stage: str | None = None,
    ) -> None:
        if stage in self.stage_timestamps_utc:
            return
        now = time.perf_counter()
        self.stage_timestamps_utc[stage] = self._utc_timestamp()
        self._started_at[stage] = now
        if duration_name is not None and from_stage in self._started_at:
            self.durations_ms[duration_name] = round((now - self._started_at[from_stage]) * 1000)

    def record_duration(self, name: str, started_at: float) -> None:
        self.durations_ms[name] = round((time.perf_counter() - started_at) * 1000)

    def record_elapsed(self, name: str, elapsed_seconds: float) -> None:
        self.durations_ms[name] = self.durations_ms.get(name, 0) + round(elapsed_seconds * 1000)

    def record_stage_duration(self, stage: str, duration_name: str) -> None:
        started_at = self._started_at.get(stage)
        if started_at is not None:
            self.durations_ms[duration_name] = round((time.perf_counter() - started_at) * 1000)

    def increment_counter(self, name: str, amount: int = 1) -> None:
        self.counters[name] += amount

    def enrich(self, output: Mapping[str, Any]) -> dict[str, Any]:
        enriched = dict(output)
        prior_durations = enriched.get("durations_ms")
        durations = dict(prior_durations) if isinstance(prior_durations, Mapping) else {}
        durations.update(self.durations_ms)
        prior_timestamps = enriched.get("stage_timestamps_utc")
        timestamps = dict(prior_timestamps) if isinstance(prior_timestamps, Mapping) else {}
        timestamps.update(self.stage_timestamps_utc)
        enriched["durations_ms"] = durations
        enriched["stage_timestamps_utc"] = timestamps
        prior_diagnostics = enriched.get("diagnostics")
        diagnostics = dict(prior_diagnostics) if isinstance(prior_diagnostics, Mapping) else {}
        diagnostics.update(self.counters)
        enriched["diagnostics"] = diagnostics
        return enriched


_CURRENT_ADVISOR_TIMING: ContextVar[_AdvisorStageTiming | None] = ContextVar(
    "current_advisor_timing", default=None
)


@dataclass(slots=True)
class _AdvisorConsultationContext:
    """Canonical inputs and verified immutable content for one execute call."""

    investigation_id: UUID
    investigation: Any
    snapshot: Any
    observations: tuple[EvidenceObservation, ...]
    observations_by_id: dict[UUID, EvidenceObservation]
    findings: tuple[Any, ...]
    associations: tuple[Any, ...]
    associations_by_hash: dict[str, tuple[Any, ...]]
    samples: tuple[Any, ...]
    samples_by_hash: dict[str, tuple[Any, ...]]
    blob_descriptors: dict[UUID, Any | None] = field(default_factory=dict)
    observation_payloads: dict[tuple[UUID, str], Any | None] = field(default_factory=dict)
    observation_payload_failures: dict[tuple[UUID, str], str] = field(default_factory=dict)
    bridge_vt_file_report_hashes: dict[UUID, BridgeVTFileReportHashes | None] = field(
        default_factory=dict
    )
    measurement_rows_by_observation: dict[UUID, tuple[dict[str, Any], ...]] = field(
        default_factory=dict
    )
    sample_hash_observations: dict[str, tuple[EvidenceObservation, ...]] | None = None
    verified_sample_bytes: dict[UUID, tuple[bytes | None, str]] = field(default_factory=dict)
    sample_blob_metadata: dict[str, tuple[UUID, str, str, str] | None] = field(default_factory=dict)
    restricted_sample_hashes: set[str] = field(default_factory=set)
    prompt_sample_hashes: set[str] = field(default_factory=set)
    prompt_sample_record_ids_by_hash: dict[str, set[str]] = field(default_factory=dict)
    prompt_sample_association_ids_by_hash: dict[str, set[str]] = field(default_factory=dict)
    counters: Counter[str] = field(default_factory=Counter)


_CURRENT_ADVISOR_CONTEXT: ContextVar[_AdvisorConsultationContext | None] = ContextVar(
    "current_advisor_consultation_context", default=None
)
_CURRENT_ADVISOR_PREVIEW_ONLY: ContextVar[bool] = ContextVar(
    "current_advisor_preview_only", default=False
)


def _internal_failure_detail(exc: BaseException) -> dict[str, str | int]:
    """Bounded, code-only description of an unexpected local preparation error."""
    frames = traceback.extract_tb(exc.__traceback__)
    last = frames[-1] if frames else None
    location = f"{Path(last.filename).name}:{last.lineno} {last.name}" if last else "unknown"
    return {
        "exception_class": type(exc).__name__,
        "location": location,
        "message": " ".join(str(exc).split())[:160],
    }


class _AdvisorInputValidationError(ValueError):
    def __init__(
        self,
        reason_code: str,
        *,
        reference: str | None = None,
        cause_reason: str | None = None,
        measurement_errors: tuple[dict[str, Any], ...] = (),
        valid_targets: tuple[dict[str, Any], ...] = (),
        valid_article_claim_ids: tuple[str, ...] = (),
        invalid_article_claim_ids: tuple[str, ...] = (),
    ) -> None:
        self.reason_code = reason_code
        self.reference = reference
        self.cause_reason = cause_reason
        self.measurement_errors = measurement_errors
        self.valid_targets = valid_targets
        self.valid_article_claim_ids = valid_article_claim_ids
        self.invalid_article_claim_ids = invalid_article_claim_ids
        detail = (
            "Unknown article claim ID(s): "
            + ", ".join(invalid_article_claim_ids)
            + ". Valid article claim IDs: "
            + (", ".join(valid_article_claim_ids) if valid_article_claim_ids else "(none)")
            if invalid_article_claim_ids
            else reason_code
        )
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class _AdvisorToolResultSnapshot:
    """JSON-safe response view of the captured, immutable tool result."""

    output: dict[str, Any]


def _project_task_bridge_dossier_preview(
    dossier: Any,
    prompt_data: Mapping[str, Any],
    preflight: Mapping[str, Any],
) -> dict[str, list[dict[str, str | int | None]]]:
    """Return observation references and omission reasons without source text."""
    included: dict[str, dict[str, str | int | None]] = {}
    omitted: dict[tuple[str | None, str], dict[str, str | int | None]] = {}
    restricted_observations: set[tuple[str, str]] = set()

    def observation_ref(value: object, digest: object) -> tuple[str, str | None] | None:
        try:
            identifier = str(UUID(str(value)))
        except (TypeError, ValueError):
            return None
        sha256 = (
            digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None
        )
        return identifier, sha256

    def add_omission(
        identifier: object,
        digest: object,
        reason_code: str,
        reason: str,
    ) -> None:
        reference = observation_ref(identifier, digest)
        safe_id, safe_sha = reference if reference is not None else (None, None)
        if reason_code == "sample_disclosure_restricted":
            if safe_id is not None:
                distinct_omission = (safe_id, reason_code)
                if distinct_omission in restricted_observations:
                    return
                restricted_observations.add(distinct_omission)
                included.pop(safe_id, None)
            safe_id, safe_sha = None, None
        key = (safe_id, reason_code)
        existing = omitted.get(key)
        if existing is not None:
            existing["count"] = cast(int, existing["count"]) + 1
        else:
            omitted[key] = {
                "identifier": safe_id,
                "sha256": safe_sha,
                "reason_code": reason_code,
                "reason": reason,
                "count": 1,
            }

    for row in getattr(dossier, "manifest", ()):
        if not isinstance(row, Mapping):
            continue
        source_ref = row.get("source_ref")
        if row.get("kind") == "observation":
            source_id, source_sha = row.get("id"), row.get("sha256")
        elif isinstance(source_ref, Mapping) and source_ref.get("kind") == "observation":
            source_id, source_sha = source_ref.get("id"), source_ref.get("sha256")
        elif row.get("kind") == "omission":
            source_id = row.get("omitted_observation_id", row.get("id"))
            source_sha = row.get("omitted_observation_sha256", row.get("sha256"))
        else:
            continue
        reference = observation_ref(source_id, source_sha)
        if reference is None:
            continue
        identifier, sha256 = reference
        if row.get("kind") == "omission" or row.get("policy_omission") is True:
            cause = str(row.get("omission_cause") or row.get("origin") or "")
            if cause.startswith("vt_") or "vt_file_report" in cause:
                reason_code = "vt_report_unverified"
                reason = (
                    "Rapport VT omis : son archivage ou son identité canonique n'a pas été vérifié."
                )
            elif row.get("policy_omission") is True:
                reason_code = "sample_disclosure_restricted"
                reason = (
                    "Observation omise selon G2/TLP : l'échantillon associé ne peut pas être "
                    "divulgué."
                )
            else:
                reason_code = "advisor_reference_omitted"
                reason = "La référence est signalée comme omise dans le dossier Bridge."
            add_omission(identifier, sha256, reason_code, reason)
            continue
        if any(item[0] == identifier for item in restricted_observations):
            continue
        alias = row.get("alias")
        included.setdefault(
            identifier,
            {
                "identifier": identifier,
                "sha256": sha256,
                "alias": (
                    alias
                    if isinstance(alias, str) and re.fullmatch(r"E[1-9][0-9]{0,5}", alias)
                    else None
                ),
            },
        )

    for key, reason_code, reason in (
        (
            "_advisor_omissions",
            "vt_report_unverified",
            "Rapport VT omis : son archivage ou son identité canonique n'a pas été vérifié.",
        ),
        (
            "_disclosure_omissions",
            "sample_disclosure_restricted",
            "Observation omise selon G2/TLP : l'échantillon associé ne peut pas être divulgué.",
        ),
    ):
        for item in prompt_data.get(key, ()):
            if isinstance(item, Mapping) and item.get("kind") == "observation":
                add_omission(item.get("id"), item.get("sha256"), reason_code, reason)

    status_messages = {
        "intentionally_omitted": (
            "Référence omise par la sélection de pertinence; sa pertinence n'a pas été vérifiée."
        ),
        "not_verified": "La référence canonique ou son contenu n'a pas pu être vérifié.",
        "retrievable": "La référence existe, mais son contenu n'a pas été chargé dans le dossier.",
        "missing": "La référence n'a pas de contenu canonique disponible pour le dossier.",
    }
    for item in preflight.get("items", ()):
        if not isinstance(item, Mapping) or item.get("kind") != "observation":
            continue
        reference = observation_ref(item.get("id"), item.get("sha256"))
        if (
            reference is None
            or reference[0] in included
            or any(key[0] == reference[0] for key in omitted)
            or any(item[0] == reference[0] for item in restricted_observations)
        ):
            continue
        statuses = item.get("statuses", ())
        if not isinstance(statuses, (tuple, list)):
            statuses = ()
        for status in statuses:
            if not isinstance(status, Mapping):
                continue
            code = status.get("status")
            if not isinstance(code, str):
                continue
            normalized_code = code.casefold()
            if normalized_code in status_messages:
                add_omission(
                    reference[0],
                    reference[1],
                    f"canonical_{normalized_code}",
                    status_messages[normalized_code],
                )
                break

    if any(value is True for value in prompt_data.get("truncation", {}).values()):
        add_omission(
            None,
            None,
            "advisor_input_limit",
            "Une partie du contexte a atteint le plafond de préparation et a été omise.",
        )

    return {
        "included": [included[key] for key in sorted(included)],
        "omitted": [
            omitted[key] for key in sorted(omitted, key=lambda item: (item[0] or "", item[1]))
        ],
    }


class InvestigationAdvisorTool:
    context_measurement_deferred = True

    def __init__(
        self,
        *,
        transport: InvestigationTurnTransport,
        settings: Settings,
        investigations: Any,
        observations: Any,
        findings: Any,
        investigation_states: Any | None = None,
        experiments: Any | None = None,
        source_documents: Any | None = None,
        opinions: Any,
        sample_associations: Any,
        samples: Any,
        blobs: Any,
        article_snapshots: ArticleSnapshotPort,
        artifact_store: ProductionArtifactStore,
        registry: ToolRegistry,
        revision_source_service: Any | None = None,
    ) -> None:
        self._transport = transport
        self._settings = settings
        self._disclosure_policy = advisor_disclosure_policy(
            getattr(settings, "advisor_disclosure_profile", "standard")
        )
        self._investigations = investigations
        self._observations = observations
        self._findings = findings
        self._investigation_states = investigation_states
        self._experiments = experiments
        self._source_documents = source_documents
        self._opinions = opinions
        self._sample_associations = sample_associations
        self._samples = samples
        self._blobs = blobs
        self._article_snapshots = article_snapshots
        self._artifact_store = artifact_store
        self._registry = registry
        self._revision_source_service = revision_source_service
        self._results: dict[str, ToolResult] = {}
        self._response_archive_failures: dict[str, ToolResult] = {}
        self._ignored_advisor_inputs: dict[str, tuple[dict[str, Any], ...]] = {}
        self._reference_answers: dict[tuple[UUID, str, str], bool] = {}
        self._reference_payloads: dict[tuple[UUID, str], Any | None] = {}

    def _consultation_context(
        self, investigation_id: UUID | None = None
    ) -> _AdvisorConsultationContext | None:
        current = _CURRENT_ADVISOR_CONTEXT.get()
        if current is None or (
            investigation_id is not None and current.investigation_id != investigation_id
        ):
            return None
        return current

    @staticmethod
    def _record_repo_call() -> None:
        timing = _CURRENT_ADVISOR_TIMING.get()
        if timing is not None:
            timing.increment_counter("repo_calls")

    async def _resolved_question_opinion_id(
        self,
        investigation_id: UUID,
        consultation_type: str,
        question: str,
        arguments: Mapping[str, Any],
    ) -> UUID | None:
        """Return an opinion UUID only when it is a resolved review target."""
        if consultation_type != "review_text":
            return None
        raw_opinion_id = arguments.get("opinion_id")
        if not isinstance(raw_opinion_id, str) or _UUID.fullmatch(raw_opinion_id) is None:
            return None
        opinion_id = UUID(raw_opinion_id)
        if opinion_id not in _requested_uuid_references(question):
            return None
        if opinion_id in set(_requested_observation_ids(question)) | set(
            _requested_finding_ids(question)
        ):
            return None
        version = arguments.get("opinion_version")
        if version is not None and (type(version) is not int or version < 1):
            return None
        self._record_repo_call()
        opinion = await self._opinions.get(opinion_id, version=version)
        if opinion is None or getattr(opinion, "investigation_id", None) != investigation_id:
            return None
        return opinion_id

    async def _read_consultation_blob(self, blob_id: UUID, *, max_bytes: int) -> bytes:
        timing = _CURRENT_ADVISOR_TIMING.get()
        started_at = time.perf_counter()
        if timing is not None:
            timing.mark("blob_reads")
            timing.increment_counter("blob_reads")
        try:
            raw = await self._artifact_store.read_bytes(blob_id, max_bytes=max_bytes)
            if timing is not None and isinstance(raw, bytes):
                timing.increment_counter("bytes_read", len(raw))
            return raw
        finally:
            if timing is not None:
                timing.record_elapsed("blob_reads_ms", time.perf_counter() - started_at)

    async def _read_verified_consultation_range(
        self, blob_id: UUID, *, offset: int, length: int, source_size: int
    ) -> bytes:
        timing = _CURRENT_ADVISOR_TIMING.get()
        started_at = time.perf_counter()
        if timing is not None:
            timing.mark("blob_reads")
            timing.increment_counter("blob_reads")
        try:
            fragment = await self._artifact_store.read_verified_range(
                blob_id, offset=offset, length=length
            )
            if timing is not None:
                timing.increment_counter("bytes_read", source_size)
            return fragment
        finally:
            if timing is not None:
                timing.record_elapsed("blob_reads_ms", time.perf_counter() - started_at)

    async def _make_consultation_context(
        self,
        investigation_id: UUID,
        investigation: Any,
        snapshot: Any,
        *,
        observations: tuple[EvidenceObservation, ...] | None = None,
        findings: tuple[Any, ...] | None = None,
    ) -> _AdvisorConsultationContext:
        timing = _CURRENT_ADVISOR_TIMING.get()
        if timing is not None:
            timing.mark("evidence_listing")
        if observations is None:
            observation_list = getattr(self._observations, "list_for_investigation", None)
            if callable(observation_list):
                self._record_repo_call()
                observations = tuple(await observation_list(investigation_id))
            else:
                observations = ()
        if findings is None:
            finding_list = getattr(self._findings, "list_for_investigation", None)
            if callable(finding_list):
                self._record_repo_call()
                findings = tuple(await finding_list(investigation_id))
            else:
                findings = ()
        if timing is not None:
            timing.record_stage_duration("evidence_listing", "evidence_listing_ms")
            timing.mark("association_resolution")
        association_list = getattr(self._sample_associations, "list_for_investigation", None)
        if callable(association_list):
            self._record_repo_call()
            associations = tuple(await association_list(investigation_id))
        else:
            associations = ()
        sample_list = getattr(self._samples, "list_for_subject", None)
        subject_id = getattr(investigation, "subject_id", None)
        if subject_id is not None and callable(sample_list):
            self._record_repo_call()
            samples = tuple(await sample_list(subject_id))
        else:
            samples = ()
        if timing is not None:
            timing.record_stage_duration("association_resolution", "association_resolution_ms")
            timing.increment_counter("observations", len(observations))
            timing.increment_counter("samples", len(samples))
        associations_by_hash: dict[str, list[Any]] = {}
        for association in associations:
            sample_hash = getattr(association, "sample_sha256", None)
            if isinstance(sample_hash, str):
                associations_by_hash.setdefault(sample_hash, []).append(association)
        samples_by_hash: dict[str, list[Any]] = {}
        for sample in samples:
            for sample_hash in (
                getattr(sample, "expected_hash", None),
                getattr(sample, "source_object_id", None),
            ):
                if isinstance(sample_hash, str) and sample_hash:
                    samples_by_hash.setdefault(sample_hash, []).append(sample)
        return _AdvisorConsultationContext(
            investigation_id=investigation_id,
            investigation=investigation,
            snapshot=snapshot,
            observations=observations,
            observations_by_id={item.id: item for item in observations},
            findings=findings,
            associations=associations,
            associations_by_hash={key: tuple(value) for key, value in associations_by_hash.items()},
            samples=samples,
            samples_by_hash={key: tuple(value) for key, value in samples_by_hash.items()},
        )

    async def _list_observations(self, investigation_id: UUID) -> tuple[EvidenceObservation, ...]:
        current = self._consultation_context(investigation_id)
        if current is not None:
            return current.observations
        listing = getattr(self._observations, "list_for_investigation", None)
        if callable(listing):
            self._record_repo_call()
        return tuple(await listing(investigation_id)) if callable(listing) else ()

    async def _list_findings(self, investigation_id: UUID) -> tuple[Any, ...]:
        current = self._consultation_context(investigation_id)
        if current is not None:
            return current.findings
        listing = getattr(self._findings, "list_for_investigation", None)
        if callable(listing):
            self._record_repo_call()
        return tuple(await listing(investigation_id)) if callable(listing) else ()

    async def _list_sample_associations(self, investigation_id: UUID) -> tuple[Any, ...]:
        current = self._consultation_context(investigation_id)
        if current is not None:
            return current.associations
        listing = getattr(self._sample_associations, "list_for_investigation", None)
        if callable(listing):
            self._record_repo_call()
        return tuple(await listing(investigation_id)) if callable(listing) else ()

    async def _list_subject_samples(self, subject_id: UUID | None) -> tuple[Any, ...]:
        current = self._consultation_context()
        if current is not None and getattr(current.investigation, "subject_id", None) == subject_id:
            return current.samples
        listing = getattr(self._samples, "list_for_subject", None)
        if subject_id is not None and callable(listing):
            self._record_repo_call()
        return (
            tuple(await listing(subject_id)) if subject_id is not None and callable(listing) else ()
        )

    async def _get_investigation(self, investigation_id: UUID) -> Any | None:
        current = self._consultation_context(investigation_id)
        if current is not None:
            return current.investigation
        getter = getattr(self._investigations, "get", None)
        if callable(getter):
            self._record_repo_call()
        return await getter(investigation_id) if callable(getter) else None

    async def _get_blob_descriptor(self, blob_id: UUID) -> Any | None:
        current = self._consultation_context()
        if current is not None and blob_id in current.blob_descriptors:
            return current.blob_descriptors[blob_id]
        getter = getattr(self._blobs, "get", None)
        if callable(getter):
            self._record_repo_call()
        descriptor = await getter(blob_id) if callable(getter) else None
        if current is not None:
            current.blob_descriptors[blob_id] = descriptor
            current.counters["blob_descriptors"] += 1
        return descriptor

    async def _ensure_sample_reference_index(
        self,
    ) -> dict[str, tuple[EvidenceObservation, ...]]:
        current = self._consultation_context()
        if current is None:
            return {}
        if current.sample_hash_observations is not None:
            return current.sample_hash_observations
        associated_hashes = set(current.associations_by_hash)
        indexed: dict[str, list[EvidenceObservation]] = {}
        for observation in current.observations:
            references: set[str] = set()
            if (
                _is_downloaded_sample_bytes_observation(observation)
                and observation.sha256 in associated_hashes
            ):
                references.add(observation.sha256)
            if isinstance(observation.object_id, str):
                object_hash = observation.object_id.partition(":")[0]
                if object_hash in associated_hashes:
                    references.add(object_hash)
            if _is_sample_content_omitted_observation(observation):
                for sample_hash in references:
                    indexed.setdefault(sample_hash, []).append(observation)
                continue
            payload = await self._load_observation_json_payload(observation)
            references.update(_payload_sample_hashes(payload).intersection(associated_hashes))
            for sample_hash in references:
                indexed.setdefault(sample_hash, []).append(observation)
        current.sample_hash_observations = {
            sample_hash: tuple(items) for sample_hash, items in indexed.items()
        }
        current.counters["indexed_sample_observations"] = sum(
            len(items) for items in current.sample_hash_observations.values()
        )
        return current.sample_hash_observations

    def take_result(self, operation_key: str) -> _AdvisorToolResultSnapshot | None:
        result = self._results.pop(operation_key, None)
        if result is None:
            return None
        return _AdvisorToolResultSnapshot(output=thaw_json(result.output))

    async def reservation_cost(
        self,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
    ) -> Mapping[BudgetDimension, int]:
        """Do not estimate context before rendering the one prompt sent to Bridge."""
        del arguments
        del context
        return {}

    async def preview_dossier(
        self,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        """Prepare the same final dossier as execution without persisting or submitting it."""
        token = _CURRENT_ADVISOR_PREVIEW_ONLY.set(True)
        try:
            preview_timeout = _advisor_tool_seconds_limit(self._settings)
            return await self.execute(
                arguments,
                context,
                _execution_timeout_seconds=preview_timeout,
                _execution_deadline_monotonic=time.monotonic() + preview_timeout,
                _bridge_turns_remaining=1,
            )
        finally:
            _CURRENT_ADVISOR_PREVIEW_ONLY.reset(token)

    async def restricted_task_context_reference_values(
        self,
        investigation_id: UUID,
        subject_id: UUID,
        envelope: InvestigationEnvelope | None,
        references: Sequence[str],
    ) -> frozenset[str]:
        """Resolve task-context IDs and hashes linked to restricted samples.

        This uses the same canonical sample inventory and observation linkage
        checks as the advisor disclosure gate. Returned values are only for
        redacting a human-facing preview; they never change the consultation
        authorization decision.
        """
        restricted_hashes = await self._restricted_sample_hashes(
            investigation_id, subject_id, envelope
        )
        restricted_values = set(restricted_hashes)
        if not restricted_hashes:
            return frozenset()

        requested_values = {item.casefold() for item in references}
        observations = await self._list_observations(investigation_id)
        for observation in observations:
            observation_id = str(observation.id)
            observation_sha256 = observation.sha256
            if (
                observation_id.casefold() not in requested_values
                and observation_sha256.casefold() not in requested_values
            ):
                continue
            for sample_hash in restricted_hashes:
                if await self._observation_references_sample(observation, sample_hash):
                    restricted_values.add(observation_id)
                    restricted_values.add(observation_sha256)
                    break
        return frozenset(restricted_values)

    async def execute(
        self,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
        *,
        _editorial_batch_child: bool = False,
        _execution_timeout_seconds: int | None = None,
        _execution_deadline_monotonic: float | None = None,
        _bridge_turns_remaining: int | None = None,
        _reservation_operation_key: str | None = None,
    ) -> ToolResult:
        timing = _AdvisorStageTiming()
        token = _CURRENT_ADVISOR_TIMING.set(timing)
        context_token = _CURRENT_ADVISOR_CONTEXT.set(None)
        try:
            result = await self._execute(
                arguments,
                context,
                _editorial_batch_child=_editorial_batch_child,
                _execution_timeout_seconds=_execution_timeout_seconds,
                _execution_deadline_monotonic=_execution_deadline_monotonic,
                _bridge_turns_remaining=_bridge_turns_remaining,
                _reservation_operation_key=_reservation_operation_key,
            )
            return replace(result, output=timing.enrich(result.output))
        finally:
            _CURRENT_ADVISOR_CONTEXT.reset(context_token)
            _CURRENT_ADVISOR_TIMING.reset(token)

    async def _execute(
        self,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
        *,
        _editorial_batch_child: bool = False,
        _execution_timeout_seconds: int | None = None,
        _execution_deadline_monotonic: float | None = None,
        _bridge_turns_remaining: int | None = None,
        _reservation_operation_key: str | None = None,
    ) -> ToolResult:
        timing = _CURRENT_ADVISOR_TIMING.get()
        assert timing is not None
        try:
            raw_consultation_type = arguments.get("consultation_type")
            if not isinstance(raw_consultation_type, str):
                raise _AdvisorInputValidationError("consultation_type_required")
            consultation_type = raw_consultation_type
            if consultation_type not in ACCEPTED_CONSULTATION_TYPES:
                raise _AdvisorInputValidationError("consultation_type_unsupported")
            arguments = dict(arguments)
            revision_source_proposal_id: UUID | None = None
            raw_revision_source_id = arguments.get("revision_source_proposal_id")
            if raw_revision_source_id is not None:
                try:
                    revision_source_proposal_id = UUID(str(raw_revision_source_id))
                except (TypeError, ValueError) as exc:
                    raise _AdvisorInputValidationError("note_revision_source_invalid") from exc
                if consultation_type != "draft_text":
                    raise _AdvisorInputValidationError("note_revision_source_invalid")
                arguments["revision_source_proposal_id"] = str(revision_source_proposal_id)
            ignored_inputs: list[dict[str, Any]] = []
            known_fields = {
                "consultation_type",
                "question",
                "sample_sha256",
                "evidence_refs",
                "measurements",
                "opinion_id",
                "opinion_version",
                "form",
                "anchor",
                "block_type",
                "assertions",
                "units",
                "finding_refs",
                "revision_source_proposal_id",
                "task_context",
                TASK_CONTEXT_WARNINGS_ARGUMENT,
                "expected_dossier_sha256",
            }
            for field in tuple(arguments):
                if field not in known_fields:
                    ignored_inputs.append(
                        {
                            "field": _safe_ignored_advisor_field(field),
                            "reason": "unsupported_field",
                        }
                    )
                    arguments.pop(field, None)
            expected_dossier_sha256 = arguments.get("expected_dossier_sha256")
            if expected_dossier_sha256 is not None and (
                not isinstance(expected_dossier_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_dossier_sha256) is None
            ):
                raise _AdvisorInputValidationError("expected_dossier_sha256_invalid")
            question_was_provided = "question" in arguments
            raw_question = arguments.get("question", "")
            if not isinstance(raw_question, str):
                raise _AdvisorInputValidationError("question_invalid")
            question = raw_question.strip()
            question, malformed_claim_tokens = _sanitize_malformed_claim_tokens(question)
            for index, token in enumerate(malformed_claim_tokens):
                ignored_inputs.append(
                    {
                        "field": "question",
                        "index": index,
                        "reference": token,
                        "reason": "malformed_claim_token",
                    }
                )
            arguments["question"] = question
            if question_was_provided and not question:
                has_editorial_text_target = (
                    consultation_type == "draft_text"
                    and any(arguments.get(field) for field in ("units", "assertions"))
                ) or (
                    consultation_type == "review_text"
                    and any(
                        arguments.get(field)
                        for field in ("opinion_id", "units", "anchor", "form", "block_type")
                    )
                )
                if not has_editorial_text_target:
                    raise _AdvisorInputValidationError("question_invalid")
            raw_refs = arguments.get("evidence_refs", ())
            if not isinstance(raw_refs, (tuple, list)):
                ignored_inputs.append({"field": "evidence_refs", "reason": "invalid_list_ignored"})
                raw_refs = ()
            sample_sha256 = arguments.get("sample_sha256")
            if sample_sha256 is not None and (
                not isinstance(sample_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", sample_sha256) is None
            ):
                ignored_inputs.append(
                    {"field": "sample_sha256", "reason": "malformed_optional_hash"}
                )
                arguments.pop("sample_sha256", None)
            parsed_refs: list[UUID] = []
            seen_ref_ids: set[UUID] = set()
            for index, item in enumerate(raw_refs):
                try:
                    parsed_ref = UUID(str(item))
                except (TypeError, ValueError):
                    ignored_inputs.append(
                        {
                            "field": "evidence_refs",
                            "index": index,
                            "reason": "malformed_reference",
                        }
                    )
                    continue
                if parsed_ref in seen_ref_ids:
                    ignored_inputs.append(
                        {
                            "field": "evidence_refs",
                            "index": index,
                            "reference": str(parsed_ref),
                            "reason": "duplicate_reference",
                        }
                    )
                    continue
                seen_ref_ids.add(parsed_ref)
                parsed_refs.append(parsed_ref)
            evidence_refs = tuple(parsed_refs)
            operator_evidence_refs = evidence_refs
            if ignored_inputs:
                existing_ignored = self._ignored_advisor_inputs.get(context.idempotency_key, ())
                merged_ignored = list(existing_ignored)
                for item in ignored_inputs:
                    if item not in merged_ignored:
                        merged_ignored.append(item)
                self._ignored_advisor_inputs[context.idempotency_key] = tuple(merged_ignored)
            optional_fields = (
                ("opinion_id", "malformed_optional_reference"),
                ("opinion_version", "invalid_optional_version"),
                ("form", "unsupported_optional_value"),
                ("anchor", "invalid_optional_anchor"),
                ("block_type", "unsupported_optional_value"),
            )
            for field, reason in optional_fields:
                if field in arguments and not _valid_optional_advisor_field(
                    field, arguments[field]
                ):
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {"field": field, "reason": reason},
                    )
                    arguments.pop(field, None)
            for field, supported_types in _OPTIONAL_FIELD_CONSULTATIONS.items():
                if field in arguments and consultation_type not in supported_types:
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {"field": field, "reason": "unsupported_for_consultation_type"},
                    )
                    arguments.pop(field, None)
            if consultation_type == "review_text":
                if "anchor" in arguments and arguments.get("form", "body") != "analyst_note":
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {"field": "anchor", "reason": "anchor_requires_analyst_note_form"},
                    )
                    arguments.pop("anchor", None)
                if arguments.get("form") == "analyst_note" and not arguments.get("anchor"):
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {"field": "form", "reason": "analyst_note_anchor_missing"},
                    )
                    arguments.pop("form", None)
            if consultation_type == "draft_text":
                target_fields = tuple(
                    field for field in ("block_type", "form", "anchor") if field in arguments
                )
                raw_units = arguments.get("units")
                if target_fields and isinstance(raw_units, (tuple, list)) and raw_units:
                    for field in target_fields:
                        self._append_ignored_advisor_input(
                            context.idempotency_key,
                            {"field": field, "reason": "units_target_takes_precedence"},
                        )
                        arguments.pop(field, None)
                elif target_fields:
                    if "units" in arguments:
                        self._append_ignored_advisor_input(
                            context.idempotency_key,
                            {"field": "units", "reason": "invalid_optional_units_ignored"},
                        )
                        arguments.pop("units", None)
                    block_type = arguments.get("block_type")
                    if not isinstance(block_type, str):
                        raise _AdvisorInputValidationError("editorial_unit_target_invalid")
                    anchor = arguments.get("anchor")
                    target = {
                        "id": "U1",
                        "block_type": block_type,
                        "form": arguments.get(
                            "form", "analyst_note" if anchor is not None else "body"
                        ),
                        "anchor": anchor,
                    }
                    if "assertions" in arguments:
                        target["assertions"] = arguments.pop("assertions")
                    arguments["units"] = [target]
                    for field in target_fields:
                        arguments.pop(field, None)
            if "units" in arguments:
                raw_units = arguments.get("units")
                if consultation_type not in {"draft_text", "review_text"}:
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {"field": "units", "reason": "unsupported_for_consultation_type"},
                    )
                    arguments.pop("units", None)
                elif not isinstance(raw_units, (tuple, list)) or not raw_units:
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {"field": "units", "reason": "invalid_optional_units_ignored"},
                    )
                    arguments.pop("units", None)
                else:
                    normalized_units: list[dict[str, Any]] = []
                    allowed_unit_fields = {"id", "block_type", "form", "anchor", "assertions"}
                    required_unit_fields = {"id", "block_type", "form", "anchor"}
                    for index, raw_unit in enumerate(raw_units):
                        if not isinstance(raw_unit, Mapping):
                            self._append_ignored_advisor_input(
                                context.idempotency_key,
                                {
                                    "field": f"units[{index}]",
                                    "reason": "invalid_unit_ignored",
                                },
                            )
                            continue
                        extra_unit_fields = set(raw_unit) - allowed_unit_fields
                        if extra_unit_fields:
                            for field in sorted(extra_unit_fields, key=str):
                                safe_field = _safe_ignored_advisor_field(field)
                                self._append_ignored_advisor_input(
                                    context.idempotency_key,
                                    {
                                        "field": f"units[{index}].{safe_field}",
                                        "reason": "unsupported_field",
                                    },
                                )
                        candidate = {
                            key: value
                            for key, value in raw_unit.items()
                            if key in allowed_unit_fields
                        }
                        if not required_unit_fields.issubset(candidate):
                            self._append_ignored_advisor_input(
                                context.idempotency_key,
                                {
                                    "field": f"units[{index}]",
                                    "reason": "incomplete_unit_ignored",
                                },
                            )
                            continue
                        try:
                            _validate_editorial_unit_targets((*normalized_units, candidate))
                        except _AdvisorInputValidationError:
                            self._append_ignored_advisor_input(
                                context.idempotency_key,
                                {
                                    "field": f"units[{index}]",
                                    "reason": "invalid_or_duplicate_unit_ignored",
                                },
                            )
                            continue
                        normalized_units.append(candidate)
                    if normalized_units:
                        arguments["units"] = normalized_units
                    else:
                        arguments.pop("units", None)
        except _AdvisorInputValidationError as exc:
            return await self._input_failure(
                context,
                exc.reason_code,
                reference=exc.reference,
                cause_reason=exc.cause_reason,
                valid_targets=exc.valid_targets,
            )
        except (KeyError, TypeError, ValueError):
            return await self._input_failure(context, "advisor_arguments_invalid")
        evidence: tuple[EvidenceObservation, ...] = ()
        try:
            execution_clock = time.monotonic
            started_at = execution_clock()
            if _execution_timeout_seconds is None:
                execution_timeout_seconds, budget_refusal = _advisor_execution_timeout(
                    context, self._settings
                )
                if budget_refusal is not None:
                    return self._finish(context, _attest_advisor_pre_submission(budget_refusal))
            else:
                execution_timeout_seconds = _execution_timeout_seconds
            minimum_execution_seconds = _advisor_minimum_execution_seconds(self._settings)
            if minimum_execution_seconds is None:
                return self._finish(
                    context,
                    _attest_advisor_pre_submission(
                        _advisor_budget_refusal("bridge_phase_timeout_settings_invalid")
                    ),
                )
            execution_deadline_monotonic = (
                _execution_deadline_monotonic
                if _execution_deadline_monotonic is not None
                else started_at + execution_timeout_seconds
            )
            if (
                execution_timeout_seconds < minimum_execution_seconds
                or execution_deadline_monotonic - execution_clock() < minimum_execution_seconds
            ):
                return self._finish(
                    context,
                    _attest_advisor_pre_submission(
                        _advisor_budget_refusal("execution_window_below_minimum_before_preparation")
                    ),
                )
            bridge_turns_remaining = (
                _bridge_turns_remaining
                if _bridge_turns_remaining is not None
                else _advisor_reserved_bridge_turns(context)
            )
            editorial_units = arguments.get("units")
            if (
                consultation_type in {"draft_text", "review_text"}
                and isinstance(editorial_units, (list, tuple))
                and len(editorial_units) > 1
                and not _editorial_batch_child
            ):
                return await self._execute_editorial_batches(
                    arguments,
                    context,
                    editorial_units,
                    maximum_units=len(editorial_units),
                    execution_timeout_seconds=execution_timeout_seconds,
                    execution_deadline_monotonic=execution_deadline_monotonic,
                    bridge_turns_remaining=bridge_turns_remaining,
                )
            investigation = await self._get_investigation(context.investigation_id)
            if investigation is None:
                return self._finish(
                    context,
                    _attest_advisor_pre_submission(
                        ToolResult(
                            ToolInvocationStatus.UNAVAILABLE,
                            error_code="advisor_investigation_not_found",
                            output={"advisor_status": "unavailable"},
                        )
                    ),
                )
            self._record_repo_call()
            snapshot = await self._article_snapshots.resolve(investigation.synthesis_artifact_id)
            consultation_context = await self._make_consultation_context(
                context.investigation_id,
                investigation,
                snapshot,
            )
            _CURRENT_ADVISOR_CONTEXT.set(consultation_context)
            listed_observations = consultation_context.observations
            requested_refs = _requested_uuid_references(question)
            resolved_opinion_id = await self._resolved_question_opinion_id(
                context.investigation_id,
                consultation_type,
                question,
                arguments,
            )
            if resolved_opinion_id is not None:
                requested_refs = tuple(
                    item for item in requested_refs if item != resolved_opinion_id
                )
            labelled_observation_refs = set(_requested_observation_ids(question))
            labelled_finding_refs = set(_requested_finding_ids(question))
            listed_observation_ids = {
                item.id
                for item in listed_observations
                if item.investigation_id == context.investigation_id
            }
            current_findings = self._latest_findings(
                tuple(
                    item
                    for item in consultation_context.findings
                    if getattr(item, "investigation_id", context.investigation_id)
                    == context.investigation_id
                )
            )
            available_finding_ids = {item.id for item in current_findings}
            draft_finding_refs: tuple[UUID, ...] = ()
            if consultation_type == "draft_text" and "finding_refs" in arguments:
                raw_finding_refs = arguments.get("finding_refs", ())
                if not isinstance(raw_finding_refs, (tuple, list)):
                    raise _AdvisorInputValidationError("finding_refs_invalid")
                parsed_draft_finding_refs: list[UUID] = []
                for raw_finding_ref in raw_finding_refs:
                    try:
                        parsed_draft_finding_refs.append(UUID(str(raw_finding_ref)))
                    except (TypeError, ValueError) as exc:
                        raise _AdvisorInputValidationError("finding_refs_invalid") from exc
                draft_finding_refs = tuple(dict.fromkeys(parsed_draft_finding_refs))
                if set(draft_finding_refs) - available_finding_ids:
                    raise _AdvisorInputValidationError("finding_refs_invalid")
                arguments["finding_refs"] = [str(item) for item in draft_finding_refs]
            for requested_ref in requested_refs:
                available = (
                    requested_ref in listed_observation_ids
                    if requested_ref in labelled_observation_refs
                    else requested_ref in available_finding_ids
                    if requested_ref in labelled_finding_refs
                    else requested_ref in listed_observation_ids
                    or requested_ref in available_finding_ids
                )
                if not available:
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {
                            "field": (
                                "evidence_refs"
                                if requested_ref in labelled_observation_refs
                                else "finding_refs"
                                if requested_ref in labelled_finding_refs
                                else "question"
                            ),
                            "reference": str(requested_ref),
                            "reason": "reference_not_resolvable",
                        },
                    )
            requested_refs = tuple(
                item
                for item in requested_refs
                if item in listed_observation_ids or item in available_finding_ids
            )
            question_refs = tuple(item for item in requested_refs if item in listed_observation_ids)
            if question_refs:
                evidence_refs = tuple(dict.fromkeys((*evidence_refs, *question_refs)))
            pacing_result = await self._check_advisor_limits(
                context.investigation_id,
                g2_bridge_turns_remaining=context.budget.remaining.get(
                    BudgetDimension.BRIDGE_TURNS
                ),
                observations=listed_observations,
            )
            if pacing_result is not None:
                return self._finish(context, _attest_advisor_pre_submission(pacing_result))
            explicit_evidence = await self._load_cited_evidence(context, evidence_refs)
            evidence_refs = tuple(item.id for item in explicit_evidence)
            # Invocation parameters audit the operator's explicit selector. Question
            # citations and automatically assembled observations belong to the dossier.
            operator_evidence_ref_set = set(operator_evidence_refs)
            normalized_operator_refs = tuple(
                item.id for item in explicit_evidence if item.id in operator_evidence_ref_set
            )
            if "evidence_refs" in arguments:
                arguments["evidence_refs"] = [str(item) for item in normalized_operator_refs]
            auto_evidence = tuple(
                sorted(
                    (
                        item
                        for item in listed_observations
                        if item.source not in {ADVISOR_TOOL_NAME, ADVISOR_RESPONSE_SOURCE}
                    ),
                    key=lambda item: (item.observed_at, str(item.id)),
                    reverse=True,
                )
            )
            evidence_by_id = {item.id: item for item in (*explicit_evidence, *auto_evidence)}
            evidence = tuple(evidence_by_id.values())
            sample_sha256 = arguments.get("sample_sha256")
            if isinstance(sample_sha256, str) and sample_sha256:
                sample_observation_index = await self._ensure_sample_reference_index()
                prioritized_observation_ids = {
                    observation.id
                    for observation in sample_observation_index.get(sample_sha256, ())
                }
                prioritized = []
                remaining = []
                for item in evidence:
                    if item.id in prioritized_observation_ids:
                        prioritized.append(item)
                    else:
                        remaining.append(item)
                evidence = tuple((*prioritized, *remaining))
            requested_finding_ids: tuple[UUID, ...] = draft_finding_refs
            finding_rows: tuple[Any, ...] = (
                current_findings if consultation_type == "draft_text" else ()
            )
            listed_findings: tuple[Any, ...] | None = consultation_context.findings
            if consultation_type in {"plan_investigation", "pivot_strategy", "figure_plan"}:
                if consultation_type == "figure_plan":
                    raw_finding_refs = arguments.get("finding_refs", ())
                    if not isinstance(raw_finding_refs, (tuple, list)):
                        self._append_ignored_advisor_input(
                            context.idempotency_key,
                            {"field": "finding_refs", "reason": "invalid_list_ignored"},
                        )
                        raw_finding_refs = ()
                    parsed_finding_refs: list[UUID] = []
                    seen_finding_refs: set[UUID] = set()
                    for index, raw_ref in enumerate(raw_finding_refs):
                        try:
                            finding_ref = UUID(str(raw_ref))
                        except (TypeError, ValueError):
                            self._append_ignored_advisor_input(
                                context.idempotency_key,
                                {
                                    "field": "finding_refs",
                                    "index": index,
                                    "reason": "malformed_reference",
                                },
                            )
                            continue
                        if finding_ref in seen_finding_refs:
                            self._append_ignored_advisor_input(
                                context.idempotency_key,
                                {
                                    "field": "finding_refs",
                                    "index": index,
                                    "reference": str(finding_ref),
                                    "reason": "duplicate_reference",
                                },
                            )
                            continue
                        seen_finding_refs.add(finding_ref)
                        parsed_finding_refs.append(finding_ref)
                    requested_ids = tuple(parsed_finding_refs)
                    requested_finding_ids = requested_ids
                else:
                    requested_ids = ()
                listed_findings = consultation_context.findings
                finding_rows = self._latest_findings(
                    tuple(
                        item
                        for item in listed_findings
                        if getattr(item, "investigation_id", context.investigation_id)
                        == context.investigation_id
                    )
                )
                if requested_finding_ids:
                    available_finding_ids = {item.id for item in finding_rows}
                    for missing_ref in set(requested_finding_ids) - available_finding_ids:
                        self._append_ignored_advisor_input(
                            context.idempotency_key,
                            {
                                "field": "finding_refs",
                                "reference": str(missing_ref),
                                "reason": "reference_not_resolvable",
                            },
                        )
                    requested_finding_ids = tuple(
                        item for item in requested_finding_ids if item in available_finding_ids
                    )
                    requested_ids = requested_finding_ids
                if "finding_refs" in arguments:
                    arguments["finding_refs"] = [str(item) for item in requested_ids]
                linked_observation_ids = tuple(
                    dict.fromkeys(
                        ref
                        for finding in finding_rows
                        if not requested_ids or finding.id in requested_ids
                        for ref in getattr(finding, "observation_refs", ())
                    )
                )
                if linked_observation_ids:
                    linked_evidence = await self._load_evidence(
                        context.investigation_id, linked_observation_ids
                    )
                    evidence_by_id = {item.id: item for item in (*evidence, *linked_evidence)}
                    evidence = tuple(evidence_by_id.values())
            if sample_sha256 is not None:
                associations = await self._list_sample_associations(context.investigation_id)
                if not any(
                    getattr(item, "sample_sha256", None) == sample_sha256 for item in associations
                ):
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {
                            "field": "sample_sha256",
                            "reference": sample_sha256,
                            "reason": "sample_hash_not_associated",
                        },
                    )
                    arguments.pop("sample_sha256", None)
                    sample_sha256 = None
            if sample_sha256 is not None:
                sample_rows = await self._list_subject_samples(investigation.subject_id)
                matching_samples = tuple(
                    item
                    for item in sample_rows
                    if getattr(item, "expected_hash", None) == sample_sha256
                    or getattr(item, "source_object_id", None) == sample_sha256
                )
                if not matching_samples:
                    self._append_ignored_advisor_input(
                        context.idempotency_key,
                        {
                            "field": "sample_sha256",
                            "reference": sample_sha256,
                            "reason": "sample_hash_unavailable",
                        },
                    )
                    arguments.pop("sample_sha256", None)
                    sample_sha256 = None
                    matching_samples = ()
            if sample_sha256 is not None:
                restrictions = tuple(
                    sorted(
                        {
                            reason
                            for item in matching_samples
                            for reason in _sample_disclosure_restriction_sources(
                                item,
                                context.envelope,
                                disclosure_profile=self._disclosure_policy.profile,
                            )
                        }
                    )
                )
                if restrictions:
                    reason_text = ", ".join(
                        reason.replace("tlp_red", "TLP RED")
                        .replace("tlp_above_envelope_bound", "TLP above the approved envelope")
                        .replace("external_llm_disallowed", "external LLM disallowed")
                        .replace("license_restriction", "sample licence restriction")
                        for reason in restrictions
                    )
                    return self._finish(
                        context,
                        _attest_advisor_pre_submission(
                            ToolResult(
                                ToolInvocationStatus.POLICY_DENIED,
                                observation_refs=tuple(item.id for item in evidence),
                                error_code="advisor_disclosure_restricted",
                                message=(
                                    "Selected sample is blocked from Bridge disclosure: "
                                    f"{reason_text}."
                                ),
                                output={
                                    "advisor_status": "disclosure_restricted",
                                    "failure_stage": "sample_disclosure_restricted",
                                    "failure_reason": "sample_disclosure_policy",
                                    "confirmed_non_execution": True,
                                    "bridge_turns_consumed": 0,
                                    "usable": False,
                                },
                            )
                        ),
                    )
            restricted_sample_hashes = await self._restricted_sample_hashes(
                context.investigation_id, investigation.subject_id, context.envelope
            )
            restricted_prompt_identifiers = await self._restricted_sample_prompt_identifiers(
                context.investigation_id,
                investigation.subject_id,
                context.envelope,
                restricted_sample_hashes,
            )
            restricted_evidence_refs: tuple[UUID, ...] = ()
            restricted_evidence: tuple[EvidenceObservation, ...] = ()
            if restricted_sample_hashes:
                restricted_ids = []
                restricted_items: list[EvidenceObservation] = []
                for item in evidence:
                    for sample_hash in restricted_sample_hashes:
                        if await self._observation_references_sample(item, sample_hash):
                            restricted_ids.append(item.id)
                            restricted_items.append(item)
                            break
                restricted_evidence_refs = tuple(dict.fromkeys(restricted_ids))
                restricted_evidence = tuple({item.id: item for item in restricted_items}.values())
                restricted_id_set = set(restricted_evidence_refs)
                evidence = tuple(item for item in evidence if item.id not in restricted_id_set)
            protected_refs = set(evidence_refs)
            if requested_finding_ids:
                protected_refs.update(
                    ref
                    for finding in finding_rows
                    if finding.id in requested_finding_ids
                    for ref in getattr(finding, "observation_refs", ())
                )
            if set(restricted_evidence_refs).intersection(protected_refs):
                sample_trace = await self._restricted_sample_association_trace(
                    context.investigation_id,
                    restricted_sample_hashes,
                    restricted_evidence,
                    envelope=context.envelope,
                )
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "disclosure_restricted",
                        "preflight_status": "POLICY_BLOCKED",
                        "failure_stage": "sample_disclosure_restricted",
                        "failure_reason": "sample_disclosure_policy",
                        "disclosure_restricted_refs": [
                            str(item) for item in restricted_evidence_refs
                        ],
                        "disclosure_restricted_sample_count": len(
                            {row["sample_sha256"] for row in sample_trace}
                        ),
                        "disclosure_restricted_sample_association_count": sum(
                            1 for row in sample_trace if row["association_id"] is not None
                        ),
                        "disclosure_restricted_observation_count": len(restricted_evidence_refs),
                        "disclosure_restricted_sample_associations": sample_trace,
                        "missing_refs": [str(item) for item in restricted_evidence_refs],
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_disclosure_restricted",
                )
            if not self._disclosure_policy.allows_disclosure(
                InvestigationService.bridge_disclosure_allowed(snapshot, context.envelope),
                envelope_exists=context.envelope is not None,
                family="advisor.consult",
            ):
                return self._finish(
                    context,
                    _attest_advisor_pre_submission(
                        ToolResult(
                            ToolInvocationStatus.POLICY_DENIED,
                            observation_refs=evidence_refs,
                            error_code="POLICY_DENIED",
                            output={
                                "advisor_status": "policy_denied",
                                "preflight_status": "POLICY_BLOCKED",
                                "missing_refs": [],
                            },
                            message="External disclosure policy denied this Bridge consultation.",
                        )
                    ),
                )
            revision_target: dict[str, Any] | None = None
            if revision_source_proposal_id is not None:
                if self._revision_source_service is None:
                    return await self._input_failure(context, "note_revision_source_invalid")
                try:
                    source = await self._revision_source_service.load_revision_source(
                        context.investigation_id, revision_source_proposal_id
                    )
                except (NoteProposalError, AttributeError, TypeError, ValueError):
                    return await self._input_failure(context, "note_revision_source_invalid")
                units = arguments.get("units", ())
                matching_target = (
                    any(
                        isinstance(unit, Mapping)
                        and unit.get("anchor") == source.anchor
                        and unit.get("form") == "analyst_note"
                        and unit.get("block_type") == source.bridge_block_type
                        for unit in units
                    )
                    if isinstance(units, (tuple, list))
                    else False
                )
                supplied_observations = {
                    str(item)
                    for item in arguments.get("evidence_refs", ())
                    if isinstance(item, str)
                }
                supplied_findings = {
                    str(item) for item in arguments.get("finding_refs", ()) if isinstance(item, str)
                }
                if (
                    not matching_target
                    or not {str(item) for item in source.observation_refs}.issubset(
                        supplied_observations
                    )
                    or not {str(item) for item in source.finding_refs}.issubset(supplied_findings)
                ):
                    return await self._input_failure(context, "note_revision_reference_unresolved")
                revision_target = {
                    "proposal_id": str(source.proposal_id),
                    "text": source.text,
                    "text_sha256": source.text_sha256,
                    "references": [dict(item) for item in source.references],
                }
            unassociated_hash_evidence: tuple[EvidenceObservation, ...] = ()
            if consultation_type not in _EDITORIAL_CONSULTATION_TYPES:
                (
                    evidence,
                    unassociated_hash_evidence,
                ) = await self._split_unassociated_hash_observations(
                    context.investigation_id, evidence, protected_refs
                )
            evidence, vt_report_omissions = await self._filter_uncitable_vt_file_observations(
                evidence
            )
            if vt_report_omissions:
                omitted_ids = {UUID(item["id"]) for item in vt_report_omissions}
                explicit_evidence = tuple(
                    item for item in explicit_evidence if item.id not in omitted_ids
                )
                arguments["evidence_refs"] = [
                    str(item.id)
                    for item in explicit_evidence
                    if item.id in operator_evidence_ref_set
                ]
            try:
                prompt_data = await self._consultation_data(
                    consultation_type=consultation_type,
                    investigation_id=context.investigation_id,
                    investigation=investigation,
                    snapshot=snapshot,
                    evidence=evidence,
                    arguments=arguments,
                    context=context,
                    question=question,
                )
            except _AdvisorInputValidationError as exc:
                review_selector_errors = {
                    "opinion_reference_invalid",
                    "opinion_version_invalid",
                    "opinion_not_found",
                    "opinion_review_targets_unavailable",
                    "editorial_unit_invalid",
                    "editorial_unit_target_invalid",
                    "opinion_target_invalid",
                }
                if (
                    consultation_type != "review_text"
                    or exc.reason_code not in review_selector_errors
                ):
                    raise
                if exc.reason_code in {"opinion_not_found", "opinion_reference_invalid"}:
                    arguments["opinion_id"] = str(
                        investigation_opinion_id(context.investigation_id)
                    )
                    arguments.pop("opinion_version", None)
                elif exc.reason_code == "opinion_version_invalid":
                    arguments.pop("opinion_version", None)
                for field in ("units", "form", "anchor", "block_type"):
                    arguments.pop(field, None)
                self._append_ignored_advisor_input(
                    context.idempotency_key,
                    {
                        "field": "review_text",
                        "reason": "optional_review_selector_unavailable",
                    },
                )
                prompt_data = await self._consultation_data(
                    consultation_type=consultation_type,
                    investigation_id=context.investigation_id,
                    investigation=investigation,
                    snapshot=snapshot,
                    evidence=evidence,
                    arguments=arguments,
                    context=context,
                    question=question,
                )
            if revision_target is not None:
                prompt_data["revision_target"] = revision_target
            if vt_report_omissions:
                prompt_data["_advisor_omissions"] = [
                    *prompt_data.get("_advisor_omissions", ()),
                    *vt_report_omissions,
                ]
            input_warnings = prompt_data.pop("_input_warnings", [])
            for ignored_input in self._ignored_advisor_inputs.get(context.idempotency_key, ()):
                if not isinstance(ignored_input, Mapping):
                    continue
                warning = {
                    "field": _safe_ignored_advisor_field(ignored_input.get("field")),
                    "code": "optional_input_omitted",
                    "detail_safe": (
                        "An optional selection was malformed, unavailable, or duplicated "
                        "and was omitted from the consultation."
                    ),
                }
                if warning not in input_warnings:
                    input_warnings.append(warning)
            if unassociated_hash_evidence:
                prompt_data["_disclosure_omissions"] = [
                    *prompt_data.get("_disclosure_omissions", ()),
                    *(
                        {
                            "kind": "observation",
                            "id": str(item.id),
                            "sha256": item.sha256,
                            "source_ref": {
                                "kind": "observation",
                                "id": str(item.id),
                                "sha256": item.sha256,
                            },
                            "reason": (
                                "Intentionally omitted: not disclosable under current policy "
                                "because its sample hash is not associated with this "
                                "investigation."
                            ),
                        }
                        for item in unassociated_hash_evidence
                    ),
                ]
            if restricted_evidence:
                existing_omissions = list(prompt_data.get("_disclosure_omissions", ()))
                existing_omissions.extend(
                    {
                        "kind": "observation",
                        "id": str(item.id),
                        "sha256": item.sha256,
                        "source_ref": {
                            "kind": "observation",
                            "id": str(item.id),
                            "sha256": item.sha256,
                        },
                        "reason": (
                            "Intentionally omitted: not disclosable under current policy "
                            "because its associated sample is restricted."
                        ),
                    }
                    for item in restricted_evidence
                )
                prompt_data["_disclosure_omissions"] = existing_omissions
            if restricted_sample_hashes:
                resolved_evidence_ref_values: list[UUID] = []
                for item in prompt_data.get("evidence", ()):
                    if not isinstance(item, Mapping) or not isinstance(
                        item.get("evidence_id"), str
                    ):
                        continue
                    try:
                        resolved_evidence_ref_values.append(UUID(item["evidence_id"]))
                    except ValueError:
                        continue

                prompt_finding_ids: set[UUID] = set()
                for item in prompt_data.get("findings", ()):
                    if not isinstance(item, Mapping) or not isinstance(item.get("finding_id"), str):
                        continue
                    try:
                        prompt_finding_ids.add(UUID(item["finding_id"]))
                    except ValueError:
                        continue

                finding_observation_refs: dict[UUID, tuple[UUID, ...]] = {}
                if prompt_finding_ids:
                    current_findings = await self._list_findings(context.investigation_id)
                    for finding in current_findings:
                        finding_id = getattr(finding, "id", None)
                        if (
                            finding_id not in prompt_finding_ids
                            or getattr(finding, "investigation_id", None)
                            != context.investigation_id
                        ):
                            continue
                        linked_refs = tuple(
                            ref
                            for ref in getattr(finding, "observation_refs", ())
                            if isinstance(ref, UUID)
                        )
                        finding_observation_refs[finding_id] = linked_refs
                        resolved_evidence_ref_values.extend(linked_refs)

                unresolved_finding_ids = prompt_finding_ids.difference(finding_observation_refs)
                resolved_evidence_refs = tuple(dict.fromkeys(resolved_evidence_ref_values))
                resolved_evidence = await self._load_evidence(
                    context.investigation_id, resolved_evidence_refs
                )
                restricted_resolved_refs: list[UUID] = []
                restricted_resolved_items: list[EvidenceObservation] = []
                restricted_finding_ids: list[UUID] = []
                for item in resolved_evidence:
                    references_restricted_sample = False
                    for sample_hash in restricted_sample_hashes:
                        if await self._observation_references_sample(item, sample_hash):
                            references_restricted_sample = True
                            break
                    if references_restricted_sample:
                        restricted_resolved_refs.append(item.id)
                        restricted_resolved_items.append(item)
                        restricted_finding_ids.extend(
                            finding_id
                            for finding_id, observation_refs in finding_observation_refs.items()
                            if item.id in observation_refs
                        )
                if restricted_resolved_refs or unresolved_finding_ids:
                    restricted_finding_ids.extend(unresolved_finding_ids)
                    sample_trace = await self._restricted_sample_association_trace(
                        context.investigation_id,
                        restricted_sample_hashes,
                        tuple(restricted_resolved_items),
                        envelope=context.envelope,
                        finding_observation_refs=finding_observation_refs,
                    )
                    return await self._persist_preflight_failure(
                        context,
                        consultation_type=consultation_type,
                        evidence_refs=tuple(
                            item.id for item in evidence if item.id not in restricted_resolved_refs
                        ),
                        output={
                            "advisor_status": "disclosure_restricted",
                            "preflight_status": "POLICY_BLOCKED",
                            "failure_stage": "sample_disclosure_restricted",
                            "failure_reason": "sample_disclosure_policy",
                            "disclosure_restricted_refs": [
                                str(item) for item in restricted_resolved_refs
                            ],
                            "disclosure_restricted_sample_count": len(
                                {row["sample_sha256"] for row in sample_trace}
                            ),
                            "disclosure_restricted_sample_association_count": sum(
                                1 for row in sample_trace if row["association_id"] is not None
                            ),
                            "disclosure_restricted_observation_count": len(
                                restricted_resolved_refs
                            ),
                            "disclosure_restricted_sample_associations": sample_trace,
                            "missing_refs": [str(item) for item in restricted_resolved_refs],
                            **(
                                {
                                    "disclosure_restricted_finding_refs": [
                                        str(item) for item in dict.fromkeys(restricted_finding_ids)
                                    ]
                                }
                                if restricted_finding_ids
                                else {}
                            ),
                            "confirmed_non_execution": True,
                            "bridge_turns_consumed": 0,
                            "usable": False,
                        },
                        error_code="advisor_disclosure_restricted",
                    )
            restricted_finding_refs = _drop_findings_linked_to_restricted_evidence(
                prompt_data, restricted_evidence_refs
            )
            requested_finding_refs = (
                {str(item) for item in arguments.get("finding_refs", ()) if isinstance(item, str)}
                if isinstance(arguments.get("finding_refs", ()), (list, tuple))
                else set()
            )
            if restricted_finding_refs and requested_finding_refs.intersection(
                restricted_finding_refs
            ):
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "disclosure_restricted",
                        "preflight_status": "POLICY_BLOCKED",
                        "failure_stage": "finding_disclosure_restricted",
                        "failure_reason": "sample_disclosure_policy",
                        "disclosure_restricted_finding_refs": list(restricted_finding_refs),
                        "missing_refs": list(restricted_finding_refs),
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_disclosure_restricted",
                )
            explicit_observation_refs = list(
                dict.fromkeys(str(item.id) for item in explicit_evidence)
            )
            if consultation_type == "figure_plan":
                explicit_observation_refs.extend(
                    str(reference)
                    for finding in prompt_data.get("findings", ())
                    if isinstance(finding, Mapping)
                    for reference in finding.get("observation_refs", ())
                    if isinstance(reference, str)
                )
            prompt_data["evidence_refs"] = list(dict.fromkeys(explicit_observation_refs))
            prompt_data, secret_findings, secret_omissions = _sanitize_advisor_prompt_secrets(
                prompt_data,
                explicit_reference_ids=frozenset(explicit_observation_refs),
                settings=self._settings,
            )
            redacted_secret_count = len(secret_findings)
            sanitized_revision = prompt_data.get("revision_target")
            if revision_target is not None and (
                not isinstance(sanitized_revision, Mapping)
                or sanitized_revision.get("text") != revision_target.get("text")
            ):
                return await self._persist_preflight_refusal(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    reason="autowork_credential_or_signed_url_detected",
                    redacted_secret_count=max(1, redacted_secret_count),
                    secret_findings=secret_findings,
                )
            if _marked_secret_field_survives(prompt_data, settings=self._settings):
                remaining_findings = _contains_encoded_operational_secrets(
                    prompt_data, settings=self._settings
                )
                safe_findings = tuple(
                    {
                        (item.location, item.secret_type): item
                        for item in (*secret_findings, *remaining_findings)
                    }.values()
                )
                if not safe_findings:
                    safe_findings = (PublicationSecretFinding("$", "configured_credential"),)
                return await self._persist_preflight_refusal(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    reason="autowork_credential_or_signed_url_detected",
                    redacted_secret_count=max(redacted_secret_count, len(safe_findings)),
                    secret_findings=safe_findings,
                )
            redacted_evidence_ids: set[str] = set()
            for section in ("evidence", "measured_facts"):
                rows = prompt_data.get(section, ())
                if not isinstance(rows, (list, tuple)):
                    continue
                for source_row in rows:
                    if not isinstance(
                        source_row, Mapping
                    ) or not _contains_advisor_redaction_marker(source_row):
                        continue
                    evidence_id = source_row.get("evidence_id", source_row.get("id"))
                    if isinstance(evidence_id, str):
                        redacted_evidence_ids.add(evidence_id)
            for row in prompt_data.get("evidence", ()):
                if not isinstance(row, dict):
                    continue
                identifier = row.get("evidence_id", row.get("id"))
                if (
                    not isinstance(identifier, str)
                    or identifier not in explicit_observation_refs
                    or identifier not in redacted_evidence_ids
                ):
                    continue
                excerpts = row.get("content_excerpts", ())
                existing_excerpts = (
                    [dict(item) for item in excerpts if isinstance(item, Mapping)]
                    if isinstance(excerpts, (list, tuple))
                    else []
                )
                if not any(
                    item.get("title") == "Service credential fragment redacted"
                    for item in existing_excerpts
                ):
                    row["content_excerpts"] = [
                        *existing_excerpts,
                        {
                            "kind": "text",
                            "title": "Service credential fragment redacted",
                            "text": "[redacted-autowork-credential]",
                        },
                    ]
            if secret_omissions:
                input_warnings.extend(
                    {
                        "field": "evidence",
                        "code": "autowork_credential_evidence_omitted",
                        "detail_safe": f"Automatically added evidence {item['id']} was omitted.",
                    }
                    for item in secret_omissions
                )
            if secret_findings:
                has_cited_redaction = any(
                    item.location.startswith(("$.evidence[", "$.measured_facts["))
                    for item in secret_findings
                )
                existing_question = prompt_data.get("question")
                redaction_notice = (
                    "AutoWork removed a service credential from the cited evidence. "
                    "The redacted fragment is [redacted-autowork-credential]."
                    if has_cited_redaction
                    else "AutoWork removed a service credential before submission. "
                    "The redacted fragment is [redacted-autowork-credential]."
                )
                prompt_data["question"] = (
                    f"{existing_question}\n\n{redaction_notice}"
                    if isinstance(existing_question, str) and existing_question.strip()
                    else redaction_notice
                )
                input_warnings.extend(
                    {
                        "field": "evidence",
                        "code": "autowork_credential_redacted",
                        "detail_safe": (
                            "A cited evidence fragment was redacted before Bridge submission."
                        ),
                        "location": item.location,
                        "secret_type": item.secret_type,
                    }
                    for item in secret_findings
                )
            prompt_data["_context_unavailable"] = [
                *(
                    item
                    for item in prompt_data.get("_context_unavailable", ())
                    if isinstance(item, Mapping)
                ),
                *_advisor_input_context_gaps(input_warnings),
            ]
            dossier_started_at = time.perf_counter()
            timing.mark("dossier_rendering")
            dossier = build_advisor_dossier(
                prompt_data,
                envelope=context.envelope,
                disclosure_profile=self._disclosure_policy.profile,
            )
            prompt_data["dossier_manifest"] = [dict(item) for item in dossier.manifest]
            prompt_data["dossier_text"] = dossier.text
            prompt_data["dossier_sha256"] = dossier.sha256
            prompt_data["dossier_bytes"] = dossier.byte_size
            prompt_data["transmitted_refs"] = _transmitted_refs_for_dossier(
                prompt_data, snapshot, dossier.manifest
            )
            source_document_warnings: list[dict[str, str]] = []
            external_effect_evidence_refs = await _advisor_external_effect_evidence_refs(
                _prompt_transmitted_refs(prompt_data),
                evidence,
                observation_repository=self._observations,
                investigation_id=context.investigation_id,
                snapshot=snapshot,
                synthesis_artifact_id=investigation.synthesis_artifact_id,
                source_document_repository=self._source_documents,
                blob_repository=self._blobs,
                record_repo_call=self._record_repo_call,
                warnings=source_document_warnings,
            )
            if source_document_warnings:
                input_warnings.extend(source_document_warnings)
                omitted_source_document_ids = {
                    item.get("reference")
                    for item in source_document_warnings
                    if isinstance(item.get("reference"), str)
                }
                prompt_data["transmitted_refs"] = [
                    item
                    for item in prompt_data["transmitted_refs"]
                    if not (
                        item.get("kind") == "source_document"
                        and item.get("id") in omitted_source_document_ids
                    )
                ]
                prompt_data["_context_unavailable"] = [
                    *prompt_data["_context_unavailable"],
                    *_advisor_input_context_gaps(source_document_warnings),
                ]
                dossier = build_advisor_dossier(
                    prompt_data,
                    envelope=context.envelope,
                    disclosure_profile=self._disclosure_policy.profile,
                )
                prompt_data["dossier_manifest"] = [dict(item) for item in dossier.manifest]
                prompt_data["dossier_text"] = dossier.text
                prompt_data["dossier_sha256"] = dossier.sha256
                prompt_data["dossier_bytes"] = dossier.byte_size
            prompt_data["observation_refs"] = [
                item["id"]
                for item in prompt_data["transmitted_refs"]
                if item["kind"] == "observation"
            ]
            missing_revision_aliases = _missing_revision_aliases(prompt_data, dossier)
            if missing_revision_aliases:
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "needs_review",
                        "failure_stage": "revision_reference_mapping",
                        "failure_reason": "source_alias_missing_current_dossier",
                        "unresolved_revision_aliases": missing_revision_aliases,
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="note_revision_reference_unresolved",
                )
            prompt = _fit_advisor_prompt(consultation_type, prompt_data, dossier=dossier)
            initial_preflight = evaluate_advisor_evidence_preflight(prompt_data, dossier, prompt)
            preflight_context_gaps = advisor_preflight_context_gaps(initial_preflight)
            if preflight_context_gaps:
                prompt_data["_context_unavailable"] = [
                    *prompt_data["_context_unavailable"],
                    *preflight_context_gaps,
                ]
                input_warnings.extend(
                    {
                        "field": "evidence_preflight",
                        "code": "canonical_context_unavailable",
                        "detail_safe": (
                            "Some requested canonical context is not loaded; Bridge will receive "
                            "the available dossier and can ask for the missing source."
                        ),
                        "missing": item["missing"],
                        "tool_hint": item["tool"],
                    }
                    for item in preflight_context_gaps
                )
                next_action_hint = initial_preflight.get("next_action")
                dossier = build_advisor_dossier(
                    prompt_data,
                    envelope=context.envelope,
                    disclosure_profile=self._disclosure_policy.profile,
                )
                prompt_data["dossier_manifest"] = [dict(item) for item in dossier.manifest]
                prompt_data["dossier_text"] = dossier.text
                prompt_data["dossier_sha256"] = dossier.sha256
                prompt_data["dossier_bytes"] = dossier.byte_size
                missing_revision_aliases = _missing_revision_aliases(prompt_data, dossier)
                if missing_revision_aliases:
                    return await self._persist_preflight_failure(
                        context,
                        consultation_type=consultation_type,
                        evidence_refs=tuple(item.id for item in evidence),
                        output={
                            "advisor_status": "needs_review",
                            "failure_stage": "revision_reference_mapping",
                            "failure_reason": "source_alias_missing_current_dossier",
                            "unresolved_revision_aliases": missing_revision_aliases,
                            "confirmed_non_execution": True,
                            "bridge_turns_consumed": 0,
                            "usable": False,
                        },
                        error_code="note_revision_reference_unresolved",
                    )
                prompt = _fit_advisor_prompt(consultation_type, prompt_data, dossier=dossier)
            else:
                next_action_hint = None
            prompt_data["advisor_context_omissions"] = [
                dict(item)
                for item in prompt_data.get("_context_unavailable", ())
                if isinstance(item, Mapping)
            ]
            prompt, initial_redaction_count = redact_restricted_prompt(
                prompt, restricted_prompt_identifiers
            )
            if prompt_leaks_restricted(prompt, restricted_prompt_identifiers):
                leak = RestrictedSamplePromptLeak()
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "refused",
                        "failure_stage": "restricted_sample_prompt_gate",
                        "failure_reason": "restricted_sample_reference_remained_after_redaction",
                        "next_action": str(leak),
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_restricted_prompt_remains",
                )
            if initial_redaction_count:
                prompt_data["prompt_redaction_audit_note"] = RESTRICTED_SAMPLE_PROMPT_AUDIT_NOTE
            self._record_prompt_sample_hashes(context.investigation_id, prompt, prompt_data)
            encoded = prompt.encode("utf-8")
            timing.record_elapsed("dossier_rendering_ms", time.perf_counter() - dossier_started_at)
            if timing is not None:
                timing.mark(
                    "dossier_ready",
                    duration_name="dossier_build",
                    from_stage="advisor_started",
                )
            reservation_key = _reservation_operation_key or context.idempotency_key
            if _critical_prompt_data_was_truncated(consultation_type, prompt_data):
                size_block_completeness = evaluate_advisor_evidence_preflight(
                    prompt_data, dossier, prompt
                )
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "context_incomplete",
                        "preflight_status": "TECHNICAL_BLOCKED",
                        "usable": False,
                        "failure_stage": "required_input_truncated",
                        "failure_reason": "required_input_truncated",
                        "context_bytes": len(encoded),
                        "dossier_sha256": dossier.sha256,
                        "dossier_bytes": dossier.byte_size,
                        "dossier_manifest": [dict(item) for item in dossier.manifest],
                        "missing_refs": size_block_completeness["missing_refs"],
                        "completeness_counts": size_block_completeness["counts"],
                        "completeness_manifest": size_block_completeness["items"],
                        "truncated_fields": sorted(
                            key
                            for key, value in prompt_data.get("truncation", {}).items()
                            if value is True
                        ),
                        **(
                            {
                                "disclosure_restricted_refs": [
                                    str(item) for item in restricted_evidence_refs
                                ]
                            }
                            if restricted_evidence_refs
                            else {}
                        ),
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                    },
                    error_code="advisor_required_input_truncated",
                )
            evidence_preflight = evaluate_advisor_evidence_preflight(prompt_data, dossier, prompt)
            prompt_data["evidence_preflight"] = evidence_preflight
            if evidence_preflight["status"] == "TECHNICAL_BLOCKED":
                missing_rows = evidence_preflight["missing_refs"]
                first_cause = (
                    dict(missing_rows[0])
                    if isinstance(missing_rows, list) and missing_rows
                    else {
                        "ref": "canonical_source",
                        "reason": "Canonical source could not be verified.",
                    }
                )
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "technical_blocked",
                        "preflight_status": "TECHNICAL_BLOCKED",
                        "failure_stage": "evidence_preflight",
                        "failure_reason": "canonical_evidence_unverifiable",
                        "preflight_cause": first_cause,
                        "missing_refs": [first_cause],
                        "additional_missing_ref_count": max(0, len(missing_rows) - 1),
                        "completeness_counts": evidence_preflight["counts"],
                        "completeness_manifest": evidence_preflight["items"],
                        "dossier_sha256": dossier.sha256,
                        "dossier_bytes": dossier.byte_size,
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_preflight_technical_blocked",
                )
            if (
                isinstance(expected_dossier_sha256, str)
                and expected_dossier_sha256 != dossier.sha256
            ):
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "preview_stale",
                        "failure_stage": "dossier_preview",
                        "failure_reason": "dossier_changed_since_preview",
                        "expected_dossier_sha256": expected_dossier_sha256,
                        "dossier_sha256": dossier.sha256,
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="task_consultation_preview_stale",
                )
            if _CURRENT_ADVISOR_PREVIEW_ONLY.get():
                projected = _project_task_bridge_dossier_preview(
                    dossier, prompt_data, evidence_preflight
                )
                return self._finish(
                    context,
                    ToolResult(
                        ToolInvocationStatus.SUCCEEDED,
                        output={
                            "advisor_status": "preview_ready",
                            "dossier_sha256": dossier.sha256,
                            "dossier_bytes": dossier.byte_size,
                            "dossier_preview": projected,
                        },
                    ),
                )
            transmitted_refs = _prompt_transmitted_refs(prompt_data)
            advisor_observation_refs = tuple(
                UUID(item["id"]) for item in transmitted_refs if item["kind"] == "observation"
            )
            advisor_source_refs = tuple(
                f"article:{item['id']}" for item in transmitted_refs if item["kind"] == "article"
            )
            advisor_source_refs = tuple(
                dict.fromkeys((*advisor_source_refs, *_advisor_target_source_refs(prompt_data)))
            )
            advisor_source_refs = tuple(
                dict.fromkeys(
                    (
                        *advisor_source_refs,
                        *_advisor_dossier_opinion_source_refs(prompt_data, prompt),
                    )
                )
            )
            wire_aliases = advisor_wire_aliases(prompt_data)
            input_aliases = dict(wire_aliases["refs"])
            for alias, item in wire_aliases.get("evidence", {}).items():
                identifier = item.get("id")
                kind = item.get("kind")
                if isinstance(item.get("measurement_id"), str) or isinstance(
                    item.get("fact_id"), str
                ):
                    identifier, kind = item.get("evidence_id"), "observation"
                input_aliases[alias] = {
                    "kind": kind,
                    "id": identifier,
                    "source_ref": item.get("source_ref"),
                }
            sent_aliases = _advisor_prompt_wire_ref_aliases(prompt)
            if not transmitted_refs:
                for alias in sent_aliases:
                    alias_item = input_aliases.get(alias)
                    if not isinstance(alias_item, Mapping):
                        continue
                    identifier = alias_item.get("id")
                    kind = alias_item.get("kind")
                    if not isinstance(identifier, str):
                        continue
                    if kind == "observation":
                        try:
                            advisor_observation_refs = (*advisor_observation_refs, UUID(identifier))
                        except ValueError:
                            continue
                    elif kind == "article":
                        advisor_source_refs = (
                            *advisor_source_refs,
                            identifier
                            if identifier.startswith("article:")
                            else f"article:{identifier}",
                        )
                    elif kind == "opinion":
                        source_ref = alias_item.get("source_ref")
                        if isinstance(source_ref, str):
                            if source_ref not in advisor_source_refs:
                                advisor_source_refs = (*advisor_source_refs, source_ref)
                        else:
                            review_targets = prompt_data.get("units", ())
                            if not isinstance(review_targets, (list, tuple)):
                                review_targets = ()
                            legacy_target = prompt_data.get("review_text")
                            if isinstance(legacy_target, Mapping):
                                review_targets = (*review_targets, legacy_target)
                            for review_target in review_targets:
                                if (
                                    isinstance(review_target, Mapping)
                                    and review_target.get("opinion_id") == identifier
                                    and isinstance(review_target.get("opinion_version"), int)
                                    and isinstance(review_target.get("opinion_sha256"), str)
                                    and isinstance(review_target.get("block_type"), str)
                                ):
                                    source_ref = _opinion_source_ref(
                                        UUID(identifier),
                                        review_target["opinion_version"],
                                        review_target["opinion_sha256"],
                                        review_target["block_type"],
                                    )
                                    if source_ref not in advisor_source_refs:
                                        advisor_source_refs = (*advisor_source_refs, source_ref)
            else:
                for alias in sent_aliases:
                    alias_item = input_aliases.get(alias)
                    if not isinstance(alias_item, Mapping):
                        continue
                    source_ref = alias_item.get("source_ref")
                    if (
                        alias_item.get("kind") == "opinion"
                        and isinstance(source_ref, str)
                        and source_ref not in advisor_source_refs
                    ):
                        advisor_source_refs = (*advisor_source_refs, source_ref)
            advisor_observation_refs = tuple(dict.fromkeys(advisor_observation_refs))
            advisor_source_refs = tuple(dict.fromkeys(advisor_source_refs))
            if not transmitted_refs and advisor_source_refs:
                observed_sources = set(advisor_source_refs)
                canonical_order = _advisor_source_refs(prompt_data)
                advisor_source_refs = tuple(
                    dict.fromkeys(
                        [item for item in canonical_order if item in observed_sources]
                        + [item for item in advisor_source_refs if item not in canonical_order]
                    )
                )
            if transmitted_refs:
                persisted_input_refs = list(transmitted_refs)
            else:
                persisted_input_refs = []
                for ref in advisor_observation_refs:
                    self._record_repo_call()
                    observation = await self._observations.get(ref)
                    if (
                        observation is None
                        or observation.investigation_id != context.investigation_id
                    ):
                        raise ValueError(
                            "Transmitted observation is absent from this investigation"
                        )
                    persisted_input_refs.append(
                        {"kind": "observation", "id": str(ref), "sha256": observation.sha256}
                    )
                for source_ref in advisor_source_refs:
                    if source_ref.startswith("article:"):
                        article_sha = source_ref.partition(":")[2]
                        if re.fullmatch(r"[0-9a-f]{64}", article_sha) is not None:
                            persisted_input_refs.append(
                                {"kind": "article", "id": article_sha, "sha256": article_sha}
                            )
            for source_ref in advisor_source_refs:
                if not source_ref.startswith("opinion:"):
                    continue
                parts = source_ref.split(":")
                if (
                    len(parts) != 5
                    or re.fullmatch(r"[0-9a-f-]{36}", parts[1]) is None
                    or re.fullmatch(r"v[1-9][0-9]*", parts[2]) is None
                    or re.fullmatch(r"[0-9a-f]{64}", parts[3]) is None
                    or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", parts[4])
                ):
                    raise ValueError("Transmitted opinion source reference is invalid")
                opinion_ref = {"kind": "opinion", "id": source_ref, "sha256": parts[3]}
                if opinion_ref not in persisted_input_refs:
                    persisted_input_refs.append(opinion_ref)
        except _AdvisorInputValidationError as exc:
            return await self._input_failure(
                context,
                exc.reason_code,
                observation_refs=tuple(item.id for item in evidence),
                measurement_errors=exc.measurement_errors,
                valid_targets=exc.valid_targets,
                valid_article_claim_ids=exc.valid_article_claim_ids,
                invalid_article_claim_ids=exc.invalid_article_claim_ids,
                reference=exc.reference,
                cause_reason=exc.cause_reason,
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(
                "advisor dossier preparation raised %s",
                type(exc).__name__,
                exc_info=True,
            )
            return await self._persist_preflight_failure(
                context,
                consultation_type=consultation_type,
                evidence_refs=tuple(item.id for item in evidence),
                output={
                    "advisor_status": "context_invalid",
                    "failure_stage": "advisor_context_preparation",
                    "failure_reason": "canonical_context_validation_failed",
                    "next_action": (
                        "The stored advisor context failed canonical source validation. "
                        "Refresh the affected observation, finding, sample association, or "
                        "opinion target, then retry."
                    ),
                    "confirmed_non_execution": True,
                    "bridge_invocation_id": None,
                    "bridge_turns_consumed": 0,
                },
                error_code="advisor_context_invalid",
                exception_class=type(exc).__name__,
            )
        except RestrictedSampleInventoryUnavailable as exc:
            return await self._persist_preflight_failure(
                context,
                consultation_type=consultation_type,
                evidence_refs=tuple(item.id for item in evidence) if "evidence" in locals() else (),
                output={
                    "advisor_status": "context_unavailable",
                    "failure_stage": "sample_inventory",
                    "failure_reason": exc.reason,
                    "next_action": str(exc),
                    "confirmed_non_execution": True,
                    "bridge_invocation_id": None,
                    "bridge_turns_consumed": 0,
                },
                error_code="advisor_sample_inventory_unavailable",
                exception_class=type(exc).__name__,
            )
        except Exception as exc:
            return await self._persist_preflight_failure(
                context,
                consultation_type=consultation_type,
                evidence_refs=tuple(item.id for item in evidence) if "evidence" in locals() else (),
                output={
                    "advisor_status": "context_unavailable",
                    "exception_class": type(exc).__name__,
                    "failure_stage": "advisor_context_preparation",
                    "failure_reason": "canonical_context_unavailable",
                    "next_action": (
                        "The server could not read all canonical advisor sources. Verify the "
                        "investigation records and associated evidence blobs, then retry."
                    ),
                    "confirmed_non_execution": True,
                    "bridge_invocation_id": None,
                    "bridge_turns_consumed": 0,
                },
                error_code="advisor_context_unavailable",
                exception_class=type(exc).__name__,
            )

        context_sha256 = hashlib.sha256(encoded).hexdigest()
        turn_index = int(hashlib.sha256(context.idempotency_key.encode()).hexdigest()[:15], 16)
        prompt_sha256 = context_sha256
        prompt_store_started_at = time.perf_counter()
        try:
            prompt_blob_id = await self._artifact_store.put_bytes(
                encoded,
                bucket="advisor-prompts",
                mime_type="text/plain; charset=utf-8",
            )
        except Exception as exc:
            if timing is not None:
                timing.record_duration("prompt_store", prompt_store_started_at)
            return await self._persist_preflight_failure(
                context,
                consultation_type=consultation_type,
                evidence_refs=tuple(item.id for item in evidence),
                output={
                    "advisor_status": "prompt_archive_failed",
                    "failure_stage": "pre_transport_archival",
                    "failure_reason": type(exc).__name__,
                    "confirmed_non_execution": True,
                    "prompt_sha256": prompt_sha256,
                    "prompt_bytes": len(encoded),
                    "bridge_invocation_id": None,
                    "bridge_turns_consumed": 0,
                },
                error_code="advisor_prompt_persistence_failed",
                exception_class=type(exc).__name__,
            )
        if timing is not None:
            timing.mark("prompt_stored")
            timing.record_duration("prompt_store", prompt_store_started_at)
        admission_started_at = time.perf_counter()
        if context.pre_transport_check is not None:
            try:
                admission_proof = await context.pre_transport_check(context)
            except Exception as exc:
                if isinstance(exc, InvestigationTaskLockBusyError):
                    raise
                if timing is not None:
                    timing.record_duration("admission", admission_started_at)
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "refused",
                        "preflight_status": "POLICY_BLOCKED",
                        "failure_stage": "post_preparation_admission",
                        "failure_reason": "current_admission_unavailable",
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_admission_recheck_unavailable",
                    exception_class=type(exc).__name__,
                )
            if admission_proof is not None:
                if admission_proof is FrameworkPreSubmissionProof.OPERATOR_INTERRUPTED:
                    return await self._persist_preflight_failure(
                        context,
                        consultation_type=consultation_type,
                        evidence_refs=tuple(item.id for item in evidence),
                        output={
                            "advisor_status": "refused",
                            "preflight_status": "POLICY_BLOCKED",
                            "failure_stage": "bridge_transport_pre_submission",
                            "failure_reason": "agent_session_inactive",
                            "confirmed_non_execution": True,
                            "bridge_turns_consumed": 0,
                            "usable": False,
                            "draft_recoverable": True,
                            "recovery_action": "relaunch_from_registry",
                            "prompt_blob_id": str(prompt_blob_id),
                            "prompt_sha256": prompt_sha256,
                            "prompt_bytes": len(encoded),
                        },
                        error_code="operator_interrupted_before_tool_dispatch",
                    )
                if timing is not None:
                    timing.record_duration("admission", admission_started_at)
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "refused",
                        "preflight_status": "POLICY_BLOCKED",
                        "failure_stage": "post_preparation_admission",
                        "failure_reason": "current_admission_revoked",
                        "admission_check_code": admission_proof.value,
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_admission_revoked",
                )
        if timing is not None:
            timing.mark("admission_complete")
            timing.record_duration("admission", admission_started_at)
        try:
            sample_policy_failure = await self._revalidate_prompt_sample_policy(
                context,
                consultation_type=consultation_type,
                evidence_refs=tuple(item.id for item in evidence),
            )
        except Exception as exc:
            return await self._persist_preflight_failure(
                context,
                consultation_type=consultation_type,
                evidence_refs=tuple(item.id for item in evidence),
                output={
                    "advisor_status": "refused",
                    "preflight_status": "POLICY_BLOCKED",
                    "failure_stage": "sample_disclosure_restricted",
                    "failure_reason": "current_sample_policy_unavailable",
                    "confirmed_non_execution": True,
                    "bridge_turns_consumed": 0,
                    "usable": False,
                },
                error_code="advisor_admission_recheck_unavailable",
                exception_class=type(exc).__name__,
            )
        if sample_policy_failure is not None:
            return sample_policy_failure
        archived_response_failure = self._response_archive_failures.get(context.idempotency_key)
        if archived_response_failure is not None:
            archived_output = archived_response_failure.output
            if (
                archived_output.get("prompt_sha256") == context_sha256
                and archived_output.get("dossier_sha256") == dossier.sha256
            ):
                return self._finish(context, archived_response_failure)
            return self._finish(
                context,
                ToolResult(
                    ToolInvocationStatus.NEEDS_REVIEW,
                    error_code="advisor_idempotency_conflict",
                    output={
                        "advisor_status": "needs_review",
                        "failure_stage": "response_archive_replay_conflict",
                        "failure_reason": "idempotency_key_reused_with_new_inputs",
                        "retry": False,
                        "response_received": True,
                    },
                ),
            )
        submission_started_at = time.perf_counter()
        response_link_observation: EvidenceObservation | None = None
        output_blob_id: UUID | None = None
        replayed_response_payload: Mapping[str, Any] | None = None
        raw_output: str | None = None
        try:
            (
                response_link_observation,
                output_blob_id,
                replayed_response_payload,
            ) = await self._existing_response_link(
                context,
                consultation_type=consultation_type,
                bridge_invocation_id=None,
                output_sha256=None,
                prompt_sha256=context_sha256,
                dossier_sha256=dossier.sha256,
            )
            if replayed_response_payload is not None and output_blob_id is not None:
                replayed_bytes = await self._artifact_store.read_bytes(
                    output_blob_id,
                    max_bytes=int(
                        getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)
                    ),
                )
                replayed_sha256 = hashlib.sha256(replayed_bytes).hexdigest()
                if replayed_sha256 != replayed_response_payload.get("raw_response_sha256"):
                    raise ValueError("Stored advisor response blob failed its SHA-256 check")
                raw_output = replayed_bytes.decode("utf-8")
                submission = self._submission_from_response_link(
                    replayed_response_payload,
                    output_text=raw_output,
                    idempotency_key=context.idempotency_key,
                )
        except Exception as exc:
            # A response link proves Bridge already replied. If its bytes or
            # metadata cannot be recovered, stop for review instead of posting again.
            return self._finish(
                context,
                ToolResult(
                    ToolInvocationStatus.NEEDS_REVIEW,
                    observation_refs=(
                        (response_link_observation.id,)
                        if response_link_observation is not None
                        else ()
                    ),
                    error_code="advisor_response_replay_uncertain",
                    output={
                        "advisor_status": "needs_review",
                        "failure_stage": "response_link_replay",
                        "failure_reason": type(exc).__name__,
                        "confirmed_non_execution": False,
                        "response_received": True,
                        "retry": False,
                        "bridge_turns_consumed": 0,
                    },
                    exception_class=type(exc).__name__,
                ),
            )
        if replayed_response_payload is None:
            late_sample_policy_failure: ToolResult | None = None
            late_admission_proof: FrameworkPreSubmissionProof | None = None

            async def recheck_sample_policy_before_submission() -> bool:
                nonlocal late_sample_policy_failure, late_admission_proof
                if context.pre_transport_check is not None:
                    late_admission_proof = await context.pre_transport_check(context)
                    if late_admission_proof is not None:
                        return False
                try:
                    late_sample_policy_failure = await self._revalidate_prompt_sample_policy(
                        context,
                        consultation_type=consultation_type,
                        evidence_refs=tuple(item.id for item in evidence),
                    )
                except Exception as exc:
                    late_sample_policy_failure = await self._persist_preflight_failure(
                        context,
                        consultation_type=consultation_type,
                        evidence_refs=tuple(item.id for item in evidence),
                        output={
                            "advisor_status": "refused",
                            "preflight_status": "POLICY_BLOCKED",
                            "failure_stage": "sample_disclosure_restricted",
                            "failure_reason": "current_sample_policy_unavailable",
                            "confirmed_non_execution": True,
                            "bridge_turns_consumed": 0,
                            "usable": False,
                        },
                        error_code="advisor_admission_recheck_unavailable",
                        exception_class=type(exc).__name__,
                    )
                return late_sample_policy_failure is None

            prompt, final_redaction_count = redact_restricted_prompt(
                prompt, restricted_prompt_identifiers
            )
            if prompt_leaks_restricted(prompt, restricted_prompt_identifiers):
                leak = RestrictedSamplePromptLeak()
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "refused",
                        "failure_stage": "restricted_sample_prompt_gate",
                        "failure_reason": "restricted_sample_reference_remained_after_redaction",
                        "next_action": str(leak),
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_restricted_prompt_remains",
                )
            if final_redaction_count:
                prompt_data["prompt_redaction_audit_note"] = RESTRICTED_SAMPLE_PROMPT_AUDIT_NOTE
                encoded = prompt.encode("utf-8")
                context_sha256 = hashlib.sha256(encoded).hexdigest()
                prompt_sha256 = context_sha256
                try:
                    prompt_blob_id = await self._artifact_store.put_bytes(
                        encoded,
                        bucket="advisor-prompts",
                        mime_type="text/plain; charset=utf-8",
                    )
                except Exception as exc:
                    return await self._persist_preflight_failure(
                        context,
                        consultation_type=consultation_type,
                        evidence_refs=tuple(item.id for item in evidence),
                        output={
                            "advisor_status": "prompt_archive_failed",
                            "failure_stage": "pre_transport_archival",
                            "failure_reason": type(exc).__name__,
                            "confirmed_non_execution": True,
                            "prompt_sha256": prompt_sha256,
                            "prompt_bytes": len(encoded),
                            "bridge_turns_consumed": 0,
                        },
                        error_code="advisor_prompt_persistence_failed",
                        exception_class=type(exc).__name__,
                    )

            submission = await submit_bridge_consultation_once(
                self._transport,
                investigation_id=context.investigation_id,
                subject_id=investigation.subject_id,
                turn_index=turn_index,
                context_sha256=context_sha256,
                prompt=prompt,
                external_llm_allowed=True,
                settings=self._settings,
                timeout_seconds=execution_timeout_seconds,
                deadline_monotonic=execution_deadline_monotonic,
                minimum_timeout_seconds=minimum_execution_seconds,
                clock=execution_clock,
                on_submission_started=lambda: timing.mark("bridge_post_started"),
                pre_submission_policy_check=recheck_sample_policy_before_submission,
                external_effect_binding_context={
                    "authority_context": getattr(context, "external_effect_authority", None),
                    "invocation_arguments": dict(arguments),
                    "transmitted_refs": transmitted_refs,
                    "evidence_refs": external_effect_evidence_refs,
                    "reservation_operation_key": reservation_key,
                },
            )
            if late_admission_proof is not None:
                interrupted = (
                    late_admission_proof is FrameworkPreSubmissionProof.OPERATOR_INTERRUPTED
                )
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "refused",
                        "preflight_status": "POLICY_BLOCKED",
                        "failure_stage": (
                            "bridge_transport_pre_submission"
                            if interrupted
                            else "post_preparation_admission"
                        ),
                        "failure_reason": (
                            "agent_session_inactive" if interrupted else "current_admission_revoked"
                        ),
                        **(
                            {}
                            if interrupted
                            else {"admission_check_code": late_admission_proof.value}
                        ),
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                        **(
                            {
                                "draft_recoverable": True,
                                "recovery_action": "relaunch_from_registry",
                                "prompt_blob_id": str(prompt_blob_id),
                                "prompt_sha256": prompt_sha256,
                                "prompt_bytes": len(encoded),
                            }
                            if interrupted
                            else {}
                        ),
                    },
                    error_code=(
                        "operator_interrupted_before_tool_dispatch"
                        if interrupted
                        else "advisor_admission_revoked"
                    ),
                )
            if late_sample_policy_failure is not None:
                return late_sample_policy_failure
            if submission.failure_stage == "pre_submission_policy":
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=tuple(item.id for item in evidence),
                    output={
                        "advisor_status": "refused",
                        "preflight_status": "POLICY_BLOCKED",
                        "failure_stage": "sample_disclosure_restricted",
                        "failure_reason": "current_sample_policy_unavailable",
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_admission_recheck_unavailable",
                )
        if timing is not None:
            if submission.output_text is not None:
                timing.mark(
                    "bridge_response_received",
                    duration_name="post_to_response",
                    from_stage="bridge_post_started",
                )
        submission_proves_no_execution = _submission_proves_no_execution(submission)
        evidence_preflight = evaluate_advisor_evidence_preflight(
            prompt_data, dossier, prompt, submitted=_advisor_payload_was_submitted(submission)
        )
        prompt_data["evidence_preflight"] = evidence_preflight
        submission_elapsed_ms = round((time.perf_counter() - submission_started_at) * 1000)
        if timing is not None:
            timing.durations_ms["submission"] = submission_elapsed_ms
        # Archive every response text actually received. An ambiguous
        # submission remains unparsed and unusable until reconciled.
        raw_output = submission.output_text
        raw_output_bytes = raw_output.encode("utf-8") if raw_output is not None else None
        output_sha256 = (
            hashlib.sha256(raw_output_bytes).hexdigest() if raw_output_bytes is not None else None
        )
        output_archive_error: Exception | None = None
        if raw_output is not None:
            output_store_started_at = time.perf_counter()
            try:
                bridge_invocation_id: str | None = None
                raw_invocation_id = getattr(submission, "bridge_invocation_id", None)
                try:
                    bridge_invocation_id = (
                        str(UUID(str(raw_invocation_id))) if raw_invocation_id else None
                    )
                except (TypeError, ValueError):
                    bridge_invocation_id = None
                if response_link_observation is None:
                    (
                        response_link_observation,
                        output_blob_id,
                        _,
                    ) = await self._existing_response_link(
                        context,
                        consultation_type=consultation_type,
                        bridge_invocation_id=bridge_invocation_id,
                        output_sha256=output_sha256,
                        prompt_sha256=context_sha256,
                        dossier_sha256=dossier.sha256,
                    )
                if response_link_observation is None:
                    output_blob_id = await self._artifact_store.put_bytes(
                        raw_output_bytes or b"",
                        bucket="model-outputs",
                        mime_type="text/plain; charset=utf-8",
                    )
                    if timing is not None:
                        timing.mark("output_stored")
                    provider_usage = _provider_usage_payload(
                        getattr(submission, "provider_usage", None)
                    )
                    response_link_observation = await ProductionEvidenceRecorder(
                        self._artifact_store,
                        self._observations,
                        max_payload_bytes=None,
                    ).record_json(
                        investigation_id=context.investigation_id,
                        kind=EvidenceKind.OTHER,
                        payload={
                            "schema": "operator-advisor-response-link.v1",
                            "stage": "response_received",
                            "consultation_type": consultation_type,
                            "bridge_invocation_id": bridge_invocation_id,
                            "bridge_conversation_id": (
                                str(submission.conversation_id)
                                if submission.conversation_id is not None
                                else None
                            ),
                            "idempotency_key": submission.idempotency_key
                            or context.idempotency_key,
                            "prompt_blob_id": str(prompt_blob_id),
                            "prompt_sha256": context_sha256,
                            "dossier_sha256": dossier.sha256,
                            "dossier_refs": list(persisted_input_refs),
                            "dossier_manifest": [
                                dict(item)
                                for item in prompt_data.get("dossier_manifest", ())
                                if isinstance(item, Mapping)
                            ],
                            "raw_response_blob_id": str(output_blob_id),
                            "raw_response_sha256": output_sha256,
                            "response_bytes": len(raw_output_bytes or b""),
                            "transport": type(self._transport).__name__,
                            "provider_usage": provider_usage,
                            "submission_status": submission.status.value,
                            "submission_state": submission.submission_state,
                            "stage_timestamps_utc": dict(
                                timing.stage_timestamps_utc if timing is not None else {}
                            ),
                        },
                        source=ADVISOR_RESPONSE_SOURCE,
                        source_version=ADVISOR_SCHEMA_VERSION,
                        object_type="advisor_response_received",
                        object_id=context.idempotency_key,
                        limitations=(
                            "Raw Bridge text is untrusted advisory material, "
                            "not canonical analysis.",
                        ),
                        idempotency_key=f"{context.idempotency_key}:response_received",
                    )
                    if timing is not None:
                        timing.mark("response_persisted")
                elif timing is not None:
                    timing.mark("output_stored")
                    timing.mark("response_persisted")
            except Exception as exc:
                output_archive_error = exc
            finally:
                if timing is not None:
                    timing.record_duration("output_store", output_store_started_at)
        available_tool_definitions = tuple(
            item
            for item in self._available_tool_definitions(context)
            if item.name not in ADVISOR_OPERATOR_TOOL_NAMES
        )
        parse_started_at = time.perf_counter()
        if output_archive_error is not None:
            consumed_turns = _bridge_turns_consumed(submission)
            safe_output, secret_count = redact_explicit_operational_secrets(
                raw_output or "",
                operational_secret_values=configured_operational_secret_values(self._settings),
            )
            advisory_text = str(safe_output)
            output_warnings = ["response_archival_failed", "structured_parse_unavailable"]
            if secret_count:
                output_warnings.append("secret_redacted")
            readable_unparsed = _advisor_reply_is_readable(advisory_text)
            markdown_extractions = _extract_advisor_markdown(advisory_text)
            extracted_elements = {
                "advisory_sections": markdown_extractions["sections"],
                "action_items": markdown_extractions["items"],
                "critique_sections": markdown_extractions["critiques"],
                "warning_sections": markdown_extractions["warnings"],
            }
            result = ToolResult(
                (
                    ToolInvocationStatus.SUCCEEDED
                    if readable_unparsed
                    else ToolInvocationStatus.NEEDS_REVIEW
                ),
                observation_refs=advisor_observation_refs,
                budget_consumed={
                    BudgetDimension.BRIDGE_TURNS: consumed_turns,
                    BudgetDimension.CONTEXT_BYTES: len(encoded),
                    BudgetDimension.CONTEXT_TOKENS: max(1, (len(encoded) + 3) // 4),
                    BudgetDimension.TOOL_SECONDS: min(
                        execution_timeout_seconds,
                        max(1, math.ceil(time.monotonic() - started_at)),
                    ),
                },
                error_code="advisor_output_persistence_uncertain",
                output={
                    "advisor_status": "partial",
                    "consultation_type": consultation_type,
                    "advisory_text": "[UNTRUSTED ADVISORY]\n" + advisory_text,
                    "raw_output": advisory_text,
                    "raw_output_bytes": len(raw_output_bytes or b""),
                    "raw_output_sha256": output_sha256,
                    "raw_output_retained": True,
                    "raw_output_truncated": False,
                    "parse_status": "partially_parsed"
                    if any(extracted_elements.values())
                    else "unparsed",
                    "extracted_elements": extracted_elements,
                    "output_sha256": output_sha256,
                    "usable": False,
                    "warnings": output_warnings,
                    "failure_stage": "response_archival",
                    "failure_reason": type(output_archive_error).__name__,
                    "confirmed_non_execution": False,
                    "bridge_invocation_id": getattr(submission, "bridge_invocation_id", None),
                    "bridge_turns_consumed": consumed_turns,
                    "response_bytes": len(raw_output_bytes or b""),
                },
                exception_class=type(output_archive_error).__name__,
            )
        else:
            result = self._submission_result(
                submission,
                prompt,
                advisor_observation_refs,
                advisor_source_refs,
                len(encoded),
                consultation_type,
                min(execution_timeout_seconds, math.ceil(time.monotonic() - started_at)),
                {item.name: item.schema_version for item in available_tool_definitions},
                {
                    item.name: item.input_schema
                    for item in available_tool_definitions
                    if isinstance(getattr(item, "input_schema", None), Mapping)
                },
                prompt_data=prompt_data,
                snapshot=snapshot,
                execution_timeout_seconds=execution_timeout_seconds,
            )
        if redacted_secret_count:
            result = replace(
                result,
                output={
                    **dict(result.output),
                    "redacted_secret_count": redacted_secret_count,
                    "secret_findings": [
                        {"location": item.location, "type": item.secret_type}
                        for item in secret_findings
                    ],
                },
            )
        if prompt_data.get("prompt_redaction_audit_note"):
            result = replace(
                result,
                output={
                    **dict(result.output),
                    "prompt_redaction_audit_note": RESTRICTED_SAMPLE_PROMPT_AUDIT_NOTE,
                },
            )
        reported_omissions = [
            *[dict(item) for item in vt_report_omissions],
            *[
                dict(item)
                for item in prompt_data.get("advisor_context_omissions", ())
                if isinstance(item, Mapping)
            ],
        ]
        if reported_omissions:
            result = replace(
                result,
                output={
                    **dict(result.output),
                    "omissions": reported_omissions,
                },
            )
        if response_link_observation is not None:
            result = replace(
                result,
                observation_refs=tuple(
                    dict.fromkeys((*result.observation_refs, response_link_observation.id))
                ),
                output={
                    **dict(result.output),
                    "response_observation_ref": str(response_link_observation.id),
                },
            )
        if input_warnings:
            result = replace(
                result,
                output={
                    **dict(result.output),
                    "input_warnings": input_warnings,
                    **({"next_action_hint": next_action_hint} if next_action_hint else {}),
                },
            )
        response_received = submission.output_text is not None
        response_state = _advisor_response_state(result, submission)
        result = replace(
            result,
            output={
                **dict(result.output),
                "response_state": response_state,
                "response_received": response_received,
            },
        )
        if submission_proves_no_execution:
            result = _attest_advisor_pre_submission(result)
        parse_elapsed_ms = round((time.perf_counter() - parse_started_at) * 1000)
        input_refs = tuple(persisted_input_refs)
        input_sha256 = hashlib.sha256(encoded).hexdigest()
        raw_provider_usage = getattr(submission, "provider_usage", None)
        provider_usage = _provider_usage_payload(raw_provider_usage)
        raw_invocation_id = getattr(submission, "bridge_invocation_id", None)
        try:
            bridge_invocation_id = str(UUID(str(raw_invocation_id))) if raw_invocation_id else None
        except (TypeError, ValueError):
            bridge_invocation_id = None
        reserved_budget = _advisor_reserved_budget(
            self._registry, context, reservation_key=reservation_key
        )
        invocation_stage = _advisor_invocation_stage(submission)
        response_bytes = len(raw_output_bytes) if raw_output_bytes is not None else 0
        elapsed_before_persistence_ms = round((time.perf_counter() - submission_started_at) * 1000)
        disclosure_audit = _advisor_disclosure_audit(
            self._disclosure_policy,
            snapshot=snapshot,
            envelope=context.envelope,
            prompt_data=prompt_data,
        )
        provenance: dict[str, Any] = {
            "bridge_invocation_id": str(bridge_invocation_id) if bridge_invocation_id else None,
            "bridge_invocation_id_kind": (
                "conversation_turn" if bridge_invocation_id else "unavailable"
            ),
            "idempotency_key": submission.idempotency_key or context.idempotency_key,
            "input_sha256": input_sha256,
            "input_refs": list(input_refs),
            "output_sha256": output_sha256,
            "provider_usage": dict(provider_usage),
            "prompt_blob_id": str(prompt_blob_id),
            "output_blob_id": str(output_blob_id) if output_blob_id else None,
            "response_observation_ref": (
                str(response_link_observation.id) if response_link_observation else None
            ),
            "prompt_bytes": len(encoded),
            "response_bytes": response_bytes,
            **(
                {"prompt_redaction_audit_note": RESTRICTED_SAMPLE_PROMPT_AUDIT_NOTE}
                if prompt_data.get("prompt_redaction_audit_note")
                else {}
            ),
            "invocation_stage": invocation_stage,
            "submission_status": submission.status.value,
            "submission_state": submission.submission_state,
            "durations_ms": {
                "submission": submission_elapsed_ms,
                "parse": parse_elapsed_ms,
                "elapsed_before_manifest": elapsed_before_persistence_ms,
                **(timing.durations_ms if timing is not None else {}),
            },
            "stage_timestamps_utc": (
                dict(timing.stage_timestamps_utc) if timing is not None else {}
            ),
            "diagnostics": dict(timing.counters) if timing is not None else {},
            "redacted_secret_count": redacted_secret_count,
            "disclosure_audit": disclosure_audit,
            "dossier_manifest": [
                dict(item)
                for item in prompt_data.get("dossier_manifest", ())
                if isinstance(item, Mapping)
            ],
            "dossier_sha256": dossier.sha256,
            "dossier_bytes": dossier.byte_size,
            "preflight_status": evidence_preflight["status"],
            "completeness_counts": evidence_preflight["counts"],
            "completeness_manifest": evidence_preflight["items"],
        }
        if input_warnings:
            provenance["input_warnings"] = input_warnings
        if prompt_data.get("advisor_context_omissions"):
            provenance["omissions"] = list(prompt_data["advisor_context_omissions"])
        if next_action_hint:
            provenance["next_action_hint"] = next_action_hint
        if restricted_evidence_refs:
            provenance["disclosure_restricted_refs"] = [
                str(item) for item in restricted_evidence_refs
            ]
        if restricted_finding_refs:
            provenance["disclosure_restricted_finding_refs"] = list(restricted_finding_refs)
        if consultation_type == "yara_draft":
            provenance["measurement_catalog"] = _advisor_bridge_measurement_catalog(prompt_data)
        reparse_context = _advisor_reparse_context(consultation_type, prompt_data)
        review_text = prompt_data.get("review_text")
        if isinstance(review_text, Mapping):
            reviewed_sha256 = review_text.get("reviewed_text_sha256")
            if isinstance(reviewed_sha256, str):
                provenance["reviewed_text_sha256"] = reviewed_sha256
            provenance["review_target"] = {
                key: review_text.get(key) for key in ("form", "block_type", "anchor")
            }
        review_units = (
            prompt_data.get("units")
            if consultation_type == "review_text"
            else prompt_data.get("review_units")
        )
        if isinstance(review_units, list):
            provenance["review_units"] = [
                {
                    key: unit.get(key)
                    for key in (
                        "unit_id",
                        "form",
                        "block_type",
                        "anchor",
                        "reviewed_text_sha256",
                    )
                }
                for unit in review_units
                if isinstance(unit, Mapping)
            ]
        provenance["unit_provenance"] = _advisor_unit_provenance(
            prompt_data,
            result,
            bridge_invocation_id=str(bridge_invocation_id) if bridge_invocation_id else None,
            output_sha256=output_sha256,
        )
        result = _attach_advisor_provenance(result, provenance)
        persistence_started_at = time.perf_counter()
        try:
            observation = await ProductionEvidenceRecorder(
                self._artifact_store,
                self._observations,
                max_payload_bytes=None,
            ).record_json(
                investigation_id=context.investigation_id,
                kind=EvidenceKind.OTHER,
                payload={
                    "schema": "operator-advisor-call.v1",
                    "advisor_response_schema": _advisor_response_schema(consultation_type),
                    "consultation_type": consultation_type,
                    "advisor_status": result.output.get("advisor_status", "unavailable"),
                    "context_bytes": len(encoded),
                    "context_estimate": {
                        "status": "estimated",
                        "value": math.ceil(len(encoded) / 4),
                        "context_bytes": len(encoded),
                        "basis": "context_bytes/4",
                    },
                    "response_estimate": {
                        "status": "estimated",
                        "value": math.ceil(response_bytes / 4),
                        "response_bytes": response_bytes,
                        "basis": "response_bytes/4",
                    },
                    "invocation_stage": invocation_stage,
                    "submission_status": submission.status.value,
                    "submission_state": submission.submission_state,
                    "prompt_blob_id": str(prompt_blob_id),
                    "prompt_sha256": input_sha256,
                    "prompt_bytes": len(encoded),
                    "dossier_sha256": dossier.sha256,
                    "dossier_bytes": dossier.byte_size,
                    "preflight_status": evidence_preflight["status"],
                    "completeness_counts": evidence_preflight["counts"],
                    "completeness_manifest": evidence_preflight["items"],
                    "output_blob_id": str(output_blob_id) if output_blob_id else None,
                    "output_sha256": output_sha256,
                    "response_bytes": response_bytes,
                    "durations_ms": {
                        "submission": submission_elapsed_ms,
                        "parse": parse_elapsed_ms,
                        "elapsed_before_manifest": elapsed_before_persistence_ms,
                    },
                    "budget_reservation": reserved_budget,
                    "budget_consumption": {
                        dimension.value: amount
                        for dimension, amount in result.budget_consumed.items()
                    },
                    **provenance,
                    "input_observation_refs": [str(item) for item in advisor_observation_refs],
                    "input_source_refs": list(advisor_source_refs),
                    "input_refs": list(input_refs),
                    **({"reparse_context": reparse_context} if reparse_context else {}),
                    "reviewed_text_sha256": provenance.get("reviewed_text_sha256"),
                    "review_target": provenance.get("review_target"),
                    "cost": {
                        (
                            "context_units_estimated_from_bytes"
                            if dimension is BudgetDimension.CONTEXT_TOKENS
                            else dimension.value
                        ): amount
                        for dimension, amount in result.budget_consumed.items()
                    },
                    "bridge_turns_consumed": result.budget_consumed.get(
                        BudgetDimension.BRIDGE_TURNS, 0
                    ),
                    **(
                        {"failure_stage": result.output["failure_stage"]}
                        if isinstance(result.output.get("failure_stage"), str)
                        else {}
                    ),
                    **(
                        {"failure_reason": result.output["failure_reason"]}
                        if isinstance(result.output.get("failure_reason"), str)
                        else {}
                    ),
                    "output": dict(result.output),
                },
                source=ADVISOR_TOOL_NAME,
                source_version=ADVISOR_SCHEMA_VERSION,
                object_type="advisor_call",
                object_id=consultation_type,
                limitations=(
                    "Bridge output is untrusted advisory text and is not canonical analysis.",
                    "Recommendations require independent measurement and explicit operator action.",
                    "Advisor output cannot bypass G3 human qualification or publication approval.",
                ),
                idempotency_key=context.idempotency_key,
            )
            if timing is not None:
                # This completion time is carried by the returned result persisted afterward.
                timing.mark("manifest_persisted")
                timing.record_duration("manifest_persist", persistence_started_at)
            result = ToolResult(
                result.status,
                observation_refs=tuple(dict.fromkeys((*result.observation_refs, observation.id))),
                budget_consumed=result.budget_consumed,
                suggested_alternatives=result.suggested_alternatives,
                output=result.output,
                message=result.message,
                exception_class=result.exception_class,
                error_code=result.error_code,
                framework_pre_submission_proof=result.framework_pre_submission_proof,
            )
            persistence_elapsed_ms = round((time.perf_counter() - persistence_started_at) * 1000)
            result = replace(
                result,
                output={
                    **dict(result.output),
                    "prompt_blob_id": str(prompt_blob_id),
                    "output_blob_id": str(output_blob_id) if output_blob_id else None,
                    "prompt_sha256": input_sha256,
                    "output_sha256": output_sha256,
                    "prompt_bytes": len(encoded),
                    "dossier_sha256": dossier.sha256,
                    "dossier_bytes": dossier.byte_size,
                    "preflight_status": evidence_preflight["status"],
                    "completeness_counts": evidence_preflight["counts"],
                    "response_bytes": response_bytes,
                    "invocation_stage": invocation_stage,
                    "submission_status": submission.status.value,
                    "submission_state": submission.submission_state,
                    "provider_usage": dict(provider_usage),
                    "budget_reservation": reserved_budget,
                    "budget_consumption": {
                        dimension.value: amount
                        for dimension, amount in result.budget_consumed.items()
                    },
                    "durations_ms": {
                        "submission": submission_elapsed_ms,
                        "parse": parse_elapsed_ms,
                        "persistence": persistence_elapsed_ms,
                        "elapsed_before_manifest": elapsed_before_persistence_ms,
                    },
                },
            )
        except Exception as exc:
            if timing is not None:
                timing.record_duration("manifest_persist", persistence_started_at)
            retained_output = dict(result.output)
            if raw_output is not None:
                retained_text = retained_output.get("raw_output")
                if not isinstance(retained_text, str):
                    retained_text = str(
                        redact_explicit_operational_secrets(
                            raw_output,
                            operational_secret_values=configured_operational_secret_values(
                                self._settings
                            ),
                        )[0]
                    )
                retained_output.setdefault("consultation_type", consultation_type)
                retained_output.setdefault("advisor_status", "partial")
                retained_output.setdefault(
                    "advisory_text", "[UNTRUSTED ADVISORY]\n" + retained_text
                )
                retained_output.setdefault("raw_output", retained_text)
                retained_output.setdefault("raw_output_sha256", output_sha256)
                retained_output.setdefault("output_sha256", output_sha256)
                retained_output.setdefault("raw_output_bytes", response_bytes)
                retained_output.setdefault("raw_output_retained", True)
                retained_output.setdefault("raw_output_truncated", False)
                retained_output.setdefault("usable", False)
                retained_output.setdefault("warnings", ["result_persistence_uncertain"])
                retained_output.setdefault("parse_status", "unparsed")
                retained_output.setdefault("extracted_elements", {})
            return self._finish(
                context,
                ToolResult(
                    (
                        ToolInvocationStatus.SUCCEEDED
                        if isinstance(retained_output.get("raw_output"), str)
                        and _advisor_reply_is_readable(retained_output["raw_output"])
                        else ToolInvocationStatus.NEEDS_REVIEW
                    ),
                    observation_refs=tuple(item.id for item in evidence),
                    budget_consumed=result.budget_consumed,
                    error_code="advisor_result_persistence_uncertain",
                    output={
                        **retained_output,
                        "advisor_status": "partial",
                        "failure_stage": "result_persistence",
                        "retry": False,
                    },
                    exception_class=type(exc).__name__,
                    framework_pre_submission_proof=(
                        FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
                        if submission_proves_no_execution
                        else None
                    ),
                ),
            )
        return self._finish(context, result)

    async def _persist_preflight_refusal(
        self,
        context: ToolExecutionContext,
        *,
        consultation_type: str,
        evidence_refs: tuple[UUID, ...],
        reason: str,
        redacted_secret_count: int,
        secret_findings: Sequence[PublicationSecretFinding] = (),
    ) -> ToolResult:
        safe_findings = [
            {"location": finding.location, "type": finding.secret_type}
            for finding in secret_findings
        ]
        result = ToolResult(
            ToolInvocationStatus.FAILED,
            observation_refs=evidence_refs,
            error_code="advisor_secret_field_remaining",
            message="Bridge consultation refused because a marked secret field remains.",
            output={
                "advisor_status": "refused",
                "refusal_code": reason,
                "failure_stage": "secret_preflight",
                "failure_reason": reason,
                "redacted_secret_count": redacted_secret_count,
                "secret_findings": safe_findings,
                "confirmed_non_execution": True,
                "bridge_turns_consumed": 0,
                "usable": False,
            },
        )
        timing = _CURRENT_ADVISOR_TIMING.get()
        if timing is not None:
            result = replace(result, output=timing.enrich(result.output))
        if _CURRENT_ADVISOR_PREVIEW_ONLY.get():
            return self._finish(context, _attest_advisor_pre_submission(result))
        try:
            observation = await ProductionEvidenceRecorder(
                self._artifact_store,
                self._observations,
                max_payload_bytes=int(
                    getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)
                ),
            ).record_json(
                investigation_id=context.investigation_id,
                kind=EvidenceKind.OTHER,
                payload={
                    "schema": "operator-advisor-call.v1",
                    "advisor_response_schema": _advisor_response_schema(consultation_type),
                    "consultation_type": consultation_type,
                    "advisor_status": "refused",
                    "bridge_invocation_id": None,
                    "bridge_invocation_id_kind": "unavailable",
                    "redacted_secret_count": redacted_secret_count,
                    "refusal_code": reason,
                    "failure_stage": "secret_preflight",
                    "failure_reason": reason,
                    "bridge_turns_consumed": 0,
                    "secret_findings": safe_findings,
                    "output": dict(result.output),
                },
                source=ADVISOR_TOOL_NAME,
                source_version=ADVISOR_SCHEMA_VERSION,
                object_type="advisor_call",
                object_id=consultation_type,
                limitations=("Refus local avant toute transmission à Bridge.",),
                idempotency_key=f"{context.idempotency_key}:secret-refusal",
            )
            result = ToolResult(
                result.status,
                observation_refs=tuple(dict.fromkeys((*result.observation_refs, observation.id))),
                error_code=result.error_code,
                message=result.message,
                output=result.output,
                framework_pre_submission_proof=result.framework_pre_submission_proof,
            )
        except Exception as exc:
            return self._finish(
                context,
                ToolResult(
                    ToolInvocationStatus.NEEDS_REVIEW,
                    observation_refs=evidence_refs,
                    error_code="advisor_result_persistence_uncertain",
                    output={"advisor_status": "needs_review", "retry": False},
                    exception_class=type(exc).__name__,
                    framework_pre_submission_proof=(
                        FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
                    ),
                ),
            )
        return self._finish(context, _attest_advisor_pre_submission(result))

    async def _execute_editorial_batches(
        self,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
        units: list[Any] | tuple[Any, ...],
        *,
        maximum_units: int,
        execution_timeout_seconds: int = MAX_ADVISOR_TOOL_SECONDS,
        execution_deadline_monotonic: float | None = None,
        bridge_turns_remaining: int | None = None,
    ) -> ToolResult:
        units = list(units)
        chunks = [
            units[index : index + maximum_units] for index in range(0, len(units), maximum_units)
        ]
        if execution_deadline_monotonic is None:
            execution_deadline_monotonic = time.monotonic() + execution_timeout_seconds
        available_bridge_turns = (
            bridge_turns_remaining
            if bridge_turns_remaining is not None
            else _advisor_reserved_bridge_turns(context)
        )
        if len(chunks) > available_bridge_turns:
            return await self._persist_preflight_failure(
                context,
                consultation_type=str(arguments.get("consultation_type", "unknown")),
                evidence_refs=(),
                output={
                    "advisor_status": "unavailable",
                    "usable": False,
                    "failure_stage": "budget_admission",
                    "failure_reason": "bridge_turn_reservation_insufficient_for_editorial_batches",
                    "confirmed_non_execution": True,
                    "bridge_turns_consumed": 0,
                    "retry": False,
                    "unprocessed_unit_ids": [
                        str(item.get("id")) for item in units if isinstance(item, Mapping)
                    ],
                    "next_batch_index": 1,
                },
                error_code="advisor_unavailable",
            )
        results: list[ToolResult] = []
        unprocessed_units: list[str] = []
        consumed_execution_seconds = 0
        minimum_execution_seconds = _advisor_minimum_execution_seconds(self._settings)
        if minimum_execution_seconds is None:
            return self._finish(
                context,
                _attest_advisor_pre_submission(
                    _advisor_budget_refusal("bridge_phase_timeout_settings_invalid")
                ),
            )
        for index, chunk in enumerate(chunks, start=1):
            deadline_remaining_seconds = math.floor(execution_deadline_monotonic - time.monotonic())
            remaining_execution_seconds = min(
                execution_timeout_seconds - consumed_execution_seconds,
                deadline_remaining_seconds,
            )
            if remaining_execution_seconds < minimum_execution_seconds:
                prior_batch_was_submitted = bool(results)
                budget_refusal = _advisor_budget_refusal(
                    "execution_window_below_minimum_before_next_batch"
                )
                results.append(
                    budget_refusal
                    if prior_batch_was_submitted
                    else _attest_advisor_pre_submission(budget_refusal)
                )
                combined = _combine_editorial_batch_results(results)
                # This is a mixed outcome: earlier batches already reached Bridge,
                # while the next batch was refused locally. Preserve their usage
                # and never let the local refusal clear the whole operation's charge.
                return self._finish(
                    context,
                    replace(
                        combined,
                        status=combined.status,
                        output={
                            **combined.output,
                            "advisor_status": (
                                "partial" if prior_batch_was_submitted else "needs_review"
                            ),
                            "failure_stage": "budget_admission",
                            "failure_reason": "execution_window_below_minimum_before_next_batch",
                            "confirmed_non_execution": not prior_batch_was_submitted,
                            "unprocessed_unit_ids": [
                                str(item.get("id"))
                                for later_chunk in chunks[index - 1 :]
                                for item in later_chunk
                                if isinstance(item, Mapping)
                            ],
                        },
                    ),
                )
            child_arguments = dict(arguments)
            child_arguments["units"] = chunk
            child_arguments.pop("assertions", None)
            key_material = ":".join(
                str(item.get("id", "")) for item in chunk if isinstance(item, Mapping)
            )
            child_key = (
                "advisor-batch-"
                + hashlib.sha256(
                    f"{context.idempotency_key}:{index}:{key_material}".encode()
                ).hexdigest()[:40]
            )
            child_context = replace(context, idempotency_key=child_key)
            batch_result = await self.execute(
                child_arguments,
                child_context,
                _editorial_batch_child=True,
                _execution_timeout_seconds=remaining_execution_seconds,
                _execution_deadline_monotonic=execution_deadline_monotonic,
                # The outer plan allocates one reserved Bridge turn to each
                # child. A child cannot recursively multiply that allowance.
                _bridge_turns_remaining=1,
                _reservation_operation_key=context.idempotency_key,
            )
            consumed_execution_seconds += batch_result.budget_consumed.get(
                BudgetDimension.TOOL_SECONDS, 0
            )
            batch_result = replace(
                batch_result,
                output={
                    **batch_result.output,
                    "batch_index": index,
                    "batch_count": len(chunks),
                    "batch_idempotency_key": child_key,
                    "unit_ids": [
                        str(item.get("id")) for item in chunk if isinstance(item, Mapping)
                    ],
                },
            )
            results.append(batch_result)
            if batch_result.status not in {
                ToolInvocationStatus.SUCCEEDED,
                ToolInvocationStatus.EMPTY,
            }:
                unprocessed_units = [
                    str(item.get("id"))
                    for later_chunk in chunks[index - 1 :]
                    for item in later_chunk
                    if isinstance(item, Mapping)
                ]
                combined = _combine_editorial_batch_results(results)
                prior_bridge_submission = any(
                    item.budget_consumed.get(BudgetDimension.BRIDGE_TURNS, 0) > 0
                    for item in results[:-1]
                )
                mixed_budget_refusal = (
                    prior_bridge_submission
                    and batch_result.output.get("failure_stage") == "budget_admission"
                    and batch_result.output.get("confirmed_non_execution") is True
                )
                return self._finish(
                    context,
                    replace(
                        combined,
                        status=(combined.status),
                        output={
                            **combined.output,
                            **(
                                {
                                    "advisor_status": "partial",
                                    "confirmed_non_execution": False,
                                }
                                if mixed_budget_refusal
                                else {}
                            ),
                            "unprocessed_unit_ids": unprocessed_units,
                            "next_batch_index": index,
                            "batch_cursor": {
                                "next_batch_index": index,
                                "batch_count": len(chunks),
                                "idempotency_key": child_key,
                            },
                        },
                    ),
                )
        combined = _combine_editorial_batch_results(results)
        return self._finish(context, combined)

    async def _input_failure(
        self,
        context: ToolExecutionContext,
        reason_code: str,
        *,
        reference: str | None = None,
        cause_reason: str | None = None,
        observation_refs: tuple[UUID, ...] = (),
        measurement_errors: tuple[dict[str, Any], ...] = (),
        internal_detail: Mapping[str, str | int] | None = None,
        valid_targets: tuple[dict[str, Any], ...] = (),
        valid_article_claim_ids: tuple[str, ...] = (),
        invalid_article_claim_ids: tuple[str, ...] = (),
        available_evidence_refs: tuple[str, ...] | None = None,
        available_finding_refs: tuple[str, ...] | None = None,
    ) -> ToolResult:
        """Record a safe, definitive local rejection before any Bridge transport."""
        actionable = {
            "advisor_observation_sample_not_associated": (
                "The cited observation references a sample hash that is not associated with "
                "this investigation. Associate the sample through investigation intake or "
                "qualification, or remove the reference."
            ),
            "advisor_observation_disclosure_restricted": (
                "The cited observation resolves to a source that is restricted under current "
                "disclosure policy. Remove the reference or correct the canonical source "
                "disclosure metadata before retrying."
            ),
            "sample_hash_not_associated": (
                "The selected hash is not associated with this investigation. Add it through "
                "the investigation sample intake, then run sample.analyze on that hash."
            ),
            "sample_hash_unavailable": (
                "The selected sample record or verified blob is unavailable; restore its "
                "canonical association and blob before running sample.analyze."
            ),
            "evidence_reference_not_found": (
                "The cited evidence reference is missing or belongs to another investigation. "
                "Choose a canonical observation from this investigation or correct/remove the "
                "reference."
            ),
            "editorial_reference_unavailable": (
                "The cited editorial source is missing or belongs to another investigation. "
                "Choose a current canonical source from this investigation or remove the "
                "reference."
            ),
            "advisor_evidence_reference_mismatch": (
                "The cited source ID and SHA-256 do not match the current canonical source. "
                "Correct the reference or repair the canonical source before retrying."
            ),
            "figure_finding_refs_invalid": (
                "Figure finding references must be a list of unique finding IDs. Remove "
                "malformed or duplicate IDs and retry."
            ),
            "figure_finding_not_found": (
                "A selected figure finding is not current in this investigation. Choose a "
                "current finding or omit finding_refs to use the latest available findings."
            ),
            "finding_reference_not_found": (
                "The requested finding reference is not current in this investigation. Use a "
                "current finding reference or omit the reference."
            ),
            "requested_reference_not_found": (
                "The requested reference is not current in this investigation. Use one of the "
                "listed observation or finding references."
            ),
            "opinion_reference_invalid": (
                "The selected opinion ID is malformed. Use the canonical opinion ID or omit "
                "the target for a general review."
            ),
            "opinion_version_invalid": (
                "The selected opinion version is invalid. Use a current positive version or "
                "omit the target for a general review."
            ),
        }.get(reason_code)
        message = (
            "Advisor input rejected before Bridge submission: "
            + "; ".join(
                f"measurement[{item['index']}]: {item['reason']}" for item in measurement_errors
            )
            if measurement_errors
            else actionable
            or f"Advisor input rejected before Bridge submission: {reason_code}."
            + (
                f" ({internal_detail.get('exception_class')} at "
                f"{internal_detail.get('location')}: {internal_detail.get('message')})"
                if internal_detail
                else ""
            )
        )
        if valid_targets:
            message += " Valid opinion targets: " + "; ".join(
                _format_opinion_review_target(item) for item in valid_targets
            )
        if invalid_article_claim_ids:
            message += (
                " Unknown article claim ID(s): "
                + ", ".join(invalid_article_claim_ids)
                + ". Valid article claim IDs: "
                + (", ".join(valid_article_claim_ids) if valid_article_claim_ids else "(none)")
                + "."
            )
        if available_evidence_refs is not None:
            message += (
                " Usable observation references: "
                + (", ".join(available_evidence_refs) if available_evidence_refs else "(none)")
                + "."
            )
        if available_finding_refs is not None:
            message += (
                " Usable finding references: "
                + (", ".join(available_finding_refs) if available_finding_refs else "(none)")
                + "."
            )
        if reference:
            message += f" Reference: {reference}."
        reference_reason = {
            "advisor_observation_sample_not_associated": (
                "The cited observation references a sample hash that is not associated "
                "with this investigation; associate the sample through investigation "
                "intake or qualification, or remove this reference."
            ),
            "advisor_observation_disclosure_restricted": (
                cause_reason
                or "The cited observation resolves to a source that is restricted under "
                "current disclosure policy; remove the reference or correct its canonical "
                "disclosure metadata."
            ),
            "advisor_evidence_reference_mismatch": (
                "The cited source ID and SHA-256 do not match the current canonical source."
            ),
            "evidence_reference_not_found": (
                "The cited canonical source is missing or belongs to another investigation."
            ),
            "editorial_reference_unavailable": (
                "The cited canonical source is missing or belongs to another investigation."
            ),
            "editorial_reference_invalid": "The cited canonical source reference is malformed.",
        }.get(reason_code)
        reference_cause = None
        if reference and reference_reason is not None:
            reference_cause = {
                "ref": reference,
                "reason": reference_reason,
            }
        result = await self._persist_preflight_failure(
            context,
            consultation_type="unknown",
            evidence_refs=observation_refs,
            output={
                "advisor_status": "invalid_input",
                "input_error_code": reason_code,
                "detail_code": reason_code,
                **(
                    {
                        "correction": (
                            "Choose one verified content_pattern_id or a measured "
                            "blob_id/kind/offset/value quartet from the current catalogue; "
                            "see measurement_errors for the rejected indices and shapes."
                        )
                    }
                    if reason_code == "measurements_invalid"
                    else {}
                ),
                "failure_stage": "pre_transport_validation",
                "failure_reason": reason_code,
                **(
                    {"preflight_status": "POLICY_BLOCKED"}
                    if reason_code
                    in {
                        "advisor_observation_sample_not_associated",
                        "advisor_observation_disclosure_restricted",
                    }
                    else {}
                ),
                **(
                    {
                        "preflight_cause": reference_cause,
                        "missing_refs": [reference_cause],
                        "additional_missing_ref_count": 0,
                        "refusal_guidance": message,
                    }
                    if reference_cause is not None
                    else {}
                ),
                "confirmed_non_execution": True,
                "invocation_stage": "prevalidation",
                "bridge_turns_consumed": 0,
                **({"measurement_errors": list(measurement_errors)} if measurement_errors else {}),
                **({"valid_targets": list(valid_targets)} if valid_targets else {}),
                **(
                    {
                        "invalid_article_claim_ids": list(invalid_article_claim_ids),
                        "valid_article_claim_ids": list(valid_article_claim_ids),
                    }
                    if invalid_article_claim_ids
                    else {}
                ),
                **(
                    {"available_evidence_refs": list(available_evidence_refs)}
                    if available_evidence_refs is not None
                    else {}
                ),
                **(
                    {"available_finding_refs": list(available_finding_refs)}
                    if available_finding_refs is not None
                    else {}
                ),
                **({"input_error_detail": dict(internal_detail)} if internal_detail else {}),
                "bridge_invocation_id": None,
                "provider_usage": {"status": "not_submitted"},
                "context_estimate": {
                    "status": "not_available",
                    "reason": "pre_transport_validation",
                },
            },
            error_code="advisor_input_invalid",
        )
        if result.status is ToolInvocationStatus.UNAVAILABLE:
            result = replace(result, status=ToolInvocationStatus.FAILED, message=message)
        return self._finish(context, result)

    async def _auto_evidence(self, investigation_id: UUID) -> tuple[EvidenceObservation, ...]:
        observations = await self._list_observations(investigation_id)
        return tuple(
            sorted(
                (
                    item
                    for item in observations
                    if item.source not in {ADVISOR_TOOL_NAME, ADVISOR_RESPONSE_SOURCE}
                ),
                key=lambda item: (item.observed_at, str(item.id)),
                reverse=True,
            )
        )

    async def _check_advisor_limits(
        self,
        investigation_id: UUID,
        *,
        g2_bridge_turns_remaining: int | None = None,
        required_bridge_turns: int = 1,
        observations: tuple[EvidenceObservation, ...] | None = None,
    ) -> ToolResult | None:
        calls = (
            tuple(
                item
                for item in observations
                if item.source == ADVISOR_TOOL_NAME and item.object_type == "advisor_call"
            )
            if observations is not None
            else tuple(
                item
                for item in await self._list_observations(investigation_id)
                if item.source == ADVISOR_TOOL_NAME and item.object_type == "advisor_call"
            )
        )
        calls = tuple(sorted(calls, key=lambda item: (item.observed_at, str(item.id))))
        reason = (
            "g2_bridge_budget_exhausted"
            if g2_bridge_turns_remaining is not None
            and g2_bridge_turns_remaining < max(1, required_bridge_turns)
            else None
        )
        if reason is not None:
            return ToolResult(
                ToolInvocationStatus.UNAVAILABLE,
                error_code=reason,
                output={
                    "advisor_status": reason,
                    "reason": reason,
                    "retry": False,
                    "advisor_turns_used": len(calls),
                    "advisor_turn_limit": None,
                    "g2_bridge_turns_remaining": g2_bridge_turns_remaining,
                },
            )
        return None

    def _available_tool_names(self, context: ToolExecutionContext) -> dict[str, str]:
        return {
            item.name: item.schema_version
            for item in self._available_tool_definitions(context)
            if item.name not in ADVISOR_OPERATOR_TOOL_NAMES
        }

    def _available_tool_definitions(self, context: ToolExecutionContext) -> tuple[Any, ...]:
        try:
            return tuple(self._registry.list_available(context))
        except (AttributeError, TypeError):
            return tuple(self._registry.list_registered())

    async def _load_cited_evidence(
        self,
        context: ToolExecutionContext,
        refs: tuple[UUID, ...],
    ) -> tuple[EvidenceObservation, ...]:
        """Load analyst-cited observations and reject any absent or foreign reference."""
        unique_refs = tuple(dict.fromkeys(refs))
        found: list[EvidenceObservation] = []
        current = self._consultation_context(context.investigation_id)
        for ref in unique_refs:
            item = current.observations_by_id.get(ref) if current is not None else None
            if item is None:
                self._record_repo_call()
                item = await self._observations.get(ref)
            if item is None or item.investigation_id != context.investigation_id:
                self._append_ignored_advisor_input(
                    context.idempotency_key,
                    {
                        "field": "evidence_refs",
                        "reference": str(ref),
                        "reason": "reference_not_resolvable",
                    },
                )
                continue
            found.append(item)
        return tuple(found)

    def _append_ignored_advisor_input(self, operation_key: str, item: Mapping[str, Any]) -> None:
        ignored = list(self._ignored_advisor_inputs.get(operation_key, ()))
        warning = dict(item)
        if warning not in ignored:
            ignored.append(warning)
        self._ignored_advisor_inputs[operation_key] = tuple(ignored)

    async def _load_evidence(
        self,
        investigation_id: UUID,
        refs: tuple[UUID, ...],
    ) -> tuple[EvidenceObservation, ...]:
        if len(set(refs)) != len(refs):
            raise _AdvisorInputValidationError("advisor_evidence_reference_mismatch")
        result = []
        current = self._consultation_context(investigation_id)
        for ref in refs:
            item = current.observations_by_id.get(ref) if current is not None else None
            if item is None:
                self._record_repo_call()
                item = await self._observations.get(ref)
            if item is None or item.investigation_id != investigation_id:
                raise _AdvisorInputValidationError("advisor_evidence_reference_mismatch")
            result.append(item)
        return tuple(result)

    async def _validated_assertions(
        self, investigation_id: UUID, raw_assertions: object
    ) -> list[dict[str, Any]]:
        if not isinstance(raw_assertions, (list, tuple)) or not raw_assertions:
            raise ValueError("Draft assertions are missing")
        observations = {
            item.id: item
            for item in await self._list_observations(investigation_id)
            if item.investigation_id == investigation_id
        }
        findings = {
            item.id: item
            for item in await self._list_findings(investigation_id)
            if item.investigation_id == investigation_id
        }
        experiments = {}
        if self._experiments is not None:
            self._record_repo_call()
            experiments = {
                item.id: item
                for item in await self._experiments.list_for_investigation(investigation_id)
                if item.investigation_id == investigation_id
            }
        result: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in raw_assertions:
            expected = {"id", "text", "nature", "refs", "block_type", "form", "anchor"}
            if not isinstance(item, Mapping) or set(item) != expected:
                raise ValueError("Draft assertion fields are invalid")
            assertion_id = item["id"]
            text_value = item["text"]
            nature = item["nature"]
            form = item["form"]
            anchor = item["anchor"]
            if (
                not isinstance(assertion_id, str)
                or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", assertion_id) is None
                or assertion_id in seen_ids
                or not isinstance(text_value, str)
                or not text_value.strip()
                or nature not in {"article", "analyse", "deduction", "contradiction", "insuffisant"}
                or form not in {"body", "analyst_note"}
                or item["block_type"]
                not in {
                    kind.value
                    for kind in OpinionBlockType
                    if kind is not OpinionBlockType.ANALYST_OBSERVATIONS
                }
                or (form == "body" and anchor is not None)
                or (
                    form == "analyst_note"
                    and (
                        not isinstance(anchor, str)
                        or re.fullmatch(r"[a-z][a-z0-9:_-]{0,127}", anchor) is None
                    )
                )
            ):
                raise ValueError("Draft assertion values are invalid")
            raw_refs = item["refs"]
            if not isinstance(raw_refs, (list, tuple)) or not raw_refs:
                raise ValueError("Draft assertion references are invalid")
            seen_refs: set[tuple[str, UUID]] = set()
            verified_refs: list[dict[str, str]] = []
            for reference in raw_refs:
                if not isinstance(reference, Mapping) or set(reference) != {"kind", "id"}:
                    raise ValueError("Draft assertion reference shape is invalid")
                kind = reference["kind"]
                reference_id = UUID(str(reference["id"]))
                identity = (kind, reference_id)
                if identity in seen_refs:
                    raise ValueError("Draft assertion references must be unique")
                seen_refs.add(identity)
                source: Any | None = {
                    "observation": observations,
                    "finding": findings,
                    "experiment": experiments,
                }.get(kind, {}).get(reference_id)
                if source is None:
                    raise ValueError("Draft assertion reference is absent from this investigation")
                source_sha256 = _advisor_source_sha256(kind, source)
                verified_refs.append(
                    {"kind": kind, "id": str(reference_id), "sha256": source_sha256}
                )
            seen_ids.add(assertion_id)
            result.append(
                {
                    "id": assertion_id,
                    "text": text_value,
                    "nature": nature,
                    "refs": verified_refs,
                    "block_type": item["block_type"],
                    "form": form,
                    "anchor": anchor,
                }
            )
        return result

    async def _consultation_data(
        self,
        *,
        consultation_type: str,
        investigation_id: UUID,
        investigation: Any,
        snapshot: Any,
        evidence: tuple[EvidenceObservation, ...],
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
        question: str,
    ) -> dict[str, Any]:
        raw_observation_refs = arguments.get("evidence_refs", ())
        current = self._consultation_context(investigation_id)
        input_warnings: list[dict[str, str]] = []

        def warn_input(field: str, code: str, detail_safe: str) -> None:
            warning = {"field": field, "code": code, "detail_safe": detail_safe}
            if warning not in input_warnings:
                input_warnings.append(warning)

        for precomputed in _task_context_argument_warnings(
            arguments.get(TASK_CONTEXT_WARNINGS_ARGUMENT)
        ):
            warn_input(precomputed["field"], precomputed["code"], precomputed["detail_safe"])

        assertion_refs_by_unit: dict[str, list[dict[str, str]]] = {}
        unit_assertion_refs: list[dict[str, str]] = []
        ignored_assertion_ref_keys: set[tuple[str, str]] = set()
        if consultation_type == "draft_text":
            units = arguments.get("units", ())
            if "units" in arguments and isinstance(units, (list, tuple)):
                for raw_unit in units:
                    if not isinstance(raw_unit, Mapping) or not isinstance(raw_unit.get("id"), str):
                        continue
                    raw_unit_refs = _unit_assertion_references(
                        (raw_unit,), warnings=input_warnings, field="units.assertions"
                    )
                    # Article and measurement links have their own validators below. Observation,
                    # finding, and experiment links are retained only after assertion validation.
                    unit_refs = [
                        item for item in raw_unit_refs if item["kind"] in {"article", "measurement"}
                    ]
                    assertion_refs_by_unit[raw_unit["id"]] = unit_refs
                    unit_assertion_refs.extend(unit_refs)
            elif "units" not in arguments and "assertions" in arguments:
                unit_assertion_refs = [
                    item
                    for item in _unit_assertion_references(
                        ({"assertions": arguments.get("assertions")},),
                        warnings=input_warnings,
                        field="assertions",
                        require_target_fields=True,
                    )
                    if item["kind"] in {"article", "measurement"}
                ]
        explicit_observation_ids = (
            {
                str(reference)
                for reference in raw_observation_refs
                if isinstance(reference, (str, UUID))
            }
            if isinstance(raw_observation_refs, (list, tuple))
            else set()
        )
        article_passages = _consultation_article_passages(snapshot, question)
        base: dict[str, Any] = {
            "investigation_id": str(investigation_id),
            "consultation_type": consultation_type,
            "question": question,
            "article_source_ref": f"article:{snapshot.synthesis_sha256}",
            "article_sha256": snapshot.synthesis_sha256,
            "article_summary": snapshot.article.short_summary.strip(),
            "article_passages": article_passages,
            "open_questions": list(snapshot.article.open_questions),
            "samples": [],
            "evidence": [],
            "measured_facts": [],
            "findings": [],
            "candidate_rules": [],
            "gaps": [],
            "truncation": {},
        }
        if "task_context" in arguments:
            task_context = sanitize_advisor_task_context(
                arguments.get("task_context"),
                investigation_id=investigation_id,
                warnings=input_warnings,
            )
            if task_context is not None:
                base["task_context"] = task_context
        if arguments.get("measurements") is not None and consultation_type in {
            "plan_investigation",
            "review_text",
        }:
            input_warnings.append(
                {
                    "field": "measurements",
                    "code": "optional_measurements_ignored",
                    "detail_safe": (
                        "This consultation does not use a measurement selector; canonical scope "
                        "was left unchanged."
                    ),
                }
            )
        if consultation_type == "draft_text":
            base["_explicit_assertion_refs"] = [dict(item) for item in unit_assertion_refs]
            article_sha256 = snapshot.synthesis_sha256
            for reference in base["_explicit_assertion_refs"]:
                if reference["kind"] != "article":
                    continue
                identifier = reference["id"]
                canonical_id = (
                    identifier.partition(":")[2]
                    if identifier.startswith("article:")
                    else identifier
                )
                if canonical_id != article_sha256:
                    warn_input(
                        "units.assertions" if "units" in arguments else "assertions",
                        "optional_draft_assertion_ignored",
                        "An assertion with an unverifiable article reference was omitted.",
                    )
                    ignored_assertion_ref_keys.add(("article", identifier))
                    continue
                declared_sha256 = reference.get("sha256")
                if declared_sha256 is not None and declared_sha256 != article_sha256:
                    warn_input(
                        "units.assertions" if "units" in arguments else "assertions",
                        "optional_draft_assertion_ignored",
                        "An assertion with an unverifiable article hash was omitted.",
                    )
                    ignored_assertion_ref_keys.add(("article", article_sha256))
                    reference.pop("sha256", None)
                reference["id"] = article_sha256
                if ("article", article_sha256) not in ignored_assertion_ref_keys:
                    reference["sha256"] = article_sha256
        editorial = consultation_type in {"draft_text", "review_text"}
        if editorial:
            # Local availability state is not an investigation fact Bridge can verify.
            base.pop("gaps")
        if consultation_type == "review_text" and any(
            key in arguments
            for key in ("opinion_id", "opinion_version", "units", "block_type", "anchor", "form")
        ):
            try:
                opinion_id = UUID(
                    str(arguments.get("opinion_id", investigation_opinion_id(investigation_id)))
                )
            except (TypeError, ValueError):
                raise _AdvisorInputValidationError("opinion_reference_invalid") from None
            raw_version = arguments.get("opinion_version")
            if raw_version is not None and (type(raw_version) is not int or raw_version < 1):
                raise _AdvisorInputValidationError("opinion_version_invalid")
            opinion_version = raw_version
            self._record_repo_call()
            opinion = await self._opinions.get(opinion_id, version=opinion_version)
            if opinion is None or opinion.investigation_id != investigation_id:
                raise _AdvisorInputValidationError("opinion_not_found")
            valid_targets = _opinion_review_targets(opinion)
            raw_units = arguments.get("units")
            review_all_units = False
            if isinstance(raw_units, (list, tuple)):
                _validate_editorial_unit_targets(raw_units, valid_targets=valid_targets)
                requested_units = list(raw_units)
            elif (
                "block_type" in arguments
                or "anchor" in arguments
                or arguments.get("form", "body") != "body"
            ):
                requested_units = [
                    {
                        "id": "U1",
                        "block_type": arguments.get("block_type"),
                        "form": arguments.get("form", "body"),
                        "anchor": arguments.get("anchor"),
                    }
                ]
                if requested_units[0]["form"] == "body":
                    _validate_editorial_unit_targets(
                        requested_units,
                        valid_targets=valid_targets,
                    )
            else:
                review_all_units = True
                requested_units = [
                    {
                        "id": f"U{index}",
                        "block_type": target["block_type"],
                        "form": "body",
                        "anchor": None,
                    }
                    for index, target in enumerate(
                        (item for item in valid_targets if item["form"] == "body"),
                        start=1,
                    )
                ]
                if not requested_units:
                    raise _AdvisorInputValidationError(
                        "opinion_review_targets_unavailable",
                        valid_targets=valid_targets,
                    )
            review_units: list[dict[str, Any]] = []
            for requested in requested_units:
                if not isinstance(requested, Mapping):
                    raise _AdvisorInputValidationError(
                        "editorial_unit_invalid",
                        valid_targets=valid_targets,
                    )
                unit_id = str(requested.get("id", ""))
                form = str(requested.get("form", "body"))
                anchor = requested.get("anchor")
                requested_type = requested.get("block_type")
                if form not in {"body", "analyst_note"}:
                    raise _AdvisorInputValidationError(
                        "editorial_unit_target_invalid",
                        valid_targets=valid_targets,
                    )
                if form == "analyst_note":
                    if not isinstance(anchor, str):
                        raise _AdvisorInputValidationError(
                            "editorial_unit_target_invalid",
                            valid_targets=valid_targets,
                        )
                    note = next(
                        (item for item in opinion.observations if item.anchor == anchor), None
                    )
                    if note is None:
                        raise _AdvisorInputValidationError(
                            "opinion_target_invalid",
                            valid_targets=valid_targets,
                        )
                    block_type = (
                        note.bridge_block_type.value
                        if note.bridge_block_type is not None
                        else str(requested_type or OpinionBlockType.ANALYST_OBSERVATIONS.value)
                    )
                    if requested_type is not None and str(requested_type) != block_type:
                        raise _AdvisorInputValidationError(
                            "opinion_target_invalid",
                            valid_targets=valid_targets,
                        )
                    review_value = {
                        "block_type": block_type,
                        "anchor": note.anchor,
                        "text": note.text,
                        "finding_refs": [str(item) for item in note.finding_refs],
                        "evidence_refs": [str(item) for item in note.evidence_refs],
                    }
                else:
                    try:
                        block_type = (
                            OpinionBlockType(str(requested_type)) if requested_type else None
                        )
                    except ValueError:
                        raise _AdvisorInputValidationError(
                            "opinion_target_invalid",
                            valid_targets=valid_targets,
                        ) from None
                    if block_type is OpinionBlockType.IMPLANT_MATERIALS:
                        block = getattr(opinion, "implant_materials_section", None)
                        materials = tuple(getattr(opinion, "implant_materials", ()))
                        if block is None and not materials:
                            raise _AdvisorInputValidationError(
                                "opinion_target_invalid",
                                valid_targets=valid_targets,
                            )
                        review_value = {
                            "block_type": block_type.value,
                            "anchor": None,
                            "text": render_implant_materials_text(
                                materials,
                                editorial_text=(
                                    getattr(block, "text", None) if block is not None else None
                                ),
                            ),
                            "finding_refs": [
                                str(item) for item in getattr(block, "finding_refs", ())
                            ],
                            "evidence_refs": list(
                                dict.fromkeys(
                                    [
                                        *(
                                            str(item)
                                            for item in getattr(block, "evidence_refs", ())
                                        ),
                                        *(str(item.evidence_observation_id) for item in materials),
                                    ]
                                )
                            ),
                        }
                    else:
                        block = next(
                            (
                                item
                                for item in opinion.blocks
                                if item.block_type
                                not in {
                                    OpinionBlockType.ANALYST_OBSERVATIONS,
                                    OpinionBlockType.IMPLANT_MATERIALS,
                                }
                                and (block_type is None or item.block_type is block_type)
                            ),
                            None,
                        )
                        if block is None:
                            raise _AdvisorInputValidationError(
                                "opinion_target_invalid",
                                valid_targets=valid_targets,
                            )
                        review_value = {
                            "block_type": block.block_type.value,
                            "anchor": None,
                            "text": block.text,
                            "finding_refs": [str(item) for item in block.finding_refs],
                            "evidence_refs": [str(item) for item in block.evidence_refs],
                        }
                reviewed_text = review_value["text"]
                assert isinstance(reviewed_text, str)
                if _safe_text(reviewed_text, len(reviewed_text) + 1) != reviewed_text:
                    raise ValueError("Opinion text cannot be safely transmitted for review")
                review_units.append(
                    {
                        "unit_id": unit_id,
                        "opinion_id": str(opinion.id),
                        "opinion_version": opinion.version,
                        "opinion_sha256": opinion.content_sha256,
                        "form": form,
                        **review_value,
                        "reviewed_text_sha256": hashlib.sha256(
                            reviewed_text.encode("utf-8")
                        ).hexdigest(),
                    }
                )
            if isinstance(raw_units, (list, tuple)) or review_all_units:
                base["units"] = review_units
            elif len(review_units) == 1:
                base["review_text"] = dict(review_units[0])
            reviewed_texts = {
                str(item.get("text", "")) for item in review_units if isinstance(item, Mapping)
            }
            reviewed_block_types = {
                str(item.get("block_type"))
                for item in review_units
                if isinstance(item, Mapping) and item.get("block_type") is not None
            }
            opinion_sections: list[dict[str, Any]] = []
            all_sections = [
                section
                for section in getattr(opinion, "blocks", ())
                if getattr(section, "block_type", None)
                not in {
                    OpinionBlockType.ANALYST_OBSERVATIONS,
                    OpinionBlockType.IMPLANT_MATERIALS,
                }
            ]
            implant_section = getattr(opinion, "implant_materials_section", None)
            if implant_section is not None:
                all_sections.append(implant_section)
            for section in all_sections:
                section_text = getattr(section, "text", None)
                if (
                    not isinstance(section_text, str)
                    or not section_text.strip()
                    or section_text in reviewed_texts
                ):
                    continue
                block_type = getattr(
                    getattr(section, "block_type", None), "value", "implant_materials"
                )
                if str(block_type) in reviewed_block_types:
                    continue
                opinion_sections.append(
                    {
                        "title": _humanize_advisor_label(str(block_type))
                        or str(block_type).replace("_", " "),
                        "block_type": str(block_type),
                        "text": section_text,
                        "opinion_id": str(opinion.id),
                        "opinion_version": opinion.version,
                        "opinion_sha256": opinion.content_sha256,
                        "source_ref": _opinion_source_ref(
                            opinion.id, opinion.version, opinion.content_sha256, str(block_type)
                        ),
                    }
                )
            base["opinion_sections"] = opinion_sections
        if consultation_type in {"plan_investigation", "pivot_strategy"}:
            if self._investigation_states is not None:
                self._record_repo_call()
                state = await self._investigation_states.get(investigation_id)
            else:
                state = None
            if state is not None and state.investigation_id == investigation_id:
                base["working_state_ref"] = (
                    f"investigation-state:{investigation_id}:v{state.version}:{state.sha256}"
                )
                base["working_state_version"] = state.version
                base["working_state_sha256"] = state.sha256
                base["hypotheses"] = [item.to_payload() for item in state.hypotheses]
            else:
                base["hypotheses"] = []
        draft_assertions: list[dict[str, Any]] = []
        if consultation_type == "draft_text":
            raw_units = arguments.get("units")
            if isinstance(raw_units, (list, tuple)):
                unit_targets: list[dict[str, Any]] = []
                seen_assertion_ids: set[str] = set()
                for raw_unit in raw_units:
                    if not isinstance(raw_unit, Mapping):
                        raise ValueError("Editorial draft unit is invalid")
                    unit_id = str(raw_unit["id"])
                    target = {
                        "id": unit_id,
                        "block_type": str(raw_unit["block_type"]),
                        "form": str(raw_unit["form"]),
                        "anchor": raw_unit.get("anchor"),
                    }
                    raw_unit_assertions = raw_unit.get("assertions")
                    normalized_assertions: list[Mapping[str, Any]] = []
                    declared_hashes_by_assertion: dict[str, dict[tuple[str, str], str]] = {}
                    if isinstance(raw_unit_assertions, (list, tuple)):
                        for raw_assertion in raw_unit_assertions:
                            if not isinstance(raw_assertion, Mapping):
                                warn_input(
                                    "units.assertions",
                                    "optional_draft_assertion_ignored",
                                    "A malformed optional assertion was omitted.",
                                )
                                continue
                            normalized_assertion = dict(raw_assertion)
                            normalized_assertion.setdefault("block_type", target["block_type"])
                            normalized_assertion.setdefault("form", target["form"])
                            normalized_assertion.setdefault("anchor", target["anchor"])
                            raw_assertion_refs = normalized_assertion.get("refs")
                            if not isinstance(raw_assertion_refs, (list, tuple)) or any(
                                not isinstance(reference, Mapping)
                                or reference.get("kind")
                                not in {"observation", "finding", "experiment"}
                                for reference in raw_assertion_refs
                            ):
                                warn_input(
                                    "units.assertions",
                                    "optional_draft_assertion_ignored",
                                    "A malformed optional assertion was omitted.",
                                )
                                continue
                            assertion_id = normalized_assertion.get("id")
                            declared_hashes: dict[tuple[str, str], str] = {}
                            if isinstance(assertion_id, str):
                                for reference in raw_assertion_refs:
                                    declared_sha256 = reference.get("sha256")
                                    raw_reference_id = reference.get("id")
                                    if (
                                        reference.get("kind") not in {"observation", "finding"}
                                        or not isinstance(declared_sha256, str)
                                        or not isinstance(raw_reference_id, (str, UUID))
                                    ):
                                        continue
                                    try:
                                        canonical_reference_id = str(UUID(str(raw_reference_id)))
                                    except ValueError:
                                        canonical_reference_id = str(raw_reference_id)
                                    declared_hashes[(reference["kind"], canonical_reference_id)] = (
                                        declared_sha256
                                    )
                                declared_hashes_by_assertion[assertion_id] = declared_hashes
                            normalized_assertion["refs"] = [
                                {"kind": reference["kind"], "id": reference.get("id")}
                                for reference in raw_assertion_refs
                            ]
                            normalized_assertions.append(normalized_assertion)
                    try:
                        validated = (
                            await self._validated_assertions(
                                investigation_id, normalized_assertions
                            )
                            if normalized_assertions
                            else []
                        )
                    except ValueError:
                        # Optional draft annotations do not gate consultive text generation.
                        validated = []
                        warn_input(
                            "units.assertions",
                            "optional_draft_assertion_ignored",
                            "An unverifiable optional assertion was omitted.",
                        )
                    accepted_assertions: list[dict[str, Any]] = []
                    for assertion in validated:
                        actual_hashes = {
                            (reference["kind"], reference["id"]): reference["sha256"]
                            for reference in assertion["refs"]
                        }
                        declared_hashes = declared_hashes_by_assertion.get(assertion["id"], {})
                        if any(
                            actual_hashes.get(key) != declared_sha256
                            for key, declared_sha256 in declared_hashes.items()
                        ):
                            warn_input(
                                "units.assertions",
                                "optional_draft_assertion_ignored",
                                "An assertion with an unverifiable canonical hash was omitted.",
                            )
                            continue
                        if assertion["id"] in seen_assertion_ids:
                            warn_input(
                                "units.assertions",
                                "optional_draft_assertion_ignored",
                                "A duplicate optional assertion was omitted.",
                            )
                            continue
                        if any(
                            assertion[key] != target[key]
                            for key in ("block_type", "form", "anchor")
                        ):
                            warn_input(
                                "units.assertions",
                                "optional_draft_assertion_ignored",
                                "An assertion with a different target was omitted.",
                            )
                            continue
                        seen_assertion_ids.add(assertion["id"])
                        accepted_assertions.append(assertion)
                        draft_assertions.append({**assertion, "unit_id": unit_id})
                    accepted_refs = [
                        {
                            "kind": reference["kind"],
                            "id": reference["id"],
                            "sha256": reference["sha256"],
                        }
                        for assertion in accepted_assertions
                        for reference in assertion["refs"]
                    ]
                    special_refs = [
                        reference
                        for reference in assertion_refs_by_unit.get(unit_id, ())
                        if reference["kind"] in {"article", "measurement"}
                    ]
                    assertion_refs_by_unit[unit_id] = [*accepted_refs, *special_refs]
                    explicit_observation_ids.update(
                        reference["id"]
                        for reference in accepted_refs
                        if reference["kind"] == "observation"
                    )
                    unit_refs = [
                        ref for assertion in accepted_assertions for ref in assertion["refs"]
                    ]
                    unit_refs.extend(assertion_refs_by_unit.get(unit_id, ()))
                    target["evidence_refs"] = list(
                        dict.fromkeys(
                            ref["id"] for ref in unit_refs if ref["kind"] == "observation"
                        )
                    )
                    target["finding_refs"] = list(
                        dict.fromkeys(ref["id"] for ref in unit_refs if ref["kind"] == "finding")
                    )
                    unit_targets.append(target)
                base["units"] = unit_targets
                base["assertions"] = draft_assertions
            elif isinstance(arguments.get("assertions"), (list, tuple)) and arguments.get(
                "assertions"
            ):
                try:
                    draft_assertions = await self._validated_assertions(
                        investigation_id, arguments.get("assertions")
                    )
                except ValueError:
                    # These annotations are optional for consultation and are not promotion data.
                    draft_assertions = []
                    warn_input(
                        "assertions",
                        "optional_draft_assertion_ignored",
                        "An unverifiable optional assertion was omitted.",
                    )
                base["assertions"] = draft_assertions
                validated_refs = [
                    dict(reference)
                    for assertion in draft_assertions
                    for reference in assertion["refs"]
                ]
                unit_assertion_refs.extend(validated_refs)
                base["_explicit_assertion_refs"] = [dict(item) for item in unit_assertion_refs]
                explicit_observation_ids.update(
                    reference["id"]
                    for reference in validated_refs
                    if reference["kind"] == "observation"
                )
            else:
                base["assertions"] = []
                if "assertions" in arguments and arguments.get("assertions") not in (None, (), []):
                    warn_input(
                        "assertions",
                        "optional_draft_assertion_ignored",
                        "A malformed optional assertion collection was omitted.",
                    )

        if consultation_type == "draft_text" and isinstance(arguments.get("units"), (list, tuple)):
            unit_assertion_refs = [
                reference
                for unit_refs in assertion_refs_by_unit.values()
                for reference in unit_refs
            ]
            base["_explicit_assertion_refs"] = [dict(item) for item in unit_assertion_refs]

        tool_inventory = (
            []
            if editorial
            else [
                {
                    "name": _safe_text(item.name, 64),
                    "schema_version": _safe_text(item.schema_version, 24),
                    "required_arguments": _required_argument_names(item),
                }
                for item in self._available_tool_definitions(context)
                if item.name not in ADVISOR_OPERATOR_TOOL_NAMES
            ]
        )
        evidence_payload: list[dict[str, Any]] = []
        measured_facts: list[dict[str, Any]] = []
        candidate_rules: list[dict[str, Any]] = []

        if editorial:
            base["_input_warnings"] = input_warnings
            (
                evidence,
                evidence_payload,
                measured_facts,
                finding_payload,
                disclosure_omissions,
            ) = await self._editorial_reference_facts(
                investigation_id=investigation_id,
                subject_id=getattr(investigation, "subject_id", None),
                evidence=evidence,
                prompt_data=base,
                explicit_observation_ids=frozenset(explicit_observation_ids),
                envelope=context.envelope,
            )
            base["evidence"] = evidence_payload
            base["measured_facts"] = measured_facts
            base["findings"] = finding_payload
            base["_disclosure_omissions"] = disclosure_omissions
            base["candidate_rules"] = [
                await self._candidate_rule_summary(item)
                for item in evidence
                if "rule" in item.source.casefold() or "rule" in item.object_type.casefold()
            ]
            expected_assertion_sha256 = {
                (item["kind"], item["id"]): item.get("sha256")
                for item in unit_assertion_refs
                if item.get("sha256")
            }
            actual_assertion_sha256 = {
                ("observation", item["evidence_id"]): item["sha256"]
                for item in evidence_payload
                if isinstance(item.get("evidence_id"), str) and isinstance(item.get("sha256"), str)
            }
            actual_assertion_sha256.update(
                {
                    ("finding", item["finding_id"]): item["sha256"]
                    for item in finding_payload
                    if isinstance(item.get("finding_id"), str)
                    and isinstance(item.get("sha256"), str)
                }
            )
            for reference in base.get("_explicit_assertion_refs", ()):
                key = (reference["kind"], reference["id"])
                if reference["kind"] in {"observation", "finding"}:
                    actual_sha256 = actual_assertion_sha256.get(key)
                    if actual_sha256 is None:
                        warn_input(
                            "units.assertions" if "units" in arguments else "assertions",
                            "optional_draft_assertion_ignored",
                            "An assertion with an unavailable canonical reference was omitted.",
                        )
                        ignored_assertion_ref_keys.add(key)
                        continue
                    declared_sha256 = expected_assertion_sha256.get(key)
                    if declared_sha256 is not None and declared_sha256 != actual_sha256:
                        warn_input(
                            "units.assertions" if "units" in arguments else "assertions",
                            "optional_draft_assertion_ignored",
                            "An assertion with an unverifiable canonical hash was omitted.",
                        )
                        ignored_assertion_ref_keys.add(key)
                        continue
                    reference["sha256"] = actual_sha256
            if ignored_assertion_ref_keys:
                base["_explicit_assertion_refs"] = [
                    reference
                    for reference in base.get("_explicit_assertion_refs", ())
                    if (reference["kind"], reference["id"]) not in ignored_assertion_ref_keys
                ]
                base["assertions"] = [
                    assertion
                    for assertion in base.get("assertions", ())
                    if not any(
                        (reference.get("kind"), reference.get("id")) in ignored_assertion_ref_keys
                        for reference in assertion.get("refs", ())
                    )
                ]
                for unit in base.get("units", ()):
                    if not isinstance(unit, dict):
                        continue
                    unit_assertions = [
                        assertion
                        for assertion in base["assertions"]
                        if assertion.get("unit_id") == unit.get("id")
                    ]
                    unit["evidence_refs"] = list(
                        dict.fromkeys(
                            reference["id"]
                            for assertion in unit_assertions
                            for reference in assertion.get("refs", ())
                            if reference.get("kind") == "observation"
                        )
                    )
                    unit["finding_refs"] = list(
                        dict.fromkeys(
                            reference["id"]
                            for assertion in unit_assertions
                            for reference in assertion.get("refs", ())
                            if reference.get("kind") == "finding"
                        )
                    )

        async def verified_measurements() -> tuple[
            list[dict[str, Any]], dict[str, list[dict[str, Any]]]
        ]:
            verified: list[dict[str, Any]] = []
            payloads: dict[str, Mapping[str, Any]] = {}
            observations_by_id = {str(item.id): item for item in evidence}
            for evidence_item in evidence:
                if _is_sample_content_omitted_observation(evidence_item):
                    continue
                try:
                    payload = await self._measurement_payload(evidence_item)
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                    payload = None
                if payload is None:
                    continue
                payloads[str(evidence_item.id)] = payload
                typed = _typed_measurements(evidence_item, payload)
                for measurement, _raw_value in typed:
                    sample_blob = await self._sample_blob_for_hash(
                        investigation_id,
                        evidence_item.object_id,
                        measurement.sample_sha256,
                        context.envelope,
                    )
                    if sample_blob is None:
                        continue
                    verified.append(
                        self._advisor_measurement_row(
                            measurement,
                            blob_id=sample_blob[0],
                            association_id=sample_blob[2],
                            mime_type=sample_blob[3],
                            fragment_bytes=_raw_value,
                            evidence_id=str(evidence_item.id),
                            evidence_sha256=evidence_item.sha256,
                            extractor_version=evidence_item.source_version,
                        )
                    )
                if not typed:
                    for legacy in self._legacy_measurement_rows(payload):
                        sample_blob = await self._sample_blob_for_hash(
                            investigation_id,
                            evidence_item.object_id,
                            legacy.get("sample_sha256"),
                            context.envelope,
                        )
                        if sample_blob is None:
                            continue
                        verified.append(
                            {
                                **legacy,
                                "blob_id": str(sample_blob[0]),
                                "association_id": sample_blob[2],
                                "mime_type": sample_blob[3],
                                "evidence_id": str(evidence_item.id),
                                "evidence_sha256": evidence_item.sha256,
                                "extractor_version": _safe_text(evidence_item.source_version, 96),
                            }
                        )

            verified_by_observation = {
                (
                    item["evidence_id"],
                    item["sample_sha256"],
                    item["kind"],
                    item["offset"],
                    item["value"],
                ): item
                for item in verified
            }
            content_patterns: dict[str, list[dict[str, Any]]] = {}
            raw_measurement_candidates = arguments.get("measurements")
            requested_pattern_ids_list: list[str] = []
            for item in (
                raw_measurement_candidates
                if isinstance(raw_measurement_candidates, (tuple, list))
                else ()
            ):
                if not isinstance(item, Mapping):
                    continue
                pattern_id = item.get("content_pattern_id")
                if isinstance(pattern_id, str):
                    requested_pattern_ids_list.append(pattern_id)
            requested_pattern_ids = tuple(requested_pattern_ids_list)
            pattern_observations = evidence
            pattern_payloads = payloads
            if requested_pattern_ids:
                if callable(getattr(self._observations, "list_for_investigation", None)):
                    listed = await self._list_observations(investigation_id)
                    pattern_observations = tuple(
                        item
                        for item in listed
                        if getattr(item, "investigation_id", investigation_id) == investigation_id
                    )
                    observations_by_id = {str(item.id): item for item in pattern_observations}
                    pattern_payloads = {}
                    for item in pattern_observations:
                        payload = payloads.get(str(item.id))
                        if payload is None:
                            try:
                                payload = await self._measurement_payload(item)
                            except (
                                UnicodeDecodeError,
                                json.JSONDecodeError,
                                TypeError,
                                ValueError,
                            ):
                                payload = None
                        if payload is not None:
                            pattern_payloads[str(item.id)] = payload

            for candidate in verify_content_pattern_candidates(
                pattern_observations,
                pattern_payloads,
                candidate_ids=requested_pattern_ids or None,
            ):
                rows: list[dict[str, Any]] = []
                for measurement in candidate.measurements:
                    observation = observations_by_id.get(measurement.observation_id)
                    if observation is None:
                        continue
                    sample_blob = await self._sample_blob_for_hash(
                        investigation_id,
                        observation.object_id,
                        measurement.sample_sha256,
                        context.envelope,
                    )
                    identity = (
                        measurement.observation_id,
                        measurement.sample_sha256,
                        measurement.bridge_kind,
                        measurement.offset,
                        measurement.bridge_value,
                    )
                    row = verified_by_observation.get(identity)
                    if row is None:
                        row = self._advisor_measurement_row(
                            measurement,
                            blob_id=sample_blob[0] if sample_blob is not None else None,
                            association_id=sample_blob[2] if sample_blob is not None else None,
                            mime_type=sample_blob[3] if sample_blob is not None else None,
                            evidence_id=measurement.observation_id,
                            evidence_sha256=observation.sha256,
                            extractor_version=observation.source_version,
                        )
                    rows.append(row)
                if rows:
                    content_patterns[candidate.id] = rows
            return verified, content_patterns

        if not editorial:
            for item in evidence:
                row: dict[str, Any] = {
                    "evidence_id": str(item.id),
                    "kind": item.kind.value,
                    "object_type": _safe_text(item.object_type, 48),
                    "sha256": item.sha256,
                    "source": _safe_text(item.source, 96),
                }
                if item.object_type.casefold() in {
                    "sample",
                    "file",
                    "sample_observation",
                    "sha256",
                } and re.fullmatch(r"[0-9a-f]{64}", item.object_id.casefold()):
                    row["sample_sha256"] = item.object_id.casefold()
                    row["content_omission_reason"] = (
                        "sample_bytes_not_included_without_targeted_range"
                    )
                    row["content_request_hint"] = (
                        "Select a verified measurement by blob_id, kind, offset, and value; "
                        "its canonical length must match the sample bytes."
                    )
                if (
                    current is not None
                    and not self._disclosure_policy.ignores_restriction_labels("advisor.consult")
                    and row.get("sample_sha256") in current.restricted_sample_hashes
                ):
                    row["content_excerpts"] = []
                    row["content_omission_reason"] = "sample_disclosure_restricted"
                    row["content_request_hint"] = (
                        "A current sample disclosure restriction prevents sending this content."
                    )
                    row.pop("sample_sha256", None)
                if _is_sample_content_omitted_observation(item):
                    row["content_excerpts"] = []
                    row["content_omission_reason"] = (
                        "subject_sample_reuse_content_not_for_advisor"
                        if _is_subject_sample_reuse_observation(item)
                        else "sample_bytes_not_included_without_targeted_range"
                    )
                    row["content_request_hint"] = (
                        "Select a verified measurement by blob_id, kind, offset, and value; "
                        "its canonical length must match the sample bytes."
                    )
                else:
                    (
                        row["content_excerpts"],
                        row["blob_read_verified"],
                        row["blob_read_failure_reason"],
                    ) = await self._observation_content_projection(
                        item, include_unclassified=str(item.id) in explicit_observation_ids
                    )
                    if row["blob_read_verified"] is False:
                        row["content_omission_reason"] = (
                            row["blob_read_failure_reason"]
                            or "canonical_observation_blob_unreadable"
                        )
                if _is_sample_content_omitted_observation(item):
                    measured_rows = []
                else:
                    try:
                        measured_rows = await self._measurement_rows(item)
                    except _AdvisorInputValidationError:
                        raise
                    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                        measured_rows = []
                sample_hashes = tuple(
                    dict.fromkeys(
                        value
                        for measurement in measured_rows
                        if isinstance((value := measurement.get("sample_sha256")), str) and value
                    )
                )
                if sample_hashes:
                    row["sample_sha256"] = sample_hashes[0]
                    row["sample_sha256s"] = list(sample_hashes)
                    row.setdefault(
                        "content_omission_reason",
                        "sample_bytes_not_included_without_targeted_range",
                    )
                    row.setdefault(
                        "content_request_hint",
                        "Select a verified measurement by blob_id, kind, offset, and value; "
                        "its canonical length must match the sample bytes.",
                    )
                sample_blob = None
                if measured_rows:
                    sample_blob = await self._sample_blob_for_hash(
                        investigation_id,
                        item.object_id,
                        measured_rows[0].get("sample_sha256"),
                        context.envelope,
                    )
                restricted_measurement_hashes = {
                    sample_hash
                    for sample_hash in sample_hashes
                    if (
                        current is not None
                        and not self._disclosure_policy.ignores_restriction_labels(
                            "advisor.consult"
                        )
                        and sample_hash in current.restricted_sample_hashes
                    )
                }
                if restricted_measurement_hashes:
                    row["content_excerpts"] = []
                    row["content_omission_reason"] = "sample_disclosure_restricted"
                    row["content_request_hint"] = (
                        "A current sample disclosure restriction prevents sending this range."
                    )
                    row.pop("sample_sha256", None)
                    row.pop("sample_sha256s", None)
                if sample_blob is not None:
                    row["sample_blob_id"] = str(sample_blob[0])
                    row["measurement_count"] = len(measured_rows)
                    for measurement in measured_rows:
                        measurement_sample = await self._sample_blob_for_hash(
                            investigation_id,
                            item.object_id,
                            measurement.get("sample_sha256"),
                            context.envelope,
                        )
                        if measurement_sample is None:
                            continue
                        measured_facts.append(
                            {
                                "evidence_id": str(item.id),
                                "blob_id": str(measurement_sample[0]),
                                "sample_sha256": measurement_sample[1],
                                "association_id": measurement_sample[2],
                                "mime_type": measurement_sample[3],
                                "extractor_version": _safe_text(item.source_version, 64),
                                **measurement,
                            }
                        )
                elif item.object_type in {"network_capture", "pcap", "pcapng"}:
                    row["representation"] = "quarantined_network_capture"
                try:
                    protocol_facts = await self._measured_protocol_facts(item)
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                    protocol_facts = []
                measured_facts.extend(
                    {"evidence_id": str(item.id), **fact} for fact in protocol_facts
                )
                if "rule" in item.source.casefold() or "rule" in item.object_type.casefold():
                    candidate_rules.append(await self._candidate_rule_summary(item))
                evidence_payload.append(row)
            base["evidence"] = evidence_payload
            base["measured_facts"] = measured_facts
            base["tools"] = tool_inventory
            base["gaps"] = [
                value
                for value in (
                    *context.blocked_capabilities,
                    *(
                        f"{name}:{reason}"
                        for name, reason in context.unavailable_tool_reasons.items()
                    ),
                )
            ]
            base["candidate_rules"] = candidate_rules
        if consultation_type in {"plan_investigation", "pivot_strategy"}:
            available_observation_ids = {item.id for item in evidence}
            findings = self._latest_findings(await self._list_findings(investigation_id))
            findings = tuple(
                item
                for item in findings
                if set(getattr(item, "observation_refs", ())).issubset(available_observation_ids)
            )
            base["findings"] = [
                {
                    "finding_id": str(item.id),
                    "sha256": _advisor_source_sha256("finding", item),
                    "kind": item.kind.value,
                    "assessment": item.assessment.value,
                    "line": item.statement,
                    "observation_refs": [str(value) for value in item.observation_refs],
                    "claim_refs": [str(value) for value in item.claim_refs],
                    "limitations": list(item.limitations),
                }
                for item in findings
            ]
        elif consultation_type == "draft_text":
            measurement_candidates = arguments.get("measurements")
            measurement_assertion_refs = {
                item["id"] for item in unit_assertion_refs if item["kind"] == "measurement"
            }
            if measurement_candidates is not None or measurement_assertion_refs:
                measurements, content_patterns = await verified_measurements()
                selection_fallback = False
                if measurement_candidates is not None:
                    measurements, selection_fallback = self._advisory_measurement_selection(
                        measurements,
                        measurement_candidates,
                        content_patterns=content_patterns,
                    )
                    if selection_fallback:
                        warn_input(
                            "measurements",
                            "optional_measurements_ignored",
                            "Malformed or unverifiable selections were ignored; only canonical "
                            "measurements were used.",
                        )
                else:
                    measurements = self._select_discriminating_measurements(measurements)
                measurement_rows = [
                    {**measurement, "measurement_id": f"m{index:03d}"}
                    for index, measurement in enumerate(measurements, start=1)
                ]
                measurement_by_id = {str(item["measurement_id"]): item for item in measurement_rows}
                if measurement_candidates is None:
                    missing_measurement_ids = measurement_assertion_refs.difference(
                        measurement_by_id
                    )
                    if missing_measurement_ids:
                        warn_input(
                            "units.assertions" if "units" in arguments else "assertions",
                            "optional_draft_assertion_ignored",
                            "An assertion with an unverifiable measurement reference was omitted.",
                        )
                        ignored_assertion_ref_keys.update(
                            ("measurement", item) for item in missing_measurement_ids
                        )
                    measurement_rows = [
                        measurement_by_id[reference["id"]]
                        for reference in base.get("_explicit_assertion_refs", ())
                        if reference["kind"] == "measurement"
                        and reference["id"] in measurement_by_id
                    ]
                measurement_rows = await self._verify_task_targeted_measurements(
                    measurement_rows,
                    task=question,
                    explicit_selection=(
                        measurement_candidates is not None and not selection_fallback
                    )
                    or bool(measurement_assertion_refs),
                )
                measurement_by_id = {str(item["measurement_id"]): item for item in measurement_rows}
                base["measurements"] = measurement_rows
                base["explicit_measurement_selection"] = (
                    measurement_candidates is not None and not selection_fallback
                )
                base["measurement_selection_fallback"] = selection_fallback
                for reference in list(base.get("_explicit_assertion_refs", ())):
                    if reference["kind"] != "measurement":
                        continue
                    measurement_row = measurement_by_id.get(reference["id"])
                    if measurement_row is None:
                        warn_input(
                            "units.assertions" if "units" in arguments else "assertions",
                            "optional_draft_assertion_ignored",
                            "An assertion with an unverifiable measurement reference was omitted.",
                        )
                        ignored_assertion_ref_keys.add(("measurement", reference["id"]))
                        continue
                    actual_sha256 = hashlib.sha256(
                        json.dumps(
                            measurement_row,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    ).hexdigest()
                    declared_sha256 = reference.get("sha256")
                    if declared_sha256 is not None and declared_sha256 != actual_sha256:
                        warn_input(
                            "units.assertions" if "units" in arguments else "assertions",
                            "optional_draft_assertion_ignored",
                            "An assertion with an unverifiable measurement hash was omitted.",
                        )
                        ignored_assertion_ref_keys.add(("measurement", reference["id"]))
                        continue
                    reference["sha256"] = actual_sha256
                if ignored_assertion_ref_keys:
                    base["_explicit_assertion_refs"] = [
                        item
                        for item in base.get("_explicit_assertion_refs", ())
                        if (item["kind"], item["id"]) not in ignored_assertion_ref_keys
                    ]
        elif consultation_type == "yara_draft":
            measurements, content_patterns = await verified_measurements()
            candidates = arguments.get("measurements")
            measurements, selection_fallback = self._advisory_measurement_selection(
                measurements, candidates, content_patterns=content_patterns
            )
            if selection_fallback:
                warn_input(
                    "measurements",
                    "optional_measurements_ignored",
                    "Malformed or unverifiable selections were ignored; only canonical "
                    "measurements were used.",
                )
            measurements = await self._verify_task_targeted_measurements(
                measurements,
                task=question,
                explicit_selection=candidates is not None and not selection_fallback,
            )
            measurements = [
                {**measurement, "measurement_id": f"m{index:03d}"}
                for index, measurement in enumerate(measurements, start=1)
            ]
            base = {
                "investigation_id": str(investigation_id),
                "consultation_type": consultation_type,
                "question": question,
                "article_source_ref": f"article:{snapshot.synthesis_sha256}",
                "article_sha256": snapshot.synthesis_sha256,
                "article_passages": article_passages,
                "evidence": base["evidence"],
                "measured_facts": base["measured_facts"],
                "measurements": measurements,
                "explicit_measurement_selection": (
                    candidates is not None and not selection_fallback
                ),
                "measurement_selection_fallback": selection_fallback,
                "tools": tool_inventory,
                "candidate_rules": candidate_rules,
                "gaps": base["gaps"],
                "limitation": "These measured fields are untrusted and may be incomplete.",
                "truncation": {},
            }
        elif consultation_type == "suricata_draft":
            network_facts: list[dict[str, Any]] = []
            for item in evidence:
                if item.object_type.casefold() not in {
                    "network_capture",
                    "pcap",
                    "pcapng",
                    "protocol_model",
                    "network_protocol_model",
                    "protocol_capture",
                }:
                    continue
                try:
                    facts = await self._measured_protocol_facts(item)
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                    facts = []
                for fact in facts:
                    network_facts.append(
                        {
                            "fact_id": f"nf{len(network_facts) + 1:03d}",
                            "evidence_id": str(item.id),
                            "observation_sha256": item.sha256,
                            "field": fact["kind"],
                            "value": fact["value"],
                        }
                    )
            base["network_facts"] = network_facts
        elif consultation_type == "figure_plan":
            raw_finding_refs = arguments.get("finding_refs", ())
            if not isinstance(raw_finding_refs, (list, tuple)):
                warn_input(
                    "finding_refs",
                    "optional_finding_selection_ignored",
                    "Malformed optional finding references were omitted; current findings "
                    "will be used.",
                )
                raw_finding_refs = ()
            requested_finding_ids_list: list[UUID] = []
            try:
                for item in raw_finding_refs:
                    identifier = UUID(str(item))
                    if identifier not in requested_finding_ids_list:
                        requested_finding_ids_list.append(identifier)
                    else:
                        warn_input(
                            "finding_refs",
                            "optional_finding_selection_ignored",
                            "Duplicate optional finding references were omitted.",
                        )
            except (TypeError, ValueError):
                warn_input(
                    "finding_refs",
                    "optional_finding_selection_ignored",
                    "Malformed optional finding references were omitted; current findings "
                    "will be used.",
                )
                requested_finding_ids_list = []
            requested_finding_ids = tuple(requested_finding_ids_list)
            all_findings = {
                item.id: item
                for item in await self._list_findings(investigation_id)
                if item.investigation_id == investigation_id
            }
            missing_finding_ids = [
                item for item in requested_finding_ids if item not in all_findings
            ]
            if missing_finding_ids:
                warn_input(
                    "finding_refs",
                    "optional_finding_selection_ignored",
                    "Unavailable optional findings were omitted; current findings will be used.",
                )
                requested_finding_ids = tuple(
                    item for item in requested_finding_ids if item in all_findings
                )
            available_observation_ids = {item.id for item in evidence}
            selected_finding_ids = requested_finding_ids or tuple(
                item.id
                for item in self._latest_findings(tuple(all_findings.values()))
                if set(getattr(item, "observation_refs", ())).issubset(available_observation_ids)
            )
            findings = tuple(all_findings[item] for item in selected_finding_ids)
            base["findings"] = [
                {
                    "finding_id": str(item.id),
                    "sha256": _advisor_source_sha256("finding", item),
                    "kind": item.kind.value,
                    "assessment": item.assessment.value,
                    "line": item.statement,
                    "observation_refs": [str(value) for value in item.observation_refs],
                    "claim_refs": [str(value) for value in item.claim_refs],
                    "limitations": list(item.limitations),
                }
                for item in findings
            ]
            base["finding_refs"] = [str(item) for item in selected_finding_ids]
        if consultation_type not in {
            "plan_investigation",
            "pivot_strategy",
            "figure_plan",
            "draft_text",
            "review_text",
        }:
            available_observation_ids = {item.id for item in evidence}
            current_findings = self._latest_findings(await self._list_findings(investigation_id))
            base["findings"] = [
                {
                    "finding_id": str(item.id),
                    "sha256": _advisor_source_sha256("finding", item),
                    "kind": item.kind.value,
                    "assessment": item.assessment.value,
                    "line": item.statement,
                    "observation_refs": [str(value) for value in item.observation_refs],
                    "claim_refs": [str(value) for value in item.claim_refs],
                    "limitations": list(item.limitations),
                }
                for item in current_findings
                if set(getattr(item, "observation_refs", ())).issubset(available_observation_ids)
            ]

        if consultation_type in {"plan_investigation", "pivot_strategy"} or (
            consultation_type in _TYPED_CONSULTATION_TYPES
            and consultation_type not in {"yara_draft", "draft_text"}
        ):
            measurements, content_patterns = await verified_measurements()
            candidates = arguments.get("measurements")
            measurements, selection_fallback = self._advisory_measurement_selection(
                measurements, candidates, content_patterns=content_patterns
            )
            if selection_fallback:
                warn_input(
                    "measurements",
                    "optional_measurements_ignored",
                    "Malformed or unverifiable selections were ignored; only canonical "
                    "measurements were used.",
                )
            measurements = await self._verify_task_targeted_measurements(
                measurements,
                task=question,
                explicit_selection=candidates is not None and not selection_fallback,
            )
            base["measurements"] = [
                {**measurement, "measurement_id": f"m{index:03d}"}
                for index, measurement in enumerate(measurements, start=1)
            ]
            base["explicit_measurement_selection"] = (
                candidates is not None and not selection_fallback
            )
            base["measurement_selection_fallback"] = selection_fallback
        # Every consultation carries sample provenance only. Targeted ranges
        # flow through verified measurement rows, never through sample inventory.
        sample_rows = await self._sample_inventory(
            investigation_id,
            evidence,
            context.envelope,
            include_content=False,
        )
        covered_sample_blob_ids: set[str] = set()
        for item in base.get("measurements", ()):
            if (
                isinstance(item, Mapping)
                and item.get("range_verified") is True
                and item.get("covers_whole_sample") is True
            ):
                blob_id = item.get("blob_id")
                if isinstance(blob_id, str):
                    covered_sample_blob_ids.add(_safe_text(blob_id, 64))
        for sample_row in sample_rows:
            blob_id = sample_row.get("blob_id")
            if isinstance(blob_id, str) and _safe_text(blob_id, 64) in covered_sample_blob_ids:
                sample_row["covers_whole_sample"] = True
        base["samples"] = sample_rows
        association_ids_by_evidence: dict[str, list[str]] = {}
        mime_types_by_evidence: dict[str, list[str]] = {}
        for sample in sample_rows:
            association_id = sample.get("association_id")
            evidence_ids = sample.get("evidence_ids")
            mime_type = sample.get("mime_type")
            if not isinstance(association_id, str) or not isinstance(evidence_ids, list):
                continue
            for evidence_id in evidence_ids:
                if isinstance(evidence_id, str):
                    association_ids_by_evidence.setdefault(evidence_id, []).append(association_id)
                    if isinstance(mime_type, str) and mime_type:
                        mime_types_by_evidence.setdefault(evidence_id, []).append(mime_type)
        observations_by_id = {str(item.id): item for item in evidence}
        for evidence_row in base.get("evidence", ()):
            if not isinstance(evidence_row, dict):
                continue
            evidence_id = evidence_row.get("evidence_id")
            excerpts = evidence_row.get("content_excerpts")
            if not isinstance(evidence_id, str) or not isinstance(excerpts, list):
                continue
            observation = observations_by_id.get(evidence_id)
            if observation is None:
                continue
            if _is_downloaded_sample_bytes_observation(observation):
                matching_sample = next(
                    (
                        sample
                        for sample in sample_rows
                        if sample.get("sha256") == observation.sha256
                        and evidence_id in sample.get("evidence_ids", ())
                    ),
                    None,
                )
                if matching_sample is not None:
                    evidence_row["content_omission_reason"] = (
                        "sample_bytes_not_included_without_targeted_range"
                    )
                    evidence_row["content_request_hint"] = (
                        "Select a verified measurement by blob_id, kind, offset, and value; "
                        "its canonical length must match the sample bytes."
                    )
                    if matching_sample.get("content_status") != "not_requested_for_consultation":
                        evidence_row["blob_read_failure_reason"] = _sample_blob_failure_reason(
                            matching_sample.get("content_status")
                        )
            provenance = [
                f"evidence_id={evidence_id}",
                f"blob_id={observation.blob_id}",
                *(
                    f"association_id={association_id}"
                    for association_id in association_ids_by_evidence.get(evidence_id, ())
                ),
                *(
                    f"mime_type={mime_type}"
                    for mime_type in mime_types_by_evidence.get(evidence_id, ())
                ),
            ]
            for excerpt in excerpts:
                if not isinstance(excerpt, dict) or excerpt.get("kind") not in {
                    "hex",
                    "base64",
                    "bytes",
                }:
                    continue
                title = excerpt.get("title")
                if not isinstance(title, str) or "encoding=" not in title:
                    continue
                missing_provenance = [item for item in provenance if item not in title]
                if missing_provenance:
                    excerpt["title"] = title + "; " + "; ".join(missing_provenance)
        if input_warnings:
            base["_input_warnings"] = input_warnings
        compacted = _compact_advisor_data(base, consultation_type)
        if consultation_type in {"draft_text", "yara_draft", "suricata_draft", "figure_plan"}:
            compacted["transmitted_refs"] = _typed_transmitted_refs(compacted, snapshot)
        return compacted

    async def _editorial_reference_facts(
        self,
        *,
        investigation_id: UUID,
        subject_id: UUID | None = None,
        evidence: tuple[EvidenceObservation, ...],
        prompt_data: Mapping[str, Any],
        explicit_observation_ids: frozenset[str] = frozenset(),
        envelope: InvestigationEnvelope | None = None,
    ) -> tuple[
        tuple[EvidenceObservation, ...],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        """Load compact, deduplicated source summaries for editorial citations."""
        references: list[tuple[str, UUID]] = []
        seen: set[tuple[str, UUID]] = set()

        def add(kind: str, raw_id: object) -> None:
            if not isinstance(raw_id, (str, UUID)):
                return
            try:
                identifier = UUID(str(raw_id))
            except (TypeError, ValueError):
                raise _AdvisorInputValidationError("editorial_reference_invalid") from None
            key = (kind, identifier)
            if key not in seen:
                seen.add(key)
                references.append(key)

        explicit_finding_ids: set[str] = set()

        def add_unit(unit: object) -> None:
            if not isinstance(unit, Mapping):
                return
            for raw_id in unit.get("evidence_refs", ()):
                add("observation", raw_id)
            for raw_id in unit.get("finding_refs", ()):
                add("finding", raw_id)
                explicit_finding_ids.add(str(raw_id))

        for unit in prompt_data.get("units", ()):
            add_unit(unit)
        review_text = prompt_data.get("review_text")
        if isinstance(review_text, Mapping):
            add_unit(review_text)
        for assertion in prompt_data.get("assertions", ()):
            if not isinstance(assertion, Mapping):
                continue
            for reference in assertion.get("refs", ()):
                if isinstance(reference, Mapping) and reference.get("kind") in {
                    "observation",
                    "finding",
                }:
                    add(str(reference["kind"]), reference.get("id"))
                    if reference["kind"] == "finding":
                        explicit_finding_ids.add(str(reference.get("id")))
        for reference in prompt_data.get("_explicit_assertion_refs", ()):
            if isinstance(reference, Mapping) and reference.get("kind") in {
                "observation",
                "finding",
            }:
                add(str(reference["kind"]), reference.get("id"))
                if reference["kind"] == "finding":
                    explicit_finding_ids.add(str(reference.get("id")))
        explicit_observation_refs = {
            str(identifier) for kind, identifier in references if kind == "observation"
        } | set(explicit_observation_ids)
        observations_by_id = {item.id: item for item in evidence}
        associations = await self._list_sample_associations(investigation_id)
        associated_hashes = {
            sample_hash
            for association in associations
            if isinstance((sample_hash := getattr(association, "sample_sha256", None)), str)
        }
        samples = await self._list_subject_samples(subject_id)
        samples_by_hash: dict[str, list[Any]] = {}
        for sample in samples:
            for sample_hash in (
                getattr(sample, "expected_hash", None),
                getattr(sample, "source_object_id", None),
            ):
                if isinstance(sample_hash, str) and sample_hash:
                    samples_by_hash.setdefault(sample_hash.casefold(), []).append(sample)
        disclosure_omissions: list[dict[str, Any]] = []
        omitted_observation_ids: set[UUID] = set()
        finding_linked_observation_refs: set[UUID] = set()

        async def observation_disclosure_block(
            observation: EvidenceObservation,
        ) -> tuple[str, str] | None:
            unassociated_hashes = (
                await self._observation_referenced_sample_hashes(observation)
            ) - associated_hashes
            if unassociated_hashes:
                return (
                    "advisor_observation_sample_not_associated",
                    "its sample hash is not associated with this investigation",
                )
            object_type = observation.object_type.casefold()
            if object_type in {"sample", "file", "sample_observation", "sha256"}:
                sample_hashes = await self._observation_referenced_sample_hashes(observation)
                for sample_hash in sample_hashes:
                    restrictions = {
                        source
                        for sample in samples_by_hash.get(sample_hash, ())
                        for source in _sample_disclosure_restriction_sources(
                            sample,
                            envelope,
                            disclosure_profile=self._disclosure_policy.profile,
                        )
                    }
                    if restrictions:
                        names = ", ".join(sorted(restrictions))
                        return (
                            "advisor_observation_disclosure_restricted",
                            "its associated sample is blocked by current disclosure policy "
                            f"({names})",
                        )
            if object_type in {"source_document", "document"}:
                try:
                    document_id = UUID(observation.object_id)
                except (TypeError, ValueError):
                    return (
                        "advisor_observation_disclosure_restricted",
                        "its source document reference is malformed; correct or remove "
                        "the reference",
                    )
                getter = getattr(self._source_documents, "get", None)
                document = await getter(document_id) if callable(getter) else None
                if document is None or (
                    subject_id is not None and document.subject_id != subject_id
                ):
                    return (
                        "advisor_observation_disclosure_restricted",
                        "its source document is unavailable for this investigation; restore "
                        "the canonical "
                        "document association or remove the reference",
                    )
                document_restrictions = _sample_disclosure_restriction_sources(
                    document,
                    envelope,
                    disclosure_profile=self._disclosure_policy.profile,
                )
                if document_restrictions:
                    names = ", ".join(sorted(document_restrictions))
                    return (
                        "advisor_observation_disclosure_restricted",
                        f"its source document is blocked by current disclosure policy ({names})",
                    )
            return None

        async def consider_observation(observation: EvidenceObservation, *, explicit: bool) -> bool:
            block = await observation_disclosure_block(observation)
            if block is None:
                add("observation", observation.id)
                return True
            if explicit and "associated sample is blocked" in block[1]:
                # The consultation-level disclosure gate returns the established sample-policy
                # refusal, including its restriction trace, for explicitly cited samples.
                add("observation", observation.id)
                return True
            if explicit:
                raise _AdvisorInputValidationError(
                    block[0],
                    reference=str(observation.id),
                    cause_reason=(
                        f"The cited observation {observation.id} cannot be disclosed because "
                        f"{block[1]}; remove the reference or correct the canonical source policy."
                    ),
                )
            if observation.id not in omitted_observation_ids:
                omitted_observation_ids.add(observation.id)
                disclosure_omissions.append(
                    {
                        "kind": "observation",
                        "id": str(observation.id),
                        "sha256": observation.sha256,
                        "source_ref": {
                            "kind": "observation",
                            "id": str(observation.id),
                            "sha256": observation.sha256,
                        },
                        "reason": (
                            "Intentionally omitted: not disclosable under current policy "
                            f"because {block[1]}."
                        ),
                    }
                )
            return False

        for observation in evidence:
            await consider_observation(
                observation,
                explicit=str(observation.id) in explicit_observation_refs,
            )
        available_observation_ids = set(observations_by_id) - omitted_observation_ids
        if callable(getattr(self._findings, "list_for_investigation", None)):
            listed_findings = await self._list_findings(investigation_id)
            current_findings = self._latest_findings(listed_findings)
            for finding in listed_findings:
                if str(finding.id) in explicit_finding_ids:
                    for observation_ref in getattr(finding, "observation_refs", ()):
                        linked_observation = observations_by_id.get(observation_ref)
                        if linked_observation is None:
                            add("observation", observation_ref)
                        else:
                            included = await consider_observation(
                                linked_observation,
                                explicit=str(linked_observation.id) in explicit_observation_refs,
                            )
                            if included:
                                finding_linked_observation_refs.add(linked_observation.id)
            target_context = [str(prompt_data.get("question", ""))]
            for target in (*prompt_data.get("units", ()), prompt_data.get("review_text", {})):
                if isinstance(target, Mapping):
                    target_context.extend(
                        value
                        for key in ("block_type", "anchor", "text")
                        if isinstance((value := target.get(key)), str)
                    )
            target_terms = _terms(" ".join(target_context))
            for finding in current_findings:
                finding_context = " ".join(
                    str(value)
                    for value in (
                        getattr(finding, "kind", ""),
                        getattr(finding, "statement", ""),
                        *getattr(finding, "limitations", ()),
                        *getattr(finding, "claim_refs", ()),
                    )
                )
                is_targeted = str(finding.id) in explicit_finding_ids or bool(
                    target_terms.intersection(_terms(finding_context))
                )
                if is_targeted and set(getattr(finding, "observation_refs", ())).issubset(
                    available_observation_ids
                ):
                    add("finding", finding.id)
        finding_items: list[Any] = []
        observation_items: list[EvidenceObservation] = []

        async def find_one(repository: Any, identifier: UUID) -> Any | None:
            current = self._consultation_context(investigation_id)
            if current is not None and repository is self._observations:
                return current.observations_by_id.get(identifier)
            if current is not None and repository is self._findings:
                return next(
                    (item for item in current.findings if getattr(item, "id", None) == identifier),
                    None,
                )
            getter = getattr(repository, "get", None)
            if callable(getter):
                return await getter(identifier)
            listing = getattr(repository, "list_for_investigation", None)
            if callable(listing):
                return next(
                    (
                        item
                        for item in await listing(investigation_id)
                        if getattr(item, "id", None) == identifier
                    ),
                    None,
                )
            return None

        def warn_unavailable_reference(kind: str, identifier: UUID) -> None:
            warnings = prompt_data.get("_input_warnings")
            if not isinstance(warnings, list):
                return
            warning = {
                "field": "editorial_assertions",
                "code": "optional_draft_assertion_ignored",
                "detail_safe": (
                    f"An optional {kind} reference was not available in the current "
                    "investigation context and was omitted."
                ),
                "reference": str(identifier),
            }
            if warning not in warnings:
                warnings.append(warning)

        for kind, identifier in references:
            if kind == "observation":
                item = observations_by_id.get(identifier)
                if item is None:
                    item = await find_one(self._observations, identifier)
                if item is None or item.investigation_id != investigation_id:
                    warn_unavailable_reference(kind, identifier)
                    continue
                if not await consider_observation(
                    item, explicit=str(identifier) in explicit_observation_refs
                ):
                    continue
                observations_by_id[identifier] = item
                observation_items.append(item)
            else:
                item = await find_one(self._findings, identifier)
                if item is None or item.investigation_id != investigation_id:
                    warn_unavailable_reference(kind, identifier)
                    continue
                finding_items.append(item)

        observation_payload: list[dict[str, Any]] = []
        measured_payload: list[dict[str, Any]] = []
        for item in observation_items:
            row: dict[str, Any] = {
                "evidence_id": str(item.id),
                "sha256": item.sha256,
                "kind": item.kind.value,
                "object_type": _safe_text(item.object_type, 48),
                "source": _safe_text(item.source, 48),
            }
            if item.object_type.casefold() in {
                "sample",
                "file",
                "sample_observation",
                "sha256",
            } and re.fullmatch(r"[0-9a-f]{64}", item.object_id.casefold()):
                row["sample_sha256"] = item.object_id.casefold()
                row["content_omission_reason"] = "sample_bytes_not_included_without_targeted_range"
                row["content_request_hint"] = (
                    "Select a verified measurement by blob_id, kind, offset, and value; "
                    "its canonical length must match the sample bytes."
                )
            sample_content_omitted = _is_sample_content_omitted_observation(item)
            if sample_content_omitted:
                row["content_excerpts"] = []
                row["content_omission_reason"] = (
                    "subject_sample_reuse_content_not_for_advisor"
                    if _is_subject_sample_reuse_observation(item)
                    else "sample_bytes_not_included_without_targeted_range"
                )
                row["content_request_hint"] = (
                    "Select a verified measurement by blob_id, kind, offset, and value; "
                    "its canonical length must match the sample bytes."
                )
            else:
                (
                    row["content_excerpts"],
                    row["blob_read_verified"],
                    row["blob_read_failure_reason"],
                ) = await self._observation_content_projection(
                    item,
                    include_unclassified=(
                        str(item.id) in explicit_observation_refs
                        or item.id in finding_linked_observation_refs
                    ),
                )
            observation_payload.append(row)

            if sample_content_omitted:
                measurements = []
            else:
                try:
                    measurements = await self._measurement_rows(item)
                except _AdvisorInputValidationError:
                    raise
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
                    measurements = []
            omitted_sample_bytes = False
            for measurement in measurements:
                raw_value = measurement.get("value")
                kind = str(measurement.get("kind", "measurement"))
                declared_encoding = measurement.get("encoding")
                encoding = (
                    declared_encoding.casefold().replace("-", "")
                    if isinstance(declared_encoding, str)
                    else ""
                )
                fragment_bytes: bytes | None = None
                if isinstance(raw_value, (bytes, bytearray, memoryview)):
                    fragment_bytes = bytes(raw_value)
                    sample_material = base64.b64encode(fragment_bytes).decode("ascii")
                    encoding = "base64"
                elif isinstance(raw_value, (list, tuple)) and all(
                    type(value) is int and 0 <= value <= 255 for value in raw_value
                ):
                    fragment_bytes = bytes(raw_value)
                    sample_material = base64.b64encode(fragment_bytes).decode("ascii")
                    encoding = "base64"
                else:
                    sample_material = str(raw_value or "")
                    if encoding in {"raw", "legacytyped"} and kind.casefold() == "hex":
                        encoding = "hex"
                    elif encoding == "legacytyped" and kind.casefold() in {"hex", "base64"}:
                        encoding = kind.casefold()
                    if isinstance(raw_value, str):
                        compact_value = re.sub(r"\s+", "", raw_value)
                        if encoding in {"hex", "hexdump"} or (
                            kind.casefold() == "hex" and not encoding
                        ):
                            try:
                                fragment_bytes = bytes.fromhex(compact_value)
                                encoding = "hex"
                            except ValueError:
                                fragment_bytes = None
                        elif encoding == "base64" or kind.casefold() == "base64":
                            try:
                                fragment_bytes = base64.b64decode(compact_value, validate=True)
                                encoding = "base64"
                            except (ValueError, binascii.Error):
                                fragment_bytes = None
                        elif kind.casefold() == "bytes":
                            try:
                                if compact_value and re.fullmatch(
                                    r"(?i)(?:[0-9a-f]{2})+", compact_value
                                ):
                                    fragment_bytes = bytes.fromhex(compact_value)
                                    encoding = "hex"
                                else:
                                    fragment_bytes = base64.b64decode(compact_value, validate=True)
                                    encoding = "base64"
                            except (ValueError, binascii.Error):
                                fragment_bytes = None

                sample_hash = measurement.get("sample_sha256")
                if sample_hash and (
                    kind.casefold() in {"hex", "hexdump", "base64", "bytes"}
                    or encoding in {"hex", "hexdump", "base64", "bytes", "raw"}
                ):
                    omitted_sample_bytes = True
                    continue
                sample_blob = await self._sample_blob_for_hash(
                    investigation_id,
                    item.object_id,
                    sample_hash,
                    envelope,
                )
                current = self._consultation_context(investigation_id)
                if (
                    sample_hash
                    and current is not None
                    and not self._disclosure_policy.ignores_restriction_labels("advisor.consult")
                    and sample_hash in current.restricted_sample_hashes
                ):
                    row["content_excerpts"] = []
                    row["content_omission_reason"] = "sample_disclosure_restricted"
                    row["content_request_hint"] = (
                        "A current sample disclosure restriction prevents sending this range."
                    )
                    row.pop("sample_sha256", None)
                    row.pop("sample_sha256s", None)
                    omitted_sample_bytes = True
                    continue
                fact: dict[str, Any] = {
                    "evidence_id": str(item.id),
                    "kind": kind,
                    "sample_material": sample_material,
                }
                offset = measurement.get("offset")
                if type(offset) is int and offset >= 0:
                    fact["offset"] = offset
                for key in ("length", "byte_length"):
                    value = measurement.get(key)
                    if type(value) is int and value >= 0:
                        fact[key] = value
                byte_length = len(fragment_bytes) if fragment_bytes is not None else None
                if byte_length is not None:
                    fact["byte_length"] = byte_length
                if encoding and encoding != "legacytyped":
                    fact["encoding"] = encoding
                fragment_sha256 = (
                    hashlib.sha256(fragment_bytes).hexdigest()
                    if fragment_bytes is not None
                    else measurement.get("fragment_sha256")
                )
                if isinstance(fragment_sha256, str) and re.fullmatch(
                    r"(?i)[0-9a-f]{64}", fragment_sha256
                ):
                    fact["fragment_sha256"] = fragment_sha256
                for key in ("sample_sha256", "evidence_sha256", "source_file"):
                    value = measurement.get(key)
                    if isinstance(value, str) and value:
                        fact[key] = value
                if sample_blob is not None:
                    blob_id, _sample_sha256, association_id, mime_type = sample_blob
                    fact["blob_id"] = str(blob_id)
                    if association_id:
                        fact["association_id"] = association_id
                    if mime_type:
                        fact["mime_type"] = mime_type
                measured_payload.append(fact)
            if omitted_sample_bytes:
                if row.get("content_omission_reason") != "sample_disclosure_restricted":
                    row["content_omission_reason"] = (
                        "sample_bytes_not_included_without_targeted_range"
                    )
                    row["content_request_hint"] = (
                        "Select a verified measurement by blob_id, kind, offset, and value; "
                        "its canonical length must match the sample bytes."
                    )

        finding_payload = [
            {
                "finding_id": str(item.id),
                "sha256": _advisor_source_sha256("finding", item),
                "kind": item.kind.value,
                "assessment": item.assessment.value,
                "line": item.statement,
                "observation_refs": [
                    str(ref) for ref in item.observation_refs if ref not in omitted_observation_ids
                ],
                "claim_refs": list(item.claim_refs),
                "limitations": list(item.limitations),
            }
            for item in finding_items
        ]
        return (
            tuple(observation_items),
            observation_payload,
            measured_payload,
            finding_payload,
            disclosure_omissions,
        )

    async def _sample_inventory(
        self,
        investigation_id: UUID,
        observations: tuple[EvidenceObservation, ...],
        envelope: InvestigationEnvelope | None,
        *,
        include_content: bool = False,
    ) -> list[dict[str, Any]]:
        timing = _CURRENT_ADVISOR_TIMING.get()
        started_at = time.perf_counter()
        if timing is not None:
            timing.mark("sample_selection")
        try:
            return await self._sample_inventory_from_context(
                investigation_id,
                observations,
                envelope,
                include_content=include_content,
            )
        finally:
            if timing is not None:
                timing.record_elapsed("sample_selection_ms", time.perf_counter() - started_at)

    async def _sample_inventory_from_context(
        self,
        investigation_id: UUID,
        observations: tuple[EvidenceObservation, ...],
        envelope: InvestigationEnvelope | None,
        *,
        include_content: bool = False,
    ) -> list[dict[str, Any]]:
        investigation = await self._get_investigation(investigation_id)
        if investigation is None:
            return []
        association_list = getattr(self._sample_associations, "list_for_investigation", None)
        sample_list = getattr(self._samples, "list_for_subject", None)
        if not callable(association_list) or not callable(sample_list):
            return []
        associations = await self._list_sample_associations(investigation_id)
        if not associations:
            return []
        samples = await self._list_subject_samples(investigation.subject_id)
        current = self._consultation_context(investigation_id)
        sample_index = await self._ensure_sample_reference_index() if current is not None else {}
        observation_positions = {item.id: index for index, item in enumerate(observations)}
        rows: list[dict[str, Any]] = []
        for association in associations:
            if current is not None:
                matching_samples = current.samples_by_hash.get(association.sample_sha256, ())
                sample = matching_samples[0] if matching_samples else None
            else:
                sample = next(
                    (
                        item
                        for item in samples
                        if getattr(item, "expected_hash", None) == association.sample_sha256
                        or getattr(item, "source_object_id", None) == association.sample_sha256
                    ),
                    None,
                )
            if sample is None:
                continue
            if _sample_disclosure_restriction_sources(
                sample,
                envelope,
                disclosure_profile=self._disclosure_policy.profile,
            ):
                continue
            if current is not None:
                associated_observations = sorted(
                    (
                        item
                        for item in sample_index.get(association.sample_sha256, ())
                        if item.id in observation_positions
                    ),
                    key=lambda item: observation_positions[item.id],
                )
            else:
                associated_observations = [
                    item
                    for item in observations
                    if await self._observation_references_sample(item, association.sample_sha256)
                ]
            # A sample's metadata and blob are consultation material only when
            # this selected evidence set actually references the association.
            if not associated_observations:
                continue
            blob_id = getattr(sample, "blob_id", None)
            sample_id = str(getattr(sample, "id", "unknown"))
            association_id = str(getattr(association, "id", "unknown"))
            evidence_ids = [str(item.id) for item in associated_observations]
            evidence_blob_ids = [str(item.blob_id) for item in associated_observations]
            evidence_sha256s = [item.sha256 for item in associated_observations]

            def append_unreadable(
                reason: str,
                *,
                descriptor: Any | None = None,
                sample_id: str = sample_id,
                association_id: str = association_id,
                sample_hash: str = association.sample_sha256,
                blob_id: object = blob_id,
                evidence_ids: list[str] = evidence_ids,
                evidence_blob_ids: list[str] = evidence_blob_ids,
                evidence_sha256s: list[str] = evidence_sha256s,
            ) -> None:
                rows.append(
                    {
                        "verified": False,
                        "sample_id": sample_id,
                        "association_id": association_id,
                        "sha256": sample_hash,
                        "blob_id": str(blob_id) if isinstance(blob_id, UUID) else "",
                        "blob_sha256": getattr(descriptor, "sha256", ""),
                        "evidence_ids": evidence_ids,
                        "evidence_blob_ids": evidence_blob_ids,
                        "evidence_sha256s": evidence_sha256s,
                        "content_status": reason,
                        "content_base64": "",
                        "content_omission_reason": "sample_content_unavailable",
                        "content_request_hint": (
                            "Restore the canonical sample blob before selecting a verified range."
                        ),
                    }
                )
                if current is not None:
                    self._remember_prompt_sample_source(
                        current,
                        sample_hash,
                        sample_id=sample_id,
                        association_id=association_id,
                    )

            if not isinstance(blob_id, UUID):
                append_unreadable("sample_blob_unavailable")
                continue
            blob = await self._get_blob_descriptor(blob_id)
            descriptor = getattr(blob, "descriptor", None)
            if descriptor is None:
                append_unreadable("sample_blob_unavailable")
                continue
            if descriptor.sha256 != association.sample_sha256:
                append_unreadable("sample_blob_hash_mismatch", descriptor=descriptor)
                continue
            raw_sample_observation = any(
                _is_downloaded_sample_bytes_observation(item)
                and item.sha256 == association.sample_sha256
                for item in associated_observations
            )
            allowed_buckets = (
                {"samples-quarantine"}
                if raw_sample_observation
                else {"samples-quarantine", "network-captures-quarantine"}
            )
            if descriptor.logical_bucket not in allowed_buckets:
                append_unreadable("sample_blob_wrong_bucket", descriptor=descriptor)
                continue
            if type(descriptor.size) is not int or descriptor.size < 0:
                append_unreadable("sample_blob_metadata_invalid", descriptor=descriptor)
                continue
            engines = sorted({_safe_text(item.source, 48) for item in associated_observations})
            sample_state = getattr(sample, "state", "unknown")
            sample_state = getattr(sample_state, "value", sample_state)
            sample_origin = getattr(sample, "origin_kind", getattr(sample, "origin", "unknown"))
            sample_origin = getattr(sample_origin, "value", sample_origin)
            blob_content: bytes | None = None
            content_status = "not_requested_for_consultation"
            if include_content:
                cached_sample = (
                    current.verified_sample_bytes.get(blob_id) if current is not None else None
                )
                if cached_sample is not None:
                    blob_content, content_status = cached_sample
                else:
                    content_status = "verified"
                    try:
                        blob_content = await self._read_consultation_blob(
                            blob_id, max_bytes=descriptor.size
                        )
                        if (
                            not isinstance(blob_content, bytes)
                            or len(blob_content) != descriptor.size
                            or hashlib.sha256(blob_content).hexdigest() != association.sample_sha256
                        ):
                            blob_content = None
                            content_status = "sample_content_hash_mismatch"
                    except Exception:
                        content_status = "sample_blob_unreadable"
                    if current is not None:
                        current.verified_sample_bytes[blob_id] = (blob_content, content_status)
            raw_mime_type = getattr(descriptor, "mime_type", "application/octet-stream")
            mime_type = (
                raw_mime_type.strip()
                if isinstance(raw_mime_type, str) and raw_mime_type.strip()
                else "application/octet-stream"
            )
            fragment = blob_content if blob_content is not None else b""
            omitted_range = ""
            content_omission_reason = (
                "whole_sample_not_needed_for_consultation"
                if not include_content
                else "whole_sample_not_included_by_advisor_dossier"
            )
            rows.append(
                {
                    "verified": True,
                    "sample_id": sample_id,
                    "association_id": association_id,
                    "sha256": association.sample_sha256,
                    "blob_id": str(blob_id),
                    "blob_sha256": descriptor.sha256,
                    "expected_hash": getattr(sample, "expected_hash", None),
                    "source_object_id": getattr(sample, "source_object_id", None),
                    "evidence_ids": evidence_ids,
                    "evidence_blob_ids": evidence_blob_ids,
                    "evidence_sha256s": evidence_sha256s,
                    "mime_type": mime_type,
                    "byte_length": descriptor.size,
                    "encoding": "base64",
                    "content_base64": (
                        base64.b64encode(fragment).decode("ascii")
                        if blob_content is not None
                        else ""
                    ),
                    "fragment_length": len(fragment),
                    "fragment_sha256": (
                        hashlib.sha256(fragment).hexdigest() if blob_content is not None else ""
                    ),
                    "omitted_range": omitted_range,
                    "content_omission_reason": content_omission_reason,
                    "content_request_hint": (
                        "Select a verified measurement by blob_id, kind, offset, and value; "
                        "its canonical length must match the sample bytes."
                    ),
                    "content_status": content_status,
                    "association_status": _safe_text(
                        getattr(
                            getattr(association, "qualification", "unknown"),
                            "value",
                            getattr(association, "qualification", "unknown"),
                        ),
                        32,
                    ),
                    "analysis_engines": engines,
                    "analysis_status_by_engine": [
                        {"engine": engine, "status": "evidence_recorded"} for engine in engines
                    ],
                    "related_sample_sha256": list(
                        getattr(association, "related_sample_sha256", ())
                    ),
                    "state": _safe_text(sample_state, 32),
                    "origin": _safe_text(sample_origin, 64),
                    "original_name": _safe_text(getattr(sample, "original_name", ""), 256),
                    "source_service": _safe_text(getattr(sample, "source_service", ""), 64),
                    "tlp": _safe_text(
                        getattr(
                            getattr(sample, "tlp", "unknown"),
                            "value",
                            getattr(sample, "tlp", "unknown"),
                        ),
                        16,
                    ),
                    "external_llm_allowed": bool(getattr(sample, "external_llm_allowed", True)),
                    "do_not_submit": bool(getattr(sample, "do_not_submit", False)),
                    "license_restricted": bool(
                        str(getattr(sample, "license_restriction", "") or "").strip()
                    ),
                }
            )
            if current is not None:
                self._remember_prompt_sample_source(
                    current,
                    association.sample_sha256,
                    sample_id=getattr(sample, "id", None),
                    association_id=getattr(association, "id", None),
                )
        return rows

    async def _verify_targeted_measurement_ranges(
        self,
        measurements: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Verify explicitly selected byte ranges against their canonical sample blobs."""
        verified_sample_ranges: dict[tuple[UUID, int, int], tuple[bytes | None, str]] = {}
        verified_intervals_by_blob: dict[UUID, list[tuple[int, int, int]]] = {}
        sample_sizes_by_blob: dict[UUID, int] = {}
        results: list[dict[str, Any]] = []
        for measurement in measurements:
            row = dict(measurement)
            row.pop("covers_whole_sample", None)
            reason = "sample_range_verification_failed"
            try:
                blob_id = UUID(str(row.get("blob_id")))
            except (TypeError, ValueError):
                row.update(
                    range_verified=False,
                    content_omission_reason="sample_range_blob_reference_invalid",
                )
                results.append(row)
                continue
            offset = row.get("offset")
            length = row.get("length")
            sample_sha256 = _safe_text(row.get("sample_sha256"), 64)
            fragment_bytes = _measurement_fragment_bytes(row)
            if type(length) is not int and fragment_bytes is not None:
                length = len(fragment_bytes)
                row["length"] = length
            descriptor_blob = await self._get_blob_descriptor(blob_id)
            descriptor = getattr(descriptor_blob, "descriptor", None)
            if (
                type(offset) is int
                and offset == 0
                and type(length) is int
                and length == 0
                and fragment_bytes == b""
                and re.fullmatch(r"[0-9a-f]{64}", sample_sha256)
                and descriptor is not None
                and descriptor.logical_bucket == "samples-quarantine"
                and descriptor.sha256 == sample_sha256
                and type(descriptor.size) is int
                and descriptor.size == 0
            ):
                row.update(range_verified=False, content_omission_reason="empty_blob_range")
                results.append(row)
                continue
            if (
                type(offset) is not int
                or offset < 0
                or type(length) is not int
                or length <= 0
                or fragment_bytes is None
                or len(fragment_bytes) != length
                or not re.fullmatch(r"[0-9a-f]{64}", sample_sha256)
                or descriptor is None
                or descriptor.logical_bucket != "samples-quarantine"
                or descriptor.sha256 != sample_sha256
                or type(descriptor.size) is not int
                or descriptor.size < offset + length
            ):
                row.update(range_verified=False, content_omission_reason=reason)
                results.append(row)
                continue
            range_key = (blob_id, offset, length)
            if range_key in verified_sample_ranges:
                fragment, status = verified_sample_ranges[range_key]
            else:
                try:
                    fragment = await self._read_verified_consultation_range(
                        blob_id,
                        offset=offset,
                        length=length,
                        source_size=descriptor.size,
                    )
                    status = (
                        "verified"
                        if isinstance(fragment, bytes) and len(fragment) == length
                        else "sample_content_hash_mismatch"
                    )
                    if status != "verified":
                        fragment = None
                except BlobIntegrityError:
                    fragment = None
                    status = "sample_content_hash_mismatch"
                except Exception:
                    fragment = None
                    status = "sample_blob_unreadable"
                verified_sample_ranges[range_key] = (fragment, status)
            fragment_sha256 = hashlib.sha256(fragment_bytes).hexdigest()
            declared_fragment = row.get("fragment_sha256")
            declared_fragment_sha256 = (
                _safe_text(declared_fragment, 64) if isinstance(declared_fragment, str) else ""
            )
            if (
                fragment is not None
                and fragment == fragment_bytes
                and (not declared_fragment_sha256 or declared_fragment_sha256 == fragment_sha256)
            ):
                row.update(
                    range_verified=True,
                    range_length=length,
                    byte_length=length,
                    fragment_sha256=fragment_sha256,
                )
                result_index = len(results)
                verified_intervals_by_blob.setdefault(blob_id, []).append(
                    (offset, offset + length, result_index)
                )
                sample_sizes_by_blob[blob_id] = descriptor.size
            else:
                row.update(
                    range_verified=False,
                    content_omission_reason=(
                        "sample_range_not_verified_against_canonical_blob"
                        if status == "verified"
                        else status
                    ),
                )
            results.append(row)

        for blob_id, intervals in verified_intervals_by_blob.items():
            sample_size = sample_sizes_by_blob[blob_id]
            covered_end = 0
            for start, end, _result_index in sorted(intervals):
                if start > covered_end:
                    break
                covered_end = max(covered_end, end)
                if covered_end >= sample_size:
                    for _start, _end, result_index in intervals:
                        results[result_index]["covers_whole_sample"] = True
                    break
        return results

    async def _verify_task_targeted_measurements(
        self,
        measurements: Sequence[Mapping[str, Any]],
        *,
        task: str,
        explicit_selection: bool,
    ) -> list[dict[str, Any]]:
        targeted: list[Mapping[str, Any]] = []
        targeted_positions: list[int] = []
        results: list[dict[str, Any]] = [dict(item) for item in measurements]
        for index, item in enumerate(measurements):
            row = dict(item)
            is_sample_range = bool(_safe_text(row.get("sample_sha256"), 64))
            selected = explicit_selection or _measurement_explicitly_targeted(row, task)
            if is_sample_range and not selected:
                row.update(
                    range_verified=False,
                    content_omission_reason=(
                        "sample_range_not_explicitly_selected_or_task_targeted"
                    ),
                )
                results[index] = row
            elif is_sample_range:
                targeted.append(row)
                targeted_positions.append(index)
        verified = await self._verify_targeted_measurement_ranges(targeted)
        for index, row in zip(targeted_positions, verified, strict=True):
            results[index] = row
        return results

    async def _documented_protocol_model_facts(
        self, observation: EvidenceObservation, summary: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Expose a persisted protocol model as facts that keep their evidence status.

        A model derived from code is ``documented_not_observed``: it supports an
        experimental, untested network draft, never a claim of observed traffic. Each fact
        carries the model's validation status so the consultation cannot present it as a
        capture measurement.
        """
        model_sha256 = summary.get("model_sha256")
        try:
            model_blob_id = UUID(str(summary.get("model_blob_id")))
        except ValueError:
            return []
        if not isinstance(model_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", model_sha256) is None:
            return []
        raw = await self._read_consultation_blob(
            model_blob_id,
            max_bytes=int(getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)),
        )
        if hashlib.sha256(raw).hexdigest() != model_sha256:
            return []
        model = json.loads(raw)
        if not isinstance(model, Mapping):
            return []
        status = str(model.get("validation_status", "unresolved"))
        facts: list[dict[str, Any]] = []

        def add(kind: str, item: object) -> None:
            if len(facts) >= _DOCUMENTED_PROTOCOL_FACT_LIMIT:
                return
            rendered = json.dumps(
                {"validation_status": status, "observed": status == "observed", "item": item},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            facts.append(
                {
                    "kind": f"documented_{kind}",
                    "value": rendered[:2_000],
                    "evidence_blob_id": str(observation.blob_id),
                }
            )

        add(
            "transport",
            {"protocol": model.get("protocol"), "transport": model.get("transport")},
        )
        for key in ("endpoints", "messages", "fields", "transitions", "characteristics"):
            values = model.get(key)
            for item in values if isinstance(values, (list, tuple)) else ():
                add(key, item)
        return facts

    async def _measured_protocol_facts(
        self, observation: EvidenceObservation
    ) -> list[dict[str, Any]]:
        if observation.object_type.casefold() not in {
            "network_capture",
            "pcap",
            "pcapng",
            "protocol_model",
            "network_protocol_model",
            "protocol_capture",
        }:
            return []
        current = self._consultation_context(observation.investigation_id)
        payload_key = (observation.blob_id, observation.sha256)
        payload = (
            current.observation_payloads.get(payload_key)
            if current is not None and payload_key in current.observation_payloads
            else None
        )
        if not isinstance(payload, Mapping):
            raw = await self._read_consultation_blob(
                observation.blob_id,
                max_bytes=int(getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)),
            )
            if hashlib.sha256(raw).hexdigest() != observation.sha256:
                return []
            payload = json.loads(raw)
        if not isinstance(payload, Mapping):
            return []
        if payload.get("schema") == "ProtocolModelV1":
            return await self._documented_protocol_model_facts(observation, payload)
        result = payload.get("result", payload)
        if not isinstance(result, Mapping):
            return []
        facts: list[dict[str, Any]] = []
        for key in ("capabilities", "dns", "http", "tls", "flows", "domains", "hosts"):
            value = result.get(key)
            if value in (None, (), [], {}):
                continue
            values = value if isinstance(value, (tuple, list)) else (value,)
            for measured in values:
                rendered = json.dumps(measured, ensure_ascii=False, sort_keys=True, default=str)
                facts.append(
                    {
                        "kind": key,
                        "value": rendered,
                        "evidence_blob_id": str(observation.blob_id),
                    }
                )
        return facts

    async def _candidate_rule_summary(self, observation: EvidenceObservation) -> dict[str, Any]:
        facts: dict[str, Any] = {
            "evidence_id": str(observation.id),
            "sha256": observation.sha256,
            "source": _safe_text(observation.source, 48),
            "status": "measured",
        }
        try:
            current = self._consultation_context(observation.investigation_id)
            payload_key = (observation.blob_id, observation.sha256)
            payload = (
                current.observation_payloads.get(payload_key)
                if current is not None and payload_key in current.observation_payloads
                else None
            )
            if not isinstance(payload, Mapping):
                raw = await self._read_consultation_blob(
                    observation.blob_id,
                    max_bytes=int(
                        getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)
                    ),
                )
                if hashlib.sha256(raw).hexdigest() != observation.sha256:
                    return facts
                payload = json.loads(raw)
            if isinstance(payload, Mapping):
                result = payload.get("result", payload)
                if isinstance(result, Mapping):
                    for field in (
                        "status",
                        "candidate_id",
                        "candidate_version",
                        "corpus_sha256",
                        "corpus_sha256s_by_role",
                        "false_positives",
                        "false_negatives",
                        "false_positives_added",
                        "false_positives_removed",
                        "fp",
                        "fn",
                    ):
                        if field not in result:
                            continue
                        value = result[field]
                        if field in {"corpus_sha256", "candidate_id"}:
                            facts[field] = _safe_text(str(value), 128)
                        elif field == "candidate_version" and type(value) is int:
                            facts[field] = value
                        elif field == "corpus_sha256s_by_role" and isinstance(value, Mapping):
                            facts[field] = {
                                _safe_text(str(role), 32): [
                                    digest
                                    for digest in hashes
                                    if isinstance(digest, str)
                                    and re.fullmatch(r"[0-9a-f]{64}", digest)
                                ]
                                for role, hashes in value.items()
                                if isinstance(hashes, (list, tuple))
                            }
                        elif field == "status" or isinstance(value, int | float):
                            facts[field] = _safe_text(str(value), 48)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            pass
        return facts

    @staticmethod
    def _latest_findings(findings: tuple[Any, ...]) -> tuple[Any, ...]:
        superseded = {item.supersedes for item in findings if getattr(item, "supersedes", None)}
        return tuple(item for item in findings if item.id not in superseded)

    @staticmethod
    def _select_discriminating_measurements(
        measurements: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        unique: dict[tuple[Any, ...], dict[str, Any]] = {}
        for item in measurements:
            value = str(item.get("value", "")).strip()
            identity = (item.get("blob_id"), item.get("kind"), item.get("offset"), value)
            unique.setdefault(identity, item)
        return list(unique.values())

    @classmethod
    def _advisory_measurement_selection(
        cls,
        verified: list[dict[str, Any]],
        candidates: object,
        *,
        content_patterns: Mapping[str, list[dict[str, Any]]] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Keep optional selection mistakes from blocking a Bridge conversation.

        Invalid, unverified candidates are never forwarded. Only independently
        verified catalogue measurements may replace them. This changes advice
        preparation, not the provenance rules of the YARA workbench.
        """
        if candidates is None:
            return cls._select_discriminating_measurements(verified), False
        try:
            return cls._select_verified_measurements(
                verified, candidates, content_patterns=content_patterns
            ), False
        except _AdvisorInputValidationError as exc:
            if exc.reason_code != "measurements_invalid":
                raise
            # Bad selectors use verified scope, as if the optional field were omitted.
            return cls._select_discriminating_measurements(verified), True

    @staticmethod
    def _select_verified_measurements(
        verified: list[dict[str, Any]],
        candidates: object,
        *,
        content_patterns: Mapping[str, list[dict[str, Any]]] | None = None,
    ) -> list[dict[str, Any]]:
        pattern_shape = {"content_pattern_id"}
        measurement_shape = {"blob_id", "kind", "offset", "value"}
        accepted_shapes = [
            {
                "name": "content_pattern",
                "keys": sorted(pattern_shape),
                "value_rule": "exactly 64 lowercase hexadecimal characters",
            },
            {
                "name": "measurement",
                "keys": sorted(measurement_shape),
                "value_rule": (
                    "blob_id and kind are strings, offset is a non-negative integer, "
                    "and value is a non-empty string"
                ),
            },
        ]

        def invalid_shape(index: int, candidate: object) -> dict[str, Any]:
            error: dict[str, Any] = {
                "index": index,
                "reason": "measurement_shape_invalid",
                "accepted_shapes": accepted_shapes,
            }
            if isinstance(candidate, Mapping):
                candidate_keys = {str(key) for key in candidate}
                error["shape_differences"] = [
                    {
                        "shape": name,
                        "missing_keys": sorted(expected_keys - candidate_keys),
                        "extra_keys": sorted(candidate_keys - expected_keys),
                    }
                    for name, expected_keys in (
                        ("content_pattern", pattern_shape),
                        ("measurement", measurement_shape),
                    )
                ]
            return error

        errors: list[dict[str, Any]] = []
        if not isinstance(candidates, (tuple, list)) or not candidates:
            raise _AdvisorInputValidationError(
                "measurements_invalid",
                measurement_errors=({"index": -1, "reason": "measurement_count_out_of_bounds"},),
            )
        by_identity = {
            (
                item["blob_id"],
                item["kind"],
                item["offset"],
                item["value"],
            ): item
            for item in verified
        }
        selected: list[dict[str, Any]] = []
        seen: set[tuple[object, ...]] = set()
        seen_patterns: set[str] = set()
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, Mapping):
                errors.append(invalid_shape(index, candidate))
                continue
            if set(candidate) == {"content_pattern_id"}:
                pattern_id = candidate.get("content_pattern_id")
                if (
                    not isinstance(pattern_id, str)
                    or re.fullmatch(r"[0-9a-f]{64}", pattern_id) is None
                ):
                    errors.append({"index": index, "reason": "content_pattern_id_invalid"})
                    continue
                if pattern_id in seen_patterns:
                    errors.append({"index": index, "reason": "measurement_duplicate"})
                    continue
                seen_patterns.add(pattern_id)
                pattern_rows = (content_patterns or {}).get(pattern_id)
                if not pattern_rows:
                    errors.append({"index": index, "reason": "content_pattern_not_verified"})
                    continue
                selected.extend(pattern_rows)
                continue
            if set(candidate) != measurement_shape:
                errors.append(invalid_shape(index, candidate))
                continue
            blob_id = candidate["blob_id"]
            kind = candidate["kind"]
            offset = candidate["offset"]
            value = candidate["value"]
            if (
                not isinstance(blob_id, str)
                or not isinstance(kind, str)
                or type(offset) is not int
                or offset < 0
                or not isinstance(value, str)
                or not value.strip()
            ):
                errors.append({"index": index, "reason": "measurement_value_invalid"})
                continue
            identity = (blob_id, kind, offset, value)
            if identity in seen:
                errors.append({"index": index, "reason": "measurement_duplicate"})
                continue
            seen.add(identity)
            match = by_identity.get(identity)
            if match is None:
                errors.append({"index": index, "reason": "measurement_not_verified"})
                continue
            selected.append(match)
        if errors:
            raise _AdvisorInputValidationError(
                "measurements_invalid", measurement_errors=tuple(errors)
            )
        if not selected:
            raise _AdvisorInputValidationError(
                "measurements_invalid",
                measurement_errors=({"index": -1, "reason": "no_measurements_selected"},),
            )
        return selected

    async def _measurement_rows(self, observation: EvidenceObservation) -> list[dict[str, Any]]:
        timing = _CURRENT_ADVISOR_TIMING.get()
        started_at = time.perf_counter()
        if timing is not None:
            timing.mark("measurement_extraction")
        try:
            return await self._extract_measurement_rows(observation)
        finally:
            if timing is not None:
                timing.record_elapsed("measurement_extraction_ms", time.perf_counter() - started_at)

    async def _extract_measurement_rows(
        self, observation: EvidenceObservation
    ) -> list[dict[str, Any]]:
        current = self._consultation_context(observation.investigation_id)
        if current is not None and observation.id in current.measurement_rows_by_observation:
            return [dict(item) for item in current.measurement_rows_by_observation[observation.id]]
        payload = await self._measurement_payload(observation)
        if payload is None:
            return []
        typed = _typed_measurements(observation, payload)
        if typed:
            rows = [
                self._advisor_measurement_row(
                    measurement,
                    blob_id=None,
                    fragment_bytes=raw_value,
                    evidence_id=str(observation.id),
                    evidence_sha256=observation.sha256,
                    extractor_version=observation.source_version,
                )
                for measurement, raw_value in typed
            ]
        else:
            rows = self._legacy_measurement_rows(payload)
        if current is not None:
            current.measurement_rows_by_observation[observation.id] = tuple(
                dict(item) for item in rows
            )
        return rows

    async def _observation_content_excerpts(
        self, observation: EvidenceObservation
    ) -> list[dict[str, str]]:
        """Read only integrity-verified JSON evidence and retain its content facts."""
        excerpts, _read_verified, _failure_reason = await self._observation_content_projection(
            observation
        )
        return excerpts

    async def _observation_content_projection(
        self, observation: EvidenceObservation, *, include_unclassified: bool = False
    ) -> tuple[list[dict[str, str]], bool, str | None]:
        """Return extracted facts and whether the canonical blob read verified."""
        failure_reasons: list[str] = []
        try:
            payload = await self._measurement_payload(observation, failure_reasons=failure_reasons)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            payload = None
            failure_reasons.append(
                "Canonical observation blob is unreadable or is not valid JSON; restore or "
                "repair the canonical blob before retrying."
            )
        if payload is None:
            return (
                [],
                False,
                failure_reasons[0]
                if failure_reasons
                else "Canonical observation blob is unreadable; restore or repair the canonical "
                "blob before retrying.",
            )
        return (
            extract_content_excerpts(payload, include_unclassified=include_unclassified),
            True,
            None,
        )

    async def _measurement_payload(
        self,
        observation: EvidenceObservation,
        *,
        failure_reasons: list[str] | None = None,
    ) -> Mapping[str, Any] | None:
        payload = await self._load_hash_verified_observation_payload(
            observation, failure_reasons=failure_reasons
        )
        if not isinstance(payload, Mapping):
            return None
        if payload.get("schema") == "investigation-tool-observation.v1":
            payload = payload.get("result")
        return payload if isinstance(payload, Mapping) else None

    async def _load_hash_verified_observation_payload(
        self,
        observation: EvidenceObservation,
        *,
        failure_reasons: list[str] | None = None,
    ) -> Any | None:
        def failed(reason: str) -> None:
            if failure_reasons is not None and not failure_reasons:
                failure_reasons.append(reason)

        current = self._consultation_context(observation.investigation_id)
        payload_key = (observation.blob_id, observation.sha256)
        is_bridge_vt_file_report = (
            observation.source == VIRUSTOTAL_OBSERVATION_SOURCE
            and observation.object_type == "file"
            and observation.kind is EvidenceKind.VT_FILE_REPORT
        )
        if current is not None and payload_key in current.observation_payloads:
            reason = current.observation_payload_failures.get(payload_key)
            if reason is not None:
                failed(reason)
            return current.observation_payloads[payload_key]
        if current is not None and is_bridge_vt_file_report:
            current.bridge_vt_file_report_hashes[observation.id] = None
        try:
            blob = await self._get_blob_descriptor(observation.blob_id)
        except Exception:
            blob = None
            failed(
                "Canonical observation blob is unreadable because its blob descriptor could not "
                "be read; restore or repair the canonical blob before retrying."
            )
        descriptor = getattr(blob, "descriptor", None)
        size = getattr(descriptor, "size", None)
        payload: Any | None = None
        failure_reason: str | None = None
        if descriptor is None:
            failure_reason = (
                "Canonical observation blob is unreadable because its blob descriptor is "
                "unavailable; restore or repair the canonical blob before retrying."
            )
        elif is_bridge_vt_file_report and getattr(descriptor, "logical_bucket", None) not in {
            "evidence",
            "investigation-evidence",
        }:
            failure_reason = (
                "Canonical VirusTotal file report is not archived in an evidence bucket; "
                "restore it to canonical evidence storage before retrying."
            )
        elif getattr(descriptor, "sha256", None) != observation.sha256:
            failure_reason = (
                "Canonical observation SHA-256 mismatch: blob metadata does not match the cited "
                "observation; restore the canonical blob or repair the observation reference."
            )
        elif type(size) is not int or size < 0:
            failure_reason = (
                "Canonical observation blob is unreadable because its size metadata is invalid; "
                "restore or repair the canonical blob before retrying."
            )
        else:
            try:
                raw = await self._read_consultation_blob(observation.blob_id, max_bytes=size)
                if len(raw) != size:
                    failure_reason = (
                        "Canonical observation blob is unreadable because its stored size does not "
                        "match the verified descriptor; restore or repair the canonical blob."
                    )
                elif hashlib.sha256(raw).hexdigest() != observation.sha256:
                    failure_reason = (
                        "Canonical observation SHA-256 mismatch: blob bytes do not match the cited "
                        "observation; restore the canonical blob or repair the observation "
                        "reference."
                    )
                else:
                    if current is not None and is_bridge_vt_file_report:
                        current.bridge_vt_file_report_hashes[observation.id] = (
                            resolve_bridge_vt_file_report_hashes(
                                family="advisor.consult",
                                source=observation.source,
                                object_type=observation.object_type,
                                observation_kind=observation.kind.value,
                                object_id=observation.object_id,
                                report_content=raw,
                            )
                        )
                    payload = json.loads(raw)
            except Exception:
                failure_reason = (
                    "Canonical observation blob is unreadable; restore or repair the canonical "
                    "blob before retrying."
                )
        if failure_reason is not None:
            failed(failure_reason)
        if current is not None:
            current.observation_payloads[payload_key] = payload
            if failure_reason is not None:
                current.observation_payload_failures[payload_key] = failure_reason
            current.counters["observation_payload_reads"] += int(
                payload is not None or failure_reason is not None
            )
        return payload

    @staticmethod
    def _advisor_measurement_row(
        measurement: ContentPatternMeasurement,
        *,
        blob_id: UUID | None,
        association_id: str | None = None,
        mime_type: str | None = None,
        fragment_bytes: bytes | None = None,
        evidence_id: str,
        evidence_sha256: str,
        extractor_version: str,
    ) -> dict[str, Any]:
        if fragment_bytes is None:
            encoding = measurement.encoding.casefold().replace("-", "")
            try:
                if encoding in {"ascii", "utf8"}:
                    fragment_bytes = measurement.bridge_value.encode(
                        "ascii" if encoding == "ascii" else "utf-8"
                    )
                elif encoding == "utf16le":
                    fragment_bytes = measurement.bridge_value.encode("utf-16le")
                elif encoding == "raw":
                    fragment_bytes = bytes.fromhex(measurement.bridge_value)
                elif encoding == "base64":
                    fragment_bytes = base64.b64decode(measurement.bridge_value, validate=True)
            except (UnicodeEncodeError, ValueError, binascii.Error):
                fragment_bytes = None
        return {
            **({"blob_id": str(blob_id)} if blob_id is not None else {}),
            **({"association_id": association_id} if association_id else {}),
            **({"mime_type": mime_type} if mime_type else {}),
            "kind": measurement.bridge_kind,
            "value": measurement.bridge_value,
            "offset": measurement.offset,
            "length": measurement.length,
            "byte_length": len(fragment_bytes)
            if fragment_bytes is not None
            else measurement.length,
            "encoding": measurement.encoding,
            **(
                {"fragment_sha256": hashlib.sha256(fragment_bytes).hexdigest()}
                if fragment_bytes is not None
                else {}
            ),
            "source_file": measurement.source_file,
            "sample_sha256": measurement.sample_sha256,
            "evidence_id": evidence_id,
            "evidence_sha256": evidence_sha256,
            "extractor_version": _safe_text(extractor_version, 96),
        }

    @staticmethod
    def _legacy_measurement_rows(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        if payload.get("schema") not in {
            "sample-obfuscated-strings.v1",
            "investigation-tool-observation.v1",
        }:
            return []
        sample_sha256 = payload.get("sample_sha256")
        if not isinstance(sample_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sample_sha256):
            return []
        rows: list[dict[str, Any]] = []
        for source_key, target_key in (
            ("strings", "string"),
            ("literals", "string"),
            ("imports", "import"),
            ("functions", "function"),
            ("methods", "function"),
            ("hex", "hex"),
            ("hex_bytes", "hex"),
            ("wide", "wide"),
            ("wide_strings", "wide"),
            ("base64", "base64"),
            ("base64_bytes", "base64"),
        ):
            values = payload.get(source_key, ())
            if not isinstance(values, (tuple, list)):
                continue
            for item in values:
                if not isinstance(item, Mapping):
                    continue
                offset = item.get("offset")
                if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                    continue
                label = item.get("value", item.get("name"))
                if not isinstance(label, str) or not label.strip():
                    continue
                if target_key == "hex" and not _valid_hex_measurement(label):
                    continue
                fragment_bytes: bytes | None = None
                try:
                    if target_key == "hex":
                        fragment_bytes = bytes.fromhex(re.sub(r"\s+", "", label))
                    elif target_key == "base64":
                        fragment_bytes = base64.b64decode(re.sub(r"\s+", "", label), validate=True)
                except (ValueError, binascii.Error):
                    fragment_bytes = None
                rows.append(
                    {
                        "kind": target_key,
                        "value": label,
                        "offset": offset,
                        "sample_sha256": sample_sha256,
                        "length": None,
                        "encoding": "legacy_typed",
                        **(
                            {
                                "byte_length": len(fragment_bytes),
                                "fragment_sha256": hashlib.sha256(fragment_bytes).hexdigest(),
                            }
                            if fragment_bytes is not None
                            else {}
                        ),
                        "source_file": "sample_observation",
                    }
                )
        return rows

    async def _filter_uncitable_vt_file_observations(
        self, evidence: tuple[EvidenceObservation, ...]
    ) -> tuple[tuple[EvidenceObservation, ...], tuple[dict[str, Any], ...]]:
        """Drop VT file references unless their canonical report can ground Bridge."""
        kept: list[EvidenceObservation] = []
        omissions: list[dict[str, Any]] = []
        current = self._consultation_context()
        for item in evidence:
            if item.source != VIRUSTOTAL_OBSERVATION_SOURCE or item.object_type != "file":
                kept.append(item)
                continue

            cause: str | None = None
            if item.kind is not EvidenceKind.VT_FILE_REPORT:
                cause = "observation_kind_not_vt_file_report"
            elif current is None:
                cause = "verified_consultation_context_unavailable"
            else:
                payload_key = (item.blob_id, item.sha256)
                if item.id not in current.bridge_vt_file_report_hashes:
                    # This reader enforces the canonical evidence bucket before it
                    # delegates to the SHA-verified payload loader. That loader caches
                    # both the parsed payload and the raw bytes used by the VT resolver.
                    try:
                        await self._load_observation_json_payload(item)
                    except Exception:
                        # A VT report is optional context. If its descriptor or store
                        # lookup fails, keep the consultation usable and omit this ref.
                        current.bridge_vt_file_report_hashes[item.id] = None
                        cause = "vt_report_archive_lookup_unavailable"
                payload = current.observation_payloads.get(payload_key)
                if cause is None and _vt_file_report_has_unconfirmed_marker(payload):
                    cause = "external_effect_unconfirmed_or_needs_review"
                elif cause is None and current.bridge_vt_file_report_hashes.get(item.id) is None:
                    cause = "vt_report_not_archived_or_identity_unverifiable"

            if cause is None:
                kept.append(item)
                continue

            observation_id = str(item.id)
            omissions.append(
                {
                    "kind": "observation",
                    "id": observation_id,
                    "sha256": item.sha256,
                    "source_ref": {
                        "kind": "observation",
                        "id": observation_id,
                        "sha256": item.sha256,
                    },
                    "reason": "vt_report_not_archived_or_unverifiable",
                    "cause": cause,
                    "resource": "vt.file_report",
                    "citation_hint": "Citer le SHA-256 du rapport VT archivé et vérifié.",
                    "next_action": (
                        "Relancer vt.file_report pour archiver un rapport vérifiable, puis citer "
                        "le SHA-256 de ce rapport."
                    ),
                    "policy_omission": False,
                }
            )
        return tuple(kept), tuple(omissions)

    async def _split_unassociated_hash_observations(
        self,
        investigation_id: UUID,
        evidence: tuple[EvidenceObservation, ...],
        protected_refs: set[UUID],
    ) -> tuple[tuple[EvidenceObservation, ...], tuple[EvidenceObservation, ...]]:
        """Separate file-hash observations whose sample is not associated with this investigation.

        Provider search results leave such observations behind. The external-effect
        coordinator refuses a model submission that cites them, so an automatic dossier
        omits them (recorded in the manifest, like the editorial path). An observation the
        operator cited explicitly stays, which keeps the coordinator's decision visible.
        """
        association_list = getattr(self._sample_associations, "list_for_investigation", None)
        if not callable(association_list):
            return evidence, ()
        associated = {
            association.sample_sha256
            for association in await self._list_sample_associations(investigation_id)
        }
        kept: list[EvidenceObservation] = []
        omitted: list[EvidenceObservation] = []
        for item in evidence:
            object_hash = item.object_id.casefold()
            if (
                item.id not in protected_refs
                and item.object_type.casefold() in _SAMPLE_HASH_OBJECT_TYPES
                and re.fullmatch(r"[0-9a-f]{64}", object_hash) is not None
                and object_hash not in associated
            ):
                omitted.append(item)
            else:
                kept.append(item)
        return tuple(kept), tuple(omitted)

    async def _restricted_sample_hashes(
        self,
        investigation_id: UUID,
        subject_id: UUID,
        envelope: InvestigationEnvelope | None,
    ) -> set[str]:
        """Return hashes with explicit restrictions for included sample material.

        D7 treats any non-empty sample ``license_restriction`` as an explicit
        owner/source restriction on disclosing that sample's content or
        metadata. Callers veto only when the selected evidence references the
        hash and the consultation would include it; unrelated samples in the
        same investigation do not block the consultation.
        """
        sample_list = getattr(self._samples, "list_for_subject", None)
        if not callable(sample_list):
            association_list = getattr(self._sample_associations, "list_for_investigation", None)
            if not callable(association_list):
                raise RestrictedSampleInventoryUnavailable("reader_failed")
            try:
                associations = await self._list_sample_associations(investigation_id)
            except Exception as exc:
                raise RestrictedSampleInventoryUnavailable("reader_failed") from exc
            if associations:
                raise RestrictedSampleInventoryUnavailable("reader_failed")
            return set()
        try:
            associations = await self._list_sample_associations(investigation_id)
            associated_hashes = {association.sample_sha256 for association in associations}
            observations = await self._list_observations(investigation_id)
            samples = await self._list_subject_samples(subject_id)
        except Exception as exc:
            raise RestrictedSampleInventoryUnavailable("reader_failed") from exc
        restricted: set[str] = set()
        for sample in samples:
            sample_hashes = {
                value
                for value in (
                    getattr(sample, "expected_hash", None),
                    getattr(sample, "source_object_id", None),
                )
                if isinstance(value, str) and value
            }
            matched_hashes = sample_hashes.intersection(associated_hashes)
            if not matched_hashes:
                for sample_hash in sample_hashes:
                    for observation in observations:
                        if await self._observation_references_sample(observation, sample_hash):
                            matched_hashes.add(sample_hash)
                            break
            if not matched_hashes:
                continue
            if not _sample_disclosure_restriction_sources(
                sample,
                envelope,
                disclosure_profile=self._disclosure_policy.profile,
            ):
                continue
            restricted.update(matched_hashes)
        return restricted

    async def _restricted_sample_prompt_identifiers(
        self,
        investigation_id: UUID,
        subject_id: UUID,
        envelope: InvestigationEnvelope | None,
        restricted_hashes: set[str],
    ) -> tuple[str, ...]:
        """Build the prompt gate aliases from restricted and unresolved associations."""
        if self._disclosure_policy.ignores_restriction_labels("advisor.consult"):
            return ()
        try:
            associations = await self._list_sample_associations(investigation_id)
            samples = await self._list_subject_samples(subject_id)
            observations = await self._list_observations(investigation_id)
        except Exception as exc:
            raise RestrictedSampleInventoryUnavailable("reader_failed") from exc
        aliases_by_hash: dict[str, list[str]] = {}
        related_hashes_by_hash: dict[str, list[str]] = {}
        for association in associations:
            sample_hash = getattr(association, "sample_sha256", None)
            if isinstance(sample_hash, str):
                aliases_by_hash.setdefault(sample_hash, []).append(
                    str(getattr(association, "id", ""))
                )
                related = getattr(association, "related_sample_sha256", ())
                if isinstance(related, str):
                    related = (related,)
                if isinstance(related, Sequence):
                    related_hashes_by_hash.setdefault(sample_hash, []).extend(
                        item for item in related if isinstance(item, str)
                    )

        rows: list[dict[str, Any]] = []
        known_sample_hashes: set[str] = set()
        for sample in samples:
            sample_hashes = {
                value
                for value in (
                    getattr(sample, "expected_hash", None),
                    getattr(sample, "source_object_id", None),
                )
                if isinstance(value, str) and value
            }
            matched_hashes = sample_hashes.intersection(aliases_by_hash)
            if not matched_hashes:
                continue
            known_sample_hashes.update(matched_hashes)
            restrictions = _sample_disclosure_restriction_sources(
                sample,
                envelope,
                disclosure_profile=self._disclosure_policy.profile,
            )
            sample_tlp = getattr(sample, "tlp", None)
            external_llm_allowed = getattr(sample, "external_llm_allowed", None)
            license_restriction = getattr(sample, "license_restriction", None)
            policy_fields_available = (
                sample_tlp is not None
                and isinstance(external_llm_allowed, bool)
                and hasattr(sample, "license_restriction")
            )
            if "tlp_unrecognized" in restrictions and policy_fields_available:
                raise RestrictedSampleInventoryUnavailable("unknown_tlp")
            if (
                not restrictions
                and not matched_hashes.intersection(restricted_hashes)
                and policy_fields_available
            ):
                continue
            row: dict[str, Any] = {
                "id": str(getattr(sample, "id", "")),
                "sample_id": str(getattr(sample, "id", "")),
                "aliases": [
                    alias
                    for sample_hash in matched_hashes
                    for alias in aliases_by_hash.get(sample_hash, ())
                ],
                "related_sample_sha256": [
                    related_hash
                    for sample_hash in matched_hashes
                    for related_hash in related_hashes_by_hash.get(sample_hash, ())
                ],
                "expected_hash": getattr(sample, "expected_hash", None),
                "source_object_id": getattr(sample, "source_object_id", None),
                "original_name": getattr(sample, "original_name", None),
                "filename": getattr(sample, "filename", None),
                "archive_member_names": getattr(sample, "archive_member_names", None),
                "tlp": sample_tlp,
                "approved_tlp": getattr(getattr(envelope, "disclosure", None), "tlp", None),
                "external_llm_allowed": external_llm_allowed,
                "license_restriction": license_restriction,
                "policy_available": policy_fields_available,
                "context_available": policy_fields_available,
            }
            for hash_name in (
                "md5",
                "sha1",
                "sha256",
                "sample_md5",
                "sample_sha1",
                "sample_sha256",
                "expected_hash",
                "source_object_id",
            ):
                hash_value = getattr(sample, hash_name, None)
                if isinstance(hash_value, str) and hash_value:
                    row[hash_name] = hash_value
            for sample_hash in matched_hashes:
                if len(sample_hash) == 32:
                    row.setdefault("md5", sample_hash)
                elif len(sample_hash) == 40:
                    row.setdefault("sha1", sample_hash)
                elif len(sample_hash) == 64:
                    row.setdefault("sha256", sample_hash)
            canonical_hashes = getattr(sample, "hashes", None)
            if isinstance(canonical_hashes, Mapping):
                row["hashes"] = dict(canonical_hashes)
            strings: list[str] = []
            for observation in observations:
                object_type = str(getattr(observation, "object_type", "")).casefold()
                if object_type not in {"sample_strings", "sample_string", "strings"}:
                    continue
                is_linked = False
                for sample_hash in matched_hashes:
                    if await self._observation_references_sample(observation, sample_hash):
                        is_linked = True
                        break
                if not is_linked:
                    continue
                try:
                    payload = await self._load_observation_json_payload(observation)
                except Exception as exc:
                    raise RestrictedSampleInventoryUnavailable("reader_failed") from exc
                if payload is None:
                    raise RestrictedSampleInventoryUnavailable("reader_failed")
                strings.extend(_stored_sample_string_evidence(payload))
            if strings:
                row["strings"] = strings
            rows.append(row)

        # A dangling association has no policy row to validate, so treat its
        # identity and hash as unverified aliases until the canonical record is repaired.
        for association in associations:
            sample_hash = getattr(association, "sample_sha256", None)
            if not isinstance(sample_hash, str) or sample_hash in known_sample_hashes:
                continue
            rows.append(
                {
                    "restricted": True,
                    "context_available": False,
                    "policy_available": False,
                    "sha256": sample_hash,
                    "association_id": str(getattr(association, "id", "")),
                }
            )
        return restricted_sample_identifiers(rows)

    async def _restricted_sample_association_trace(
        self,
        investigation_id: UUID,
        restricted_hashes: set[str],
        observations: tuple[EvidenceObservation, ...],
        *,
        envelope: InvestigationEnvelope | None,
        finding_observation_refs: Mapping[UUID, tuple[UUID, ...]] | None = None,
    ) -> list[dict[str, object]]:
        """Describe the linked sample associations behind a disclosure refusal.

        The trace names association IDs and sample hashes, never the restriction
        text. ``linked_finding_refs`` records the finding path that pulled a
        restricted observation into the consultation; a row is emitted only for
        a hash actually referenced by one of the refused observations.
        """
        if not restricted_hashes or not observations:
            return []
        investigation = await self._get_investigation(investigation_id)
        if investigation is None:
            return []
        association_list = getattr(self._sample_associations, "list_for_investigation", None)
        sample_list = getattr(self._samples, "list_for_subject", None)
        if not callable(association_list):
            raise RestrictedSampleInventoryUnavailable("reader_failed")
        associations = await self._list_sample_associations(investigation_id)
        if not callable(sample_list):
            if associations:
                raise RestrictedSampleInventoryUnavailable("reader_failed")
            return []
        samples = await self._list_subject_samples(investigation.subject_id)
        rows: list[dict[str, object]] = []
        for sample_hash in sorted(restricted_hashes):
            linked_items: list[UUID] = []
            for item in observations:
                if await self._observation_references_sample(item, sample_hash):
                    linked_items.append(item.id)
            linked_observations = tuple(linked_items)
            if not linked_observations:
                continue
            linked_findings = tuple(
                sorted(
                    str(finding_id)
                    for finding_id, observation_refs in (finding_observation_refs or {}).items()
                    if set(observation_refs).intersection(linked_observations)
                )
            )
            matching_samples = tuple(
                item
                for item in samples
                if getattr(item, "expected_hash", None) == sample_hash
                or getattr(item, "source_object_id", None) == sample_hash
            )
            restriction_sources = sorted(
                {
                    source
                    for item in matching_samples
                    for source in _sample_disclosure_restriction_sources(
                        item,
                        envelope,
                        disclosure_profile=self._disclosure_policy.profile,
                    )
                }
            )
            matching_associations = tuple(
                association
                for association in associations
                if getattr(association, "sample_sha256", None) == sample_hash
            )
            association_ids: tuple[object, ...] = (
                tuple(getattr(association, "id", None) for association in matching_associations)
                if matching_associations
                else (None,)
            )
            for association_id in association_ids:
                row: dict[str, object] = {
                    "association_id": (str(association_id) if association_id is not None else None),
                    "sample_sha256": sample_hash,
                    "restriction_sources": restriction_sources,
                    "linked_observation_refs": [str(item) for item in linked_observations],
                }
                if linked_findings:
                    row["linked_finding_refs"] = list(linked_findings)
                rows.append(row)
        return rows

    async def _observation_references_sample(
        self, observation: EvidenceObservation, sample_hash: str
    ) -> bool:
        """Match direct object IDs or a verified nested sample_sha256 field."""
        if (
            _is_downloaded_sample_bytes_observation(observation)
            and observation.sha256 == sample_hash
        ):
            return True
        if _object_id_references_sample(observation.object_id, {sample_hash}):
            return True
        if not re.fullmatch(r"[0-9a-f]{64}", sample_hash):
            return False
        current = self._consultation_context(observation.investigation_id)
        if current is not None:
            indexed = await self._ensure_sample_reference_index()
            return any(item.id == observation.id for item in indexed.get(sample_hash, ()))
        # Observation blobs are immutable and content-addressed (sha256), so both the parsed
        # payload and the per-sample answer can be memoized; recomputing them read and parsed
        # every blob once per (observation, sample) pair and stalled large consultations.
        answer_key = (observation.id, observation.sha256, sample_hash)
        cached_answer = self._reference_answers.get(answer_key)
        if cached_answer is not None:
            return cached_answer
        payload_key = (observation.blob_id, observation.sha256)
        if payload_key in self._reference_payloads:
            payload = self._reference_payloads[payload_key]
        else:
            payload = await self._load_observation_json_payload(observation)
            if len(self._reference_payloads) >= _REFERENCE_PAYLOAD_CACHE_ENTRIES:
                self._reference_payloads.pop(next(iter(self._reference_payloads)))
            self._reference_payloads[payload_key] = payload
        answer = payload is not None and _payload_references_sample_hash(payload, sample_hash)
        if len(self._reference_answers) >= _REFERENCE_ANSWER_CACHE_ENTRIES:
            self._reference_answers.clear()
        self._reference_answers[answer_key] = answer
        return answer

    async def _observation_referenced_sample_hashes(
        self, observation: EvidenceObservation
    ) -> set[str]:
        object_type = observation.object_type.casefold()
        if object_type not in {"sample", "file", "sample_observation", "sha256"}:
            return set()
        object_hash = observation.object_id.casefold()
        if re.fullmatch(r"[0-9a-f]{64}", object_hash) is None:
            return set()
        return {object_hash}

    async def _load_observation_json_payload(self, observation: EvidenceObservation) -> Any | None:
        blob = await self._get_blob_descriptor(observation.blob_id)
        descriptor = getattr(blob, "descriptor", None)
        if (
            descriptor is None
            or descriptor.logical_bucket not in {"evidence", "investigation-evidence"}
            or descriptor.sha256 != observation.sha256
            or type(descriptor.size) is not int
            or descriptor.size < 0
        ):
            return None
        return await self._load_hash_verified_observation_payload(observation)

    async def _sample_blob_for_hash(
        self,
        investigation_id: UUID,
        object_id: str,
        measured_hash: object,
        envelope: InvestigationEnvelope | None,
    ) -> tuple[UUID, str, str, str] | None:
        investigation = await self._get_investigation(investigation_id)
        if investigation is None or not isinstance(measured_hash, str):
            return None
        association_list = getattr(self._sample_associations, "list_for_investigation", None)
        sample_list = getattr(self._samples, "list_for_subject", None)
        if not callable(association_list) or not callable(sample_list):
            return None
        current = self._consultation_context(investigation_id)
        if current is not None and measured_hash in current.sample_blob_metadata:
            return current.sample_blob_metadata[measured_hash]
        associations = await self._list_sample_associations(investigation_id)
        association = next(
            (item for item in associations if item.sample_sha256 == measured_hash), None
        )
        if association is None:
            if current is not None:
                current.sample_blob_metadata[measured_hash] = None
            return None
        samples = await self._list_subject_samples(investigation.subject_id)
        candidates = (
            current.samples_by_hash.get(measured_hash, ()) if current is not None else samples
        )
        for sample in candidates:
            if sample.expected_hash != measured_hash and sample.source_object_id != measured_hash:
                continue
            if not _sample_state_allows_advisor_disclosure(sample):
                continue
            if _sample_disclosure_restriction_sources(
                sample,
                envelope,
                disclosure_profile=self._disclosure_policy.profile,
            ):
                if current is not None:
                    current.restricted_sample_hashes.add(measured_hash)
                    current.sample_blob_metadata[measured_hash] = None
                # A sample-level restriction binds this measurement even when
                # the case envelope itself permits external disclosure.
                continue
            blob = await self._get_blob_descriptor(sample.blob_id)
            if (
                blob is None
                or blob.descriptor.sha256 != measured_hash
                or blob.descriptor.logical_bucket != "samples-quarantine"
            ):
                continue
            mime_type = getattr(blob.descriptor, "mime_type", "application/octet-stream")
            mime_type = (
                mime_type.strip()
                if isinstance(mime_type, str) and mime_type.strip()
                else "application/octet-stream"
            )
            association_id = getattr(association, "id", None)
            value = (
                sample.blob_id,
                measured_hash,
                str(association_id) if association_id is not None else "",
                mime_type,
            )
            if current is not None:
                current.sample_blob_metadata[measured_hash] = value
                self._remember_prompt_sample_source(
                    current,
                    measured_hash,
                    sample_id=getattr(sample, "id", None),
                    association_id=association_id,
                )
            return value
        if current is not None:
            current.sample_blob_metadata[measured_hash] = None
        return None

    def _record_prompt_sample_hashes(
        self,
        investigation_id: UUID,
        prompt: str,
        prompt_data: Mapping[str, Any],
    ) -> None:
        current = self._consultation_context(investigation_id)
        if current is None:
            return
        prompt_folded = prompt.casefold()
        candidate_hashes = set(current.associations_by_hash).intersection(
            current.samples_by_hash
        ) | {
            sample_hash
            for sample_hash, metadata in current.sample_blob_metadata.items()
            if metadata is not None
        }
        current.prompt_sample_hashes.update(
            sample_hash
            for sample_hash in candidate_hashes
            if re.fullmatch(r"(?i)[0-9a-f]{64}", sample_hash)
            and sample_hash.casefold() in prompt_folded
        )

        def include_serialized_sample_bytes(value: object) -> None:
            if isinstance(value, Mapping):
                sample_hash = value.get("sample_sha256")
                if value.get("verified") is True:
                    sample_hash = value.get("sha256")
                encoded_content = value.get("content_base64")
                if (
                    isinstance(sample_hash, str)
                    and re.fullmatch(r"(?i)[0-9a-f]{64}", sample_hash)
                    and isinstance(encoded_content, str)
                    and encoded_content
                    and encoded_content in prompt
                ):
                    current.prompt_sample_hashes.add(sample_hash.casefold())
                for item in value.values():
                    include_serialized_sample_bytes(item)
            elif isinstance(value, (tuple, list)):
                for item in value:
                    include_serialized_sample_bytes(item)

        include_serialized_sample_bytes(prompt_data)

    @staticmethod
    def _remember_prompt_sample_source(
        context: _AdvisorConsultationContext,
        sample_hash: str,
        *,
        sample_id: object = None,
        association_id: object = None,
    ) -> None:
        if sample_id is not None and str(sample_id) not in {"", "unknown"}:
            context.prompt_sample_record_ids_by_hash.setdefault(sample_hash, set()).add(
                str(sample_id)
            )
        if association_id is not None and str(association_id) not in {"", "unknown"}:
            context.prompt_sample_association_ids_by_hash.setdefault(sample_hash, set()).add(
                str(association_id)
            )

    async def _revalidate_prompt_sample_policy(
        self,
        context: ToolExecutionContext,
        *,
        consultation_type: str,
        evidence_refs: tuple[UUID, ...],
    ) -> ToolResult | None:
        consultation_context = self._consultation_context(context.investigation_id)
        if consultation_context is None or not consultation_context.prompt_sample_hashes:
            return None

        association_list = getattr(self._sample_associations, "list_for_investigation", None)
        sample_list = getattr(self._samples, "list_for_subject", None)
        subject_id = getattr(consultation_context.investigation, "subject_id", None)
        if not callable(association_list) or not callable(sample_list) or subject_id is None:
            return await self._persist_preflight_failure(
                context,
                consultation_type=consultation_type,
                evidence_refs=evidence_refs,
                output={
                    "advisor_status": "refused",
                    "preflight_status": "POLICY_BLOCKED",
                    "failure_stage": "sample_disclosure_restricted",
                    "failure_reason": "current_sample_policy_unavailable",
                    "confirmed_non_execution": True,
                    "bridge_turns_consumed": 0,
                    "usable": False,
                },
                error_code="advisor_admission_recheck_unavailable",
            )

        self._record_repo_call()
        associations = tuple(await association_list(context.investigation_id))
        self._record_repo_call()
        samples = tuple(await sample_list(subject_id))
        associations_by_hash: dict[str, list[Any]] = {}
        associations_by_id: dict[str, Any] = {}
        for association in associations:
            sample_hash = getattr(association, "sample_sha256", None)
            if isinstance(sample_hash, str):
                associations_by_hash.setdefault(sample_hash, []).append(association)
            association_id = getattr(association, "id", None)
            if association_id is not None:
                associations_by_id[str(association_id)] = association
        samples_by_hash: dict[str, list[Any]] = {}
        for sample in samples:
            for sample_hash in (
                getattr(sample, "expected_hash", None),
                getattr(sample, "source_object_id", None),
            ):
                if isinstance(sample_hash, str):
                    samples_by_hash.setdefault(sample_hash, []).append(sample)

        for sample_hash in sorted(consultation_context.prompt_sample_hashes):
            matching_associations = associations_by_hash.get(sample_hash, [])
            expected_association_ids = (
                consultation_context.prompt_sample_association_ids_by_hash.get(sample_hash, set())
            )
            if expected_association_ids:
                association_still_current = all(
                    association_id in associations_by_id
                    and getattr(associations_by_id[association_id], "sample_sha256", None)
                    == sample_hash
                    for association_id in expected_association_ids
                )
            else:
                association_still_current = bool(matching_associations)
            if not association_still_current:
                return await self._input_failure(
                    context,
                    "sample_hash_not_associated",
                    observation_refs=evidence_refs,
                )

            matching_samples = tuple(samples_by_hash.get(sample_hash, ()))
            expected_sample_ids = consultation_context.prompt_sample_record_ids_by_hash.get(
                sample_hash, set()
            )
            if expected_sample_ids:
                samples_by_id = {
                    str(sample_id): sample
                    for sample in matching_samples
                    if (sample_id := getattr(sample, "id", None)) is not None
                }
                if not expected_sample_ids.issubset(samples_by_id):
                    return await self._input_failure(
                        context,
                        "sample_hash_unavailable",
                        observation_refs=evidence_refs,
                    )
                matching_samples = tuple(samples_by_id[item] for item in expected_sample_ids)
            if not matching_samples:
                return await self._input_failure(
                    context,
                    "sample_hash_unavailable",
                    observation_refs=evidence_refs,
                )

            invalid_state = tuple(
                sample
                for sample in matching_samples
                if not _sample_state_allows_advisor_disclosure(sample)
            )
            if invalid_state:
                return await self._input_failure(
                    context,
                    "sample_hash_unavailable",
                    observation_refs=evidence_refs,
                )
            if any(
                _sample_disclosure_restriction_sources(
                    sample,
                    context.envelope,
                    disclosure_profile=self._disclosure_policy.profile,
                )
                for sample in matching_samples
            ):
                return await self._persist_preflight_failure(
                    context,
                    consultation_type=consultation_type,
                    evidence_refs=evidence_refs,
                    output={
                        "advisor_status": "disclosure_restricted",
                        "preflight_status": "POLICY_BLOCKED",
                        "failure_stage": "sample_disclosure_restricted",
                        "failure_reason": "sample_disclosure_policy",
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                        "usable": False,
                    },
                    error_code="advisor_disclosure_restricted",
                )
        return None

    _prompt = staticmethod(render_advisor_prompt)

    async def _existing_response_link(
        self,
        context: ToolExecutionContext,
        *,
        consultation_type: str,
        bridge_invocation_id: str | None,
        output_sha256: str | None,
        prompt_sha256: str,
        dossier_sha256: str,
    ) -> tuple[EvidenceObservation | None, UUID | None, Mapping[str, Any] | None]:
        """Reuse a response link when a submitted turn is replayed after a crash."""
        observations = await self._list_observations(context.investigation_id)
        for observation in observations:
            if (
                observation.source != ADVISOR_RESPONSE_SOURCE
                or observation.object_type != "advisor_response_received"
                or observation.object_id != context.idempotency_key
            ):
                continue
            encoded = await self._artifact_store.read_bytes(
                observation.blob_id,
                max_bytes=int(getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)),
            )
            if hashlib.sha256(encoded).hexdigest() != observation.sha256:
                raise ValueError("Stored advisor response link failed its SHA-256 check")
            payload = json.loads(encoded)
            if not isinstance(payload, Mapping) or payload.get("schema") != (
                "operator-advisor-response-link.v1"
            ):
                continue
            if output_sha256 is not None and payload.get("raw_response_sha256") != output_sha256:
                raise ValueError("Advisor response idempotency key was reused with new text")
            if (
                payload.get("consultation_type") != consultation_type
                or (
                    bridge_invocation_id is not None
                    and payload.get("bridge_invocation_id") != bridge_invocation_id
                )
                or payload.get("prompt_sha256") != prompt_sha256
                or payload.get("dossier_sha256") != dossier_sha256
            ):
                raise ValueError("Advisor response idempotency key was reused with new inputs")
            try:
                raw_blob_id = UUID(str(payload["raw_response_blob_id"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Stored advisor response link has no valid blob ID") from exc
            return observation, raw_blob_id, payload
        for observation in observations:
            if observation.source != ADVISOR_TOOL_NAME or observation.object_type != "advisor_call":
                continue
            if not isinstance(getattr(observation, "blob_id", None), UUID) or not isinstance(
                getattr(observation, "sha256", None), str
            ):
                continue
            encoded = await self._artifact_store.read_bytes(
                observation.blob_id,
                max_bytes=int(getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)),
            )
            if hashlib.sha256(encoded).hexdigest() != observation.sha256:
                raise ValueError("Stored advisor call failed its SHA-256 check")
            call_payload = json.loads(encoded)
            if (
                not isinstance(call_payload, Mapping)
                or call_payload.get("schema") != "operator-advisor-call.v1"
                or call_payload.get("idempotency_key") != context.idempotency_key
            ):
                continue
            if (
                call_payload.get("consultation_type") != consultation_type
                or call_payload.get("input_sha256", call_payload.get("prompt_sha256"))
                != prompt_sha256
                or call_payload.get("dossier_sha256") != dossier_sha256
            ):
                raise ValueError("Advisor idempotency key was reused with new inputs")
            output = call_payload.get("output")
            output = output if isinstance(output, Mapping) else {}
            if (
                output.get("response_received") is not True
                and call_payload.get("bridge_turns_consumed", 0) == 0
            ):
                continue
            try:
                raw_blob_id = UUID(str(call_payload["output_blob_id"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    "Previously received advisor text has no recoverable blob"
                ) from exc
            raw_sha256 = call_payload.get("output_sha256")
            if not isinstance(raw_sha256, str):
                raise ValueError("Previously received advisor text has no SHA-256")
            if output_sha256 is not None and raw_sha256 != output_sha256:
                raise ValueError("Advisor idempotency key was reused with new response text")
            replay_payload = {
                "schema": "operator-advisor-response-link.v1",
                "consultation_type": consultation_type,
                "bridge_invocation_id": call_payload.get("bridge_invocation_id"),
                "bridge_conversation_id": call_payload.get("bridge_conversation_id"),
                "idempotency_key": context.idempotency_key,
                "prompt_sha256": prompt_sha256,
                "dossier_sha256": dossier_sha256,
                "raw_response_blob_id": str(raw_blob_id),
                "raw_response_sha256": raw_sha256,
                "submission_status": call_payload.get("submission_status"),
                "submission_state": call_payload.get("submission_state"),
                "provider_usage": call_payload.get("provider_usage", {}),
            }
            return observation, raw_blob_id, replay_payload
        return None, None, None

    @staticmethod
    def _submission_from_response_link(
        payload: Mapping[str, Any], *, output_text: str, idempotency_key: str
    ) -> TurnSubmission:
        """Rebuild the completed Bridge result recorded by a response link."""
        try:
            status = TurnSubmissionStatus(str(payload["submission_status"]))
        except (KeyError, TypeError, ValueError):
            status = TurnSubmissionStatus.NEEDS_REVIEW
        conversation_id: UUID | None = None
        try:
            if payload.get("bridge_conversation_id") is not None:
                conversation_id = UUID(str(payload["bridge_conversation_id"]))
        except (TypeError, ValueError):
            status = TurnSubmissionStatus.NEEDS_REVIEW
        bridge_invocation_id = payload.get("bridge_invocation_id")
        if not isinstance(bridge_invocation_id, str):
            bridge_invocation_id = None
        provider_usage = payload.get("provider_usage")
        if not isinstance(provider_usage, Mapping):
            provider_usage = None
        return TurnSubmission(
            status=status,
            output_text=output_text,
            idempotency_key=idempotency_key,
            conversation_id=conversation_id,
            submission_state=payload.get("submission_state"),
            bridge_invocation_id=bridge_invocation_id,
            provider_usage=provider_usage,
            completed_response=True,
            prior_submission_made=True,
        )

    def _submission_result(
        self,
        submission: TurnSubmission,
        prompt: str,
        evidence_refs: tuple[UUID, ...],
        source_refs: tuple[str, ...],
        input_bytes: int,
        consultation_type: str,
        elapsed_seconds: int,
        available_tools: Mapping[str, str],
        available_tool_schemas: Mapping[str, Mapping[str, Any]],
        *,
        prompt_data: Mapping[str, Any],
        snapshot: Any = None,
        execution_timeout_seconds: int | None = None,
    ) -> ToolResult:
        code = (submission.error_code or "").casefold()
        bridge_turns_consumed = _bridge_turns_consumed(submission)
        failure_stage = submission.failure_stage or "bridge_submission"
        failure_reason = (
            submission.failure_reason or submission.error_code or submission.status.value
        )
        tool_seconds_ceiling = _advisor_tool_seconds_limit(self._settings)
        if execution_timeout_seconds is not None:
            tool_seconds_ceiling = min(tool_seconds_ceiling, execution_timeout_seconds)
        usage = {
            BudgetDimension.BRIDGE_TURNS: bridge_turns_consumed,
            BudgetDimension.CONTEXT_BYTES: input_bytes,
            BudgetDimension.CONTEXT_TOKENS: max(1, (input_bytes + 3) // 4),
            BudgetDimension.TOOL_SECONDS: min(tool_seconds_ceiling, max(1, elapsed_seconds)),
        }
        if submission.status is TurnSubmissionStatus.BLOCKED and submission.output_text is None:
            return ToolResult(
                ToolInvocationStatus.POLICY_DENIED,
                observation_refs=evidence_refs,
                budget_consumed=usage,
                error_code="POLICY_DENIED",
                output={
                    "advisor_status": "policy_denied",
                    "prior_submission_made": submission.prior_submission_made,
                    "bridge_turns_consumed": bridge_turns_consumed,
                },
            )
        if (
            submission.status is TurnSubmissionStatus.NEEDS_REVIEW
            and submission.output_text is None
        ):
            return ToolResult(
                ToolInvocationStatus.NEEDS_REVIEW,
                observation_refs=evidence_refs,
                budget_consumed=usage,
                error_code="advisor_timeout_or_ambiguous",
                output={
                    "advisor_status": "needs_review",
                    "retry": False,
                    "failure_stage": failure_stage,
                    "failure_reason": failure_reason,
                    "confirmed_non_execution": False,
                    "bridge_turns_consumed": bridge_turns_consumed,
                    "prior_submission_made": submission.prior_submission_made,
                },
            )
        if submission.output_text is None and (
            submission.submission_state != "pre_submission"
            and (
                any(term in code for term in ("timeout", "ui_timeout", "submission_unknown"))
                or submission.submission_state
                in {"submission_attempted", "post_submission", "external_state_unknown"}
            )
        ):
            return ToolResult(
                ToolInvocationStatus.NEEDS_REVIEW,
                observation_refs=evidence_refs,
                budget_consumed=usage,
                error_code="advisor_timeout_or_ambiguous",
                output={
                    "advisor_status": "needs_review",
                    "retry": False,
                    "failure_stage": failure_stage,
                    "failure_reason": failure_reason,
                    "confirmed_non_execution": False,
                    "bridge_turns_consumed": bridge_turns_consumed,
                    "prior_submission_made": submission.prior_submission_made,
                },
            )
        if submission.output_text is None and any(
            term in code for term in ("429", "rate_limit", "too_many_requests")
        ):
            return ToolResult(
                ToolInvocationStatus.UNAVAILABLE,
                observation_refs=evidence_refs,
                budget_consumed=usage,
                error_code="advisor_rate_limited",
                output={
                    "advisor_status": "rate_limited",
                    "retry": False,
                    "confirmed_non_execution": not submission.prior_submission_made,
                    "retry_after_seconds": None,
                    "failure_stage": failure_stage,
                    "failure_reason": failure_reason,
                    "bridge_turns_consumed": bridge_turns_consumed,
                    "prior_submission_made": submission.prior_submission_made,
                },
            )
        if (
            submission.status is not TurnSubmissionStatus.SUCCEEDED
            and submission.output_text is None
        ):
            return ToolResult(
                ToolInvocationStatus.FAILED
                if submission.status is TurnSubmissionStatus.INVALID_OUTPUT
                else ToolInvocationStatus.UNAVAILABLE,
                observation_refs=evidence_refs,
                budget_consumed=usage,
                error_code="advisor_output_invalid"
                if submission.status is TurnSubmissionStatus.INVALID_OUTPUT
                else "advisor_unavailable",
                output={
                    "advisor_status": "output_invalid"
                    if submission.status is TurnSubmissionStatus.INVALID_OUTPUT
                    else "unavailable",
                    "retry": False,
                    "failure_stage": failure_stage,
                    "failure_reason": failure_reason,
                    "confirmed_non_execution": (
                        not submission.prior_submission_made
                        and submission.submission_state == "pre_submission"
                    ),
                    "bridge_turns_consumed": bridge_turns_consumed,
                    "prior_submission_made": submission.prior_submission_made,
                },
            )
        if submission.output_text is None and submission.status is TurnSubmissionStatus.SUCCEEDED:
            return ToolResult(
                ToolInvocationStatus.NEEDS_REVIEW,
                observation_refs=evidence_refs,
                budget_consumed=usage,
                error_code="advisor_output_persistence_uncertain",
                output={
                    "advisor_status": "needs_review",
                    "retry": False,
                    "failure_stage": "bridge_output_retrieval",
                    "bridge_turns_consumed": bridge_turns_consumed,
                },
            )
        if submission.output_text is None:
            return ToolResult(
                ToolInvocationStatus.UNAVAILABLE,
                observation_refs=evidence_refs,
                budget_consumed=usage,
                error_code="advisor_unavailable",
                output={
                    "advisor_status": "unavailable",
                    "retry": False,
                    "bridge_turns_consumed": bridge_turns_consumed,
                    "confirmed_non_execution": submission.submission_state == "pre_submission",
                    "failure_stage": failure_stage,
                    "failure_reason": failure_reason,
                },
            )
        raw_output = submission.output_text
        raw_bytes = raw_output.encode("utf-8")
        raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        validation_rejection: dict[str, Any] = {}
        parsed = _parse_advisor_output(
            raw_output,
            prompt=prompt,
            available_tools=available_tools,
            available_tool_schemas=available_tool_schemas,
            evidence_refs=evidence_refs,
            source_refs=source_refs,
            consultation_type=consultation_type,
            validation_rejection=validation_rejection,
            prompt_data=prompt_data,
            operational_secret_values=configured_operational_secret_values(self._settings),
        )
        safe_output, raw_secret_count = redact_explicit_operational_secrets(
            raw_output,
            operational_secret_values=configured_operational_secret_values(self._settings),
        )
        safe_advisory_text = str(safe_output)
        partial_json_fields = _extract_partial_json_text_fields(safe_advisory_text)
        parser_warnings = tuple(parsed.get("warnings", ())) if isinstance(parsed, Mapping) else ()
        parser_normalizations = (
            tuple(parsed.get("normalizations", ())) if isinstance(parsed, Mapping) else ()
        )
        partial_json = (
            safe_advisory_text.lstrip().startswith("{")
            and extract_json_object(safe_advisory_text) is None
        )
        reference_failure_markers = (
            "reference_alias_unknown",
            "reference_alias_invalid",
            "reference_kind_invalid",
            "no_valid_references",
            "reference_list_filtered",
            "reference_list_invalid",
            "reference_list_ignored",
            "review_refs_invalid",
            "alternative_without_valid_basis",
            "draft_sentence_reference_invalid",
            "untransmitted_uuid",
            "ignored_ref:",
        )
        filtered_reference = any(
            isinstance(item, str)
            and any(marker in item.casefold() for marker in reference_failure_markers)
            for item in (*parser_warnings, *parser_normalizations)
        )
        draft_assertions = prompt_data.get("assertions")
        has_linked_draft_assertion = isinstance(draft_assertions, (list, tuple)) and any(
            isinstance(assertion, Mapping)
            and any(
                isinstance(reference, Mapping)
                and reference.get("kind") in {"observation", "finding"}
                and isinstance(reference.get("sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", reference["sha256"]) is not None
                for reference in assertion.get("refs", ())
            )
            for assertion in draft_assertions
        )
        evidence_links_absent = consultation_type == "draft_text" and not has_linked_draft_assertion
        parse_failed = (
            bool(validation_rejection)
            or partial_json
            or parsed is None
            or (
                isinstance(parsed, Mapping)
                and (
                    parsed.get("status") in {"invalid", "ambiguous"}
                    or (parsed.get("status") == "partial" and parsed.get("usable") is False)
                )
            )
        )
        if parsed is None:
            parsed = {
                "schema": ADVISOR_RESPONSE_SCHEMA_V3,
                "consultation_type": consultation_type,
                "status": "partial",
                "untrusted": True,
                "usable": False,
                "warnings": ["structured_parse_unavailable"],
                "normalization_status": "partial",
            }
        elif parse_failed:
            parsed = dict(parsed)
            parsed["status"] = "partial"
            parsed["usable"] = False
            warnings = parsed.setdefault("warnings", [])
            if isinstance(warnings, list) and "structured_parse_unavailable" not in warnings:
                warnings.append("structured_parse_unavailable")
            parsed["normalization_status"] = "partial"
        if partial_json_fields:
            for field, value in partial_json_fields.items():
                if not isinstance(parsed.get(field), str) or not parsed[field].strip():
                    parsed[field] = value
            warnings = parsed.setdefault("warnings", [])
            if isinstance(warnings, list) and "partial_json_preserved" not in warnings:
                warnings.append("partial_json_preserved")
        if evidence_links_absent:
            parsed["status"] = "partial"
            warnings = parsed.setdefault("warnings", [])
            if isinstance(warnings, list) and "evidence_links_absent" not in warnings:
                warnings.append("evidence_links_absent")
            classification = parsed.get("warning_classification")
            if isinstance(classification, Mapping):
                blocking = [
                    item
                    for item in classification.get("blocking", ())
                    if item != "evidence_links_absent"
                ]
                informative = list(classification.get("informative", ()))
                if "evidence_links_absent" not in informative:
                    informative.append("evidence_links_absent")
                parsed["warning_classification"] = {
                    "blocking": blocking,
                    "informative": informative,
                }
            parsed["normalization_status"] = "partial"
        parsed["raw_output"] = safe_advisory_text
        parsed["raw_output_bytes"] = len(raw_bytes)
        parsed["raw_output_sha256"] = raw_sha256
        parsed["raw_output_retained"] = True
        parsed["raw_output_truncated"] = False
        if validation_rejection:
            parsed["validation_rejection"] = {
                key: value
                for key, value in validation_rejection.items()
                if key in {"code", "path", "normalization_status", "normalizations"}
            }
        if raw_secret_count:
            warnings = parsed.setdefault("warnings", [])
            if isinstance(warnings, list) and "secret_redacted" not in warnings:
                warnings.append("secret_redacted")
        markdown_extractions = _extract_advisor_markdown(safe_advisory_text)
        readable = _advisor_reply_is_readable(safe_advisory_text)
        semantic_rejection = bool(validation_rejection) or (
            isinstance(parsed, Mapping) and parsed.get("status") in {"invalid", "ambiguous"}
        )
        if parse_failed and readable and not semantic_rejection and not filtered_reference:
            parsed["usable"] = True
            parsed["status"] = "partial"
            parsed["normalization_status"] = "partial"
            parsed["structured_usable"] = False
            parsed["canonicalization_eligible"] = False
            if not isinstance(parsed.get("summary"), str) or not parsed["summary"].strip():
                parsed["summary"] = partial_json_fields.get("summary", safe_advisory_text)
        parsed["readable"] = readable
        parsed["advisory_sections"] = markdown_extractions["sections"]
        parsed["action_items"] = markdown_extractions["items"]
        parsed["critique_sections"] = markdown_extractions["critiques"]
        parsed["warning_sections"] = markdown_extractions["warnings"]
        if consultation_type in {"plan_investigation", "pivot_strategy"}:
            parsed["suggested_pivots"] = (
                markdown_extractions["items"]
                if consultation_type == "pivot_strategy" and not markdown_extractions["sections"]
                else markdown_extractions["pivots"]
            )
        parsed.setdefault("structured_usable", False)
        parsed.setdefault("canonicalization_eligible", False)
        _mark_rule_advisory_readability(parsed, safe_advisory_text)
        display_text = safe_advisory_text
        if evidence_links_absent and "liens de preuve absents" not in display_text.casefold():
            display_text += "\n\n[Avertissement consultatif : liens de preuve absents.]"
        tagged = "[UNTRUSTED ADVISORY]\n" + display_text
        extracted_keys = (
            "summary",
            "recommendations",
            "alternatives",
            "next_steps",
            "action_items",
            "suggested_pivots",
            "rules",
            "rule_source",
            "figure_plan",
            "draft_text",
            "remarks",
            "advisory_sections",
            "critique_sections",
            "warning_sections",
        )
        extracted_elements = {
            key: parsed[key]
            for key in extracted_keys
            if key in parsed and parsed[key] not in (None, "", [], {})
        }
        if not readable:
            parse_status = "unparsed"
        elif parse_failed or parsed.get("status") in {"invalid", "ambiguous"}:
            meaningful_extractions = set(extracted_elements) - {"summary"}
            parse_status = (
                "partially_parsed" if meaningful_extractions or partial_json_fields else "unparsed"
            )
        elif parsed.get("normalization_status") == "partial":
            parse_status = "partially_parsed"
        elif evidence_links_absent:
            parse_status = "partially_parsed"
        else:
            parse_status = "parsed"
        parsed["parse_status"] = parse_status
        parsed["extracted_elements"] = extracted_elements
        advisor_status, parsed_invocation_status = (
            ("partial", ToolInvocationStatus.PARTIAL)
            if parse_failed or evidence_links_absent
            else _advisor_output_result_status(parsed)
        )
        invocation_status = ToolInvocationStatus.SUCCEEDED if readable else parsed_invocation_status
        advisor_output = {
            "advisor_status": advisor_status,
            "consultation_type": consultation_type,
            "advisory_text": tagged,
            "parse_status": parse_status,
            "extracted_elements": extracted_elements,
            **parsed,
            "untrusted": True,
            "output_sha256": raw_sha256,
            "usable": parsed.get("usable", True),
            "bridge_turns_consumed": bridge_turns_consumed,
            "response_state": (
                "partial_response_received"
                if parse_status in {"partially_parsed", "unparsed"}
                else "response_received"
            ),
            "response_received": True,
        }
        if evidence_links_absent:
            advisor_output["unprocessed_unit_ids"] = tuple(
                str(unit.get("unit_id", unit.get("id")))
                for unit in prompt_data.get("units", ())
                if isinstance(unit, Mapping)
                and isinstance(unit.get("unit_id", unit.get("id")), str)
            )
        return ToolResult(
            invocation_status,
            observation_refs=evidence_refs,
            budget_consumed={
                BudgetDimension.BRIDGE_TURNS: 1,
                BudgetDimension.CONTEXT_BYTES: input_bytes,
                BudgetDimension.CONTEXT_TOKENS: max(1, (input_bytes + 3) // 4),
                BudgetDimension.TOOL_SECONDS: usage[BudgetDimension.TOOL_SECONDS],
            },
            output=advisor_output,
            message="Bridge returned an untrusted advisory.",
        )

    async def _persist_preflight_failure(
        self,
        context: ToolExecutionContext,
        *,
        consultation_type: str,
        evidence_refs: tuple[UUID, ...],
        output: Mapping[str, Any],
        error_code: str,
        exception_class: str | None = None,
    ) -> ToolResult:
        """Persist a bounded local failure with its stage before returning it."""
        safe_output = dict(output)
        timing = _CURRENT_ADVISOR_TIMING.get()
        if timing is not None:
            safe_output = timing.enrich(safe_output)
        stage = str(safe_output.get("failure_stage", "pre_transport_validation"))[:64]
        reason = str(safe_output.get("failure_reason", error_code))[:128]
        message = ""
        if stage == "evidence_preflight":
            next_action = safe_output.get("next_action")
            message = (
                str(next_action)
                if isinstance(next_action, str) and next_action.strip()
                else "Required canonical evidence could not be verified for the advisor dossier. "
                "Check the source identity, SHA-256, and canonical blob availability. If the "
                "missing item is raw sample bytes, verify its associated sample blob; a related "
                "VT report or analysis observation may be selected if that is the source you "
                "intend to review."
            )
            safe_output.setdefault("refusal_guidance", message)
        elif stage == "advisor_context_preparation":
            next_action = safe_output.get("next_action")
            message = (
                str(next_action)
                if isinstance(next_action, str) and next_action.strip()
                else (
                    "The canonical advisor context could not be validated. Refresh the "
                    "affected investigation source record before retrying."
                )
            )
            safe_output.setdefault("refusal_guidance", message)
        elif stage == "bridge_transport_pre_submission" and reason == "agent_session_inactive":
            message = (
                "The agent session is stopping or has stopped. The consultation was not sent; "
                "its saved question and draft can be re-launched from the registry."
            )
            safe_output.setdefault("refusal_guidance", message)
            safe_output.setdefault("draft_recoverable", True)
            safe_output.setdefault("recovery_action", "relaunch_from_registry")
        result = ToolResult(
            ToolInvocationStatus.UNAVAILABLE,
            observation_refs=evidence_refs,
            budget_consumed={BudgetDimension.BRIDGE_TURNS: 0},
            error_code=error_code,
            message=message,
            exception_class=exception_class,
            output=safe_output,
        )
        result = _attest_advisor_pre_submission(result)
        if _CURRENT_ADVISOR_PREVIEW_ONLY.get():
            return self._finish(context, result)
        try:
            observation = await ProductionEvidenceRecorder(
                self._artifact_store,
                self._observations,
                max_payload_bytes=int(
                    getattr(self._settings, "model_output_max_bytes", 512 * 1024 * 1024)
                ),
            ).record_json(
                investigation_id=context.investigation_id,
                kind=EvidenceKind.OTHER,
                payload={
                    "schema": "operator-advisor-call.v1",
                    "advisor_response_schema": _advisor_response_schema(consultation_type),
                    "consultation_type": consultation_type,
                    "advisor_status": safe_output.get("advisor_status", "unavailable"),
                    "bridge_invocation_id": None,
                    "bridge_invocation_id_kind": "unavailable",
                    "invocation_stage": safe_output.get("invocation_stage", "prevalidation"),
                    "bridge_turns_consumed": 0,
                    "failure_stage": stage,
                    "failure_reason": reason,
                    **({"message": message} if message else {}),
                    "input_observation_refs": [str(item) for item in evidence_refs],
                    "output": safe_output,
                },
                source=ADVISOR_TOOL_NAME,
                source_version=ADVISOR_SCHEMA_VERSION,
                object_type="advisor_call",
                object_id=consultation_type,
                limitations=("Échec local avant toute soumission à Bridge.",),
                idempotency_key=f"{context.idempotency_key}:preflight:{stage}",
            )
            result = replace(
                result,
                observation_refs=tuple(dict.fromkeys((*evidence_refs, observation.id))),
            )
        except Exception as exc:
            return self._finish(
                context,
                ToolResult(
                    ToolInvocationStatus.NEEDS_REVIEW,
                    observation_refs=evidence_refs,
                    budget_consumed={BudgetDimension.BRIDGE_TURNS: 0},
                    error_code="advisor_diagnostic_persistence_uncertain",
                    exception_class=type(exc).__name__,
                    output={
                        **safe_output,
                        "failure_stage": "diagnostic_persistence",
                        "failure_reason": "preflight_observation_write_failed",
                        "confirmed_non_execution": True,
                        "bridge_turns_consumed": 0,
                    },
                    framework_pre_submission_proof=(
                        FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
                    ),
                ),
            )
        return self._finish(context, result)

    def _finish(self, context: ToolExecutionContext, result: ToolResult) -> ToolResult:
        timing = _CURRENT_ADVISOR_TIMING.get()
        output = dict(result.output)
        if timing is not None:
            output = timing.enrich(output)
        provenance = output.get("bridge_provenance")
        status_metadata = provenance if isinstance(provenance, Mapping) else output
        output["consult_status"] = derive_advisor_consult_status(
            stage_timestamps_utc=output.get("stage_timestamps_utc")
            if isinstance(output.get("stage_timestamps_utc"), Mapping)
            else status_metadata.get("stage_timestamps_utc"),
            invocation_stage=output.get(
                "invocation_stage", status_metadata.get("invocation_stage")
            ),
            submission_status=output.get(
                "submission_status", status_metadata.get("submission_status")
            ),
            submission_state=output.get(
                "submission_state", status_metadata.get("submission_state")
            ),
            invocation_status=result.status,
            response_received=output.get("response_received") is True,
            response_observation_present=(
                isinstance(
                    output.get(
                        "response_observation_ref",
                        status_metadata.get("response_observation_ref"),
                    ),
                    str,
                )
                and output.get(
                    "response_observation_ref",
                    status_metadata.get("response_observation_ref"),
                )
                in {str(item) for item in result.observation_refs}
            ),
            output_blob_present=(
                (
                    isinstance(output.get("output_blob_id"), str)
                    and bool(output["output_blob_id"].strip())
                )
                or (
                    isinstance(status_metadata.get("output_blob_id"), str)
                    and bool(status_metadata["output_blob_id"].strip())
                )
            ),
            failure_stage=output.get("failure_stage"),
        )
        result = replace(result, output=output)
        if (
            "response_state" not in result.output
            and result.output.get("confirmed_non_execution") is True
        ):
            result = replace(
                result,
                output={
                    **dict(result.output),
                    "response_state": "pre_send_failure",
                    "response_received": False,
                },
            )
        ignored = self._ignored_advisor_inputs.pop(context.idempotency_key, ())
        if ignored:
            result = replace(
                result,
                output={**dict(result.output), "ignored_inputs": list(ignored)},
            )
        result = _attest_advisor_pre_submission(result)
        if (
            result.status is ToolInvocationStatus.NEEDS_REVIEW
            and result.output.get("failure_stage") == "response_archival"
            and result.output.get("response_received") is True
            and result.output.get("raw_output_retained") is True
            and isinstance(result.output.get("raw_output"), str)
        ):
            self._response_archive_failures[context.idempotency_key] = result
            if len(self._response_archive_failures) > 128:
                self._response_archive_failures.pop(next(iter(self._response_archive_failures)))
        self._results[context.idempotency_key] = result
        if len(self._results) > 128:
            self._results.pop(next(iter(self._results)))
        return result


def register_investigation_advisor_tool(
    registry: ToolRegistry,
    *,
    adapter: InvestigationAdvisorTool,
) -> None:
    _authorize_framework_refusal_proof_adapter(adapter)
    max_tool_seconds = _advisor_tool_seconds_limit(adapter._settings)
    registry.register(
        ToolDefinition(
            name=ADVISOR_TOOL_NAME,
            schema_version=ADVISOR_SCHEMA_VERSION,
            input_schema={
                "type": "object",
                "properties": {
                    "consultation_type": {
                        "type": "string",
                        "enum": [
                            "plan_investigation",
                            "pivot_strategy",
                            "yara_draft",
                            "review_text",
                            "draft_text",
                            "suricata_draft",
                            "figure_plan",
                            # M24.1 B3: task-scoped consultations expose these
                            # two untyped types; the executor already accepts
                            # them (`ACCEPTED_CONSULTATION_TYPES`), the registry
                            # schema must not refuse them first.
                            "interpretation",
                            "critique",
                        ],
                    },
                    "question": {"type": "string"},
                    "sample_sha256": {},
                    "evidence_refs": {
                        "additionalProperties": True,
                        "items": {"additionalProperties": True},
                    },
                    "measurements": {
                        "additionalProperties": True,
                        "items": {"additionalProperties": True},
                    },
                    "opinion_id": {},
                    "opinion_version": {},
                    "form": {
                        "description": (
                            "Draft target form: body or analyst_note. For one draft_text target, "
                            "analyst_note is inferred when anchor is supplied."
                        )
                    },
                    "anchor": {
                        "description": (
                            "Exact target anchor for one draft_text analyst_note block. For "
                            "multiple targets, provide anchors inside units."
                        )
                    },
                    "block_type": {
                        "description": (
                            "Target block type for one draft_text block. For multiple targets, "
                            "provide block types inside units."
                        )
                    },
                    "assertions": {
                        "additionalProperties": True,
                        "items": {"additionalProperties": True},
                    },
                    "units": {
                        "description": (
                            "Explicit editorial targets for draft_text and review_text. Each "
                            "unit supplies id, block_type, form and anchor; use units for "
                            "multiple draft targets."
                        ),
                        "additionalProperties": True,
                        "items": {"additionalProperties": True},
                    },
                    "finding_refs": {
                        "additionalProperties": True,
                        "items": {"additionalProperties": True},
                    },
                    "revision_source_proposal_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": (
                            "Stored Bridge note proposal whose exact text is to be revised; "
                            "the analyst question remains a separate instruction."
                        ),
                    },
                    "task_context": {
                        "description": (
                            "Optional non-evidence context of the human request's own task: "
                            "ids, hashes, bounded titles/objectives, reference lists and "
                            "human contributions. Credential-like values are omitted with "
                            "an observable warning."
                        ),
                        "additionalProperties": True,
                    },
                    "task_context_warnings": {
                        "description": (
                            "Omission warnings already established when the caller sanitised "
                            "task_context before invocation."
                        ),
                        "additionalProperties": True,
                        "items": {"additionalProperties": True},
                    },
                    "expected_dossier_sha256": {
                        "type": "string",
                        "pattern": "^[0-9a-f]{64}$",
                        "description": (
                            "Optional pre-send CAS for a human Bridge dossier preview. "
                            "Execution refuses before transport if the rebuilt dossier hash "
                            "differs."
                        ),
                    },
                },
                "required": ["consultation_type"],
                "additionalProperties": True,
            },
            effect=ToolEffect.EXTERNAL_READ,
            cost_model={
                BudgetDimension.BRIDGE_TURNS: 1,
                BudgetDimension.TOOL_SECONDS: max_tool_seconds,
            },
            confidentiality=ToolConfidentiality.CONFIDENTIAL,
            limitations=(
                "Returns untrusted typed proposals only; no tool execution or canonical mutation.",
                "The consultation uses existing Bridge-turn and tool-seconds allowances; "
                "prompt size is retained only as measured metadata.",
                "Provider usage is recorded only when exposed by the Bridge transport.",
                "Advisor output is non-authoritative and cannot satisfy the human G3 "
                "qualification/publication gate.",
            ),
            capability_key="bridge.advisor",
        ),
        adapter,
    )


class ReparsePersistedAdvisorOutputTool:
    """Reparse one immutable Bridge output and append a versioned observation."""

    def __init__(
        self,
        *,
        observations: Any,
        blobs: Any,
        artifact_store: ProductionArtifactStore,
        recorder: Any,
        settings: Settings | None = None,
    ) -> None:
        self._observations = observations
        self._blobs = blobs
        self._artifact_store = artifact_store
        self._recorder = recorder
        self._settings = settings

    async def execute(
        self, arguments: Mapping[str, Any], context: ToolExecutionContext
    ) -> ToolResult:
        try:
            original_id = UUID(str(arguments.get("observation_id", "")))
        except (TypeError, ValueError):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_observation_id_invalid",
            )
        original = await self._observations.get(original_id)
        if (
            original is None
            or original.investigation_id != context.investigation_id
            or original.kind is not EvidenceKind.OTHER
            or original.source != ADVISOR_TOOL_NAME
            or original.object_type != "advisor_call"
            or original.object_id
            not in {"yara_draft", "draft_text", "review_text", "figure_plan", "suricata_draft"}
        ):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_original_not_found",
            )
        try:
            original_blob = await self._blobs.get(original.blob_id)
            original_descriptor = getattr(original_blob, "descriptor", None)
            original_size = getattr(original_descriptor, "size", None)
            if (
                original_descriptor is None
                or getattr(original_descriptor, "sha256", None) != original.sha256
                or type(original_size) is not int
                or original_size < 0
            ):
                raise ValueError("original observation blob descriptor mismatch")
            original_bytes = await self._artifact_store.read_bytes(
                original.blob_id,
                max_bytes=original_size,
            )
            if (
                len(original_bytes) != original_size
                or hashlib.sha256(original_bytes).hexdigest() != original.sha256
            ):
                raise ValueError("original observation payload SHA-256 mismatch")
            persisted = json.loads(original_bytes.decode("utf-8", errors="strict"))
        except (
            AttributeError,
            KeyError,
            TypeError,
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
        ):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_original_unreadable",
            )
        consultation_type = (
            persisted.get("consultation_type") if isinstance(persisted, Mapping) else None
        )
        if (
            not isinstance(persisted, Mapping)
            or persisted.get("schema") != "operator-advisor-call.v1"
            or consultation_type
            not in {"yara_draft", "draft_text", "review_text", "figure_plan", "suricata_draft"}
            or original.object_id != consultation_type
            or persisted.get("reparsed_from_observation_id") is not None
        ):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_original_invalid",
            )
        output_sha256 = persisted.get("output_sha256")
        invocation_id = persisted.get("bridge_invocation_id")
        input_refs = persisted.get("input_refs")
        input_observation_refs = persisted.get("input_observation_refs", [])
        input_source_refs = persisted.get("input_source_refs", [])
        output = persisted.get("output")
        bridge_provenance = output.get("bridge_provenance") if isinstance(output, Mapping) else None
        if (
            not isinstance(output_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", output_sha256) is None
            or not isinstance(invocation_id, str)
            or not _UUID.fullmatch(invocation_id)
            or not isinstance(input_refs, list)
            or not isinstance(input_observation_refs, list)
            or not all(isinstance(item, str) for item in input_observation_refs)
            or not isinstance(input_source_refs, list)
            or not all(isinstance(item, str) for item in input_source_refs)
            or not isinstance(output, Mapping)
            or not isinstance(bridge_provenance, Mapping)
            or bridge_provenance.get("bridge_invocation_id") != invocation_id
            or bridge_provenance.get("output_sha256") != output_sha256
            or bridge_provenance.get("input_refs") != input_refs
        ):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_provenance_invalid",
            )
        selected_parser = arguments.get("parser_version")
        if selected_parser not in {
            ADVISOR_SOURCE_PARSER_VERSION,
            ADVISOR_SOURCE_PARSER_VERSION_V4,
        }:
            return ToolResult(
                ToolInvocationStatus.PARTIAL,
                error_code="advisor_reparse_parser_version_required",
                output={
                    "status": "parser_version_required",
                    "reparsed_from_observation_id": str(original.id),
                    "advisor_response_schema": persisted.get("advisor_response_schema"),
                    "stored_parser_version": output.get("parser_version"),
                    "selected_parser_version": selected_parser,
                    "supported_parser_versions": [
                        ADVISOR_SOURCE_PARSER_VERSION,
                        ADVISOR_SOURCE_PARSER_VERSION_V4,
                    ],
                    "output_sha256": output_sha256,
                    "bridge_turns_consumed": 0,
                    "new_observation_written": False,
                },
            )
        raw_reader = getattr(self._blobs, "get_by_address", None)
        if not callable(raw_reader):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_raw_output_storage_unavailable",
            )
        raw_blob = await raw_reader("model-outputs", output_sha256)
        descriptor = getattr(raw_blob, "descriptor", None)
        raw_blob_id = getattr(raw_blob, "id", None)
        raw_size = getattr(descriptor, "size", None)
        if (
            raw_blob is None
            or descriptor is None
            or raw_blob_id is None
            or getattr(descriptor, "sha256", None) != output_sha256
            or type(raw_size) is not int
            or not 1 <= raw_size
        ):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_raw_output_not_verified",
            )
        try:
            raw_bytes = await self._artifact_store.read_bytes(
                raw_blob_id,
                max_bytes=raw_size,
            )
            raw_text = raw_bytes.decode("utf-8", errors="strict")
        except (AttributeError, KeyError, TypeError, UnicodeDecodeError, ValueError):
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_raw_output_unreadable",
            )
        if len(raw_bytes) != raw_size or hashlib.sha256(raw_bytes).hexdigest() != output_sha256:
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_raw_output_sha256_mismatch",
            )

        def unparsed_advisory_result(reason: str, selected_parser: object) -> ToolResult:
            safe_output, secret_count = redact_explicit_operational_secrets(
                raw_text,
                operational_secret_values=configured_operational_secret_values(self._settings),
            )
            advisory_text = str(safe_output)
            warnings = [reason]
            if secret_count:
                warnings.append("secret_redacted")
            return ToolResult(
                ToolInvocationStatus.PARTIAL,
                error_code=None,
                message=(
                    "The complete archived advisory text is returned as untrusted prose; "
                    "no parser projection or canonical promotion was created."
                ),
                output={
                    "status": "raw_advisory_text_available",
                    "reparsed_from_observation_id": str(original.id),
                    "advisor_response_schema": persisted.get("advisor_response_schema"),
                    "stored_parser_version": output.get("parser_version"),
                    "selected_parser_version": selected_parser,
                    "advisory_text": "[UNTRUSTED ADVISORY]\n" + advisory_text,
                    "raw_output": advisory_text,
                    "raw_output_bytes": len(raw_bytes),
                    "raw_output_sha256": output_sha256,
                    "output_sha256": output_sha256,
                    "raw_output_retained": True,
                    "raw_output_truncated": False,
                    "warnings": warnings,
                    "usable": bool(advisory_text.strip()),
                    "structured_usable": False,
                    "canonicalization_eligible": False,
                    "untrusted": True,
                    "canonical_promotion": False,
                    "bridge_turns_consumed": 0,
                    "new_observation_written": False,
                },
            )

        expected_schema = (
            ADVISOR_RESPONSE_SCHEMA_V4
            if selected_parser == ADVISOR_SOURCE_PARSER_VERSION_V4
            else ADVISOR_RESPONSE_SCHEMA_V3
        )
        if (
            persisted.get("advisor_response_schema") != expected_schema
            or output.get("parser_version") != selected_parser
        ):
            return unparsed_advisory_result(
                "parser_version_mismatch_raw_text_returned", selected_parser
            )

        normalized_refs: list[dict[str, str]] = []
        seen_refs: set[tuple[str, str]] = set()
        for item in input_refs:
            if (
                not isinstance(item, Mapping)
                or set(item) != {"kind", "id", "sha256"}
                or not all(isinstance(item.get(key), str) for key in ("kind", "id", "sha256"))
                or re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256"))) is None
            ):
                return ToolResult(
                    ToolInvocationStatus.FAILED,
                    error_code="advisor_reparse_input_refs_invalid",
                )
            kind = str(item["kind"])
            identifier = str(item["id"])
            identity = (kind, identifier)
            if identity in seen_refs:
                return ToolResult(
                    ToolInvocationStatus.FAILED,
                    error_code="advisor_reparse_input_refs_invalid",
                )
            seen_refs.add(identity)
            reference = {"kind": kind, "id": identifier, "sha256": str(item["sha256"])}
            normalized_refs.append(reference)
            if kind == "measurement":
                if re.fullmatch(r"m[0-9]{3}", identifier) is None:
                    return ToolResult(
                        ToolInvocationStatus.FAILED,
                        error_code="advisor_reparse_measurement_refs_invalid",
                    )
        if selected_parser == ADVISOR_SOURCE_PARSER_VERSION:
            raw_reparse_context = persisted.get("reparse_context")
            refs_match = (
                isinstance(raw_reparse_context, Mapping)
                and raw_reparse_context.get("transmitted_refs") == normalized_refs
            )
            legacy_parse = None
            if refs_match:
                try:
                    prompt_data = dict(cast(Mapping[str, Any], raw_reparse_context))
                    measurement_sha256_overrides: dict[str, str] = {}
                    if consultation_type == "yara_draft":
                        context_measurements = prompt_data.get("measurements", ())
                        if isinstance(context_measurements, (list, tuple)):
                            measurement_sha256_overrides = {
                                str(item["measurement_id"]): ""
                                for item in context_measurements
                                if isinstance(item, Mapping)
                                and isinstance(item.get("measurement_id"), str)
                            }
                        expected_catalog = _advisor_bridge_measurement_catalog(prompt_data)
                        stored_catalog = persisted.get("measurement_catalog")
                        if stored_catalog == expected_catalog:
                            measurement_sha256_overrides = {
                                str(item["measurement_id"]): str(item["sha256"])
                                for item in expected_catalog
                                if isinstance(item.get("measurement_id"), str)
                                and isinstance(item.get("sha256"), str)
                            }
                    legacy_parse = parse_typed_advisor_response(
                        raw_text,
                        consultation_type=consultation_type,
                        prompt_data=prompt_data,
                        safe_text=lambda value, _limit: value.strip(),
                        measurement_sha256_overrides=measurement_sha256_overrides,
                        operational_secret_values=configured_operational_secret_values(
                            self._settings
                        ),
                    )
                    if isinstance(legacy_parse, dict):
                        _mark_rule_advisory_readability(legacy_parse, raw_text)
                except (TypeError, ValueError, KeyError, AttributeError):
                    legacy_parse = None
            redacted_output, redacted_count = redact_explicit_operational_secrets(
                raw_text,
                operational_secret_values=configured_operational_secret_values(self._settings),
            )
            advisory_text = str(redacted_output)
            warnings = (
                list(legacy_parse.get("warnings", ()))
                if isinstance(legacy_parse, Mapping)
                and isinstance(legacy_parse.get("warnings"), list)
                else []
            )
            if legacy_parse is None and "structured_parse_unavailable" not in warnings:
                warnings.append("structured_parse_unavailable")
            if not refs_match and "legacy_context_unavailable" not in warnings:
                warnings.append("legacy_context_unavailable")
            if redacted_count and "secret_redacted" not in warnings:
                warnings.append("secret_redacted")
            legacy_output = {
                "schema": ADVISOR_RESPONSE_SCHEMA_V3,
                "consultation_type": consultation_type,
                "status": "partial",
                "untrusted": True,
                "usable": bool(advisory_text.strip())
                if consultation_type in {"yara_draft", "suricata_draft"}
                else False,
                "structured_usable": False,
                "canonicalization_eligible": False,
                "advisory_text": "[UNTRUSTED ADVISORY]\n" + advisory_text,
                "raw_output": advisory_text,
                "raw_output_bytes": len(raw_bytes),
                "raw_output_sha256": output_sha256,
                "raw_output_retained": True,
                "raw_output_truncated": False,
                "warnings": warnings,
                "structured_parse": (
                    dict(legacy_parse) if isinstance(legacy_parse, Mapping) else None
                ),
                "parser_version": ADVISOR_SOURCE_PARSER_VERSION,
            }
            if (
                consultation_type == "yara_draft"
                and refs_match
                and isinstance(legacy_parse, Mapping)
            ):
                advisor_status = str(legacy_parse.get("status", "partial"))
                canonicalization_eligible = (
                    legacy_parse.get("canonicalization_eligible", legacy_parse.get("usable"))
                    is True
                )
                usable = bool(advisory_text.strip())
                parsed_output = {
                    **dict(legacy_parse),
                    "advisor_status": advisor_status,
                    "structured_usable": canonicalization_eligible,
                    "canonicalization_eligible": canonicalization_eligible,
                    "usable": usable,
                    "advisory_text": "[UNTRUSTED ADVISORY]\n" + advisory_text,
                    "raw_output": advisory_text,
                    "raw_output_bytes": len(raw_bytes),
                    "raw_output_sha256": output_sha256,
                    "raw_output_retained": True,
                    "raw_output_truncated": False,
                    "raw_output_redacted": bool(redacted_count),
                    "output_sha256": output_sha256,
                    "parser_version": ADVISOR_SOURCE_PARSER_VERSION,
                    "bridge_provenance": {
                        **dict(cast(Mapping[str, Any], bridge_provenance)),
                        "bridge_invocation_id": invocation_id,
                        "input_refs": normalized_refs,
                        "output_sha256": output_sha256,
                        "measurement_catalog": persisted.get("measurement_catalog"),
                    },
                }
                appended_payload = {
                    "schema": "operator-advisor-call.v1",
                    "advisor_response_schema": ADVISOR_RESPONSE_SCHEMA_V3,
                    "consultation_type": consultation_type,
                    "advisor_status": advisor_status,
                    "bridge_invocation_id": invocation_id,
                    "bridge_invocation_id_kind": persisted.get(
                        "bridge_invocation_id_kind", "conversation_turn"
                    ),
                    "idempotency_key": persisted.get("idempotency_key"),
                    "input_sha256": persisted.get("input_sha256"),
                    "input_refs": normalized_refs,
                    "input_observation_refs": input_observation_refs,
                    "input_source_refs": input_source_refs,
                    "output_sha256": output_sha256,
                    "provider_usage": persisted.get("provider_usage", {}),
                    "measurement_catalog": persisted.get("measurement_catalog"),
                    "bridge_turns_consumed": 0,
                    "reparsed_from_observation_id": str(original.id),
                    "parser_version": ADVISOR_SOURCE_PARSER_VERSION,
                    "output": parsed_output,
                }
                try:
                    reparsed_observation = await self._recorder.record_json(
                        investigation_id=context.investigation_id,
                        kind=EvidenceKind.OTHER,
                        payload=appended_payload,
                        source=ADVISOR_TOOL_NAME,
                        source_version=ADVISOR_SOURCE_PARSER_VERSION,
                        object_type="advisor_call",
                        object_id=consultation_type,
                        limitations=(
                            "Reparse local d'une sortie Bridge persistée; aucune nouvelle "
                            "consultation n'a été soumise.",
                            "La sortie reste non fiable et ne modifie pas le corpus de règles.",
                        ),
                        invocation_ref=original.invocation_ref,
                        idempotency_key=(
                            f"advisor-reparse:{original.id}:{ADVISOR_SOURCE_PARSER_VERSION}"
                        ),
                    )
                except Exception as exc:
                    return ToolResult(
                        ToolInvocationStatus.NEEDS_REVIEW,
                        error_code="advisor_reparse_persistence_uncertain",
                        exception_class=type(exc).__name__,
                    )
                return ToolResult(
                    ToolInvocationStatus.SUCCEEDED
                    if canonicalization_eligible
                    else ToolInvocationStatus.PARTIAL,
                    observation_refs=(original.id, reparsed_observation.id),
                    output={
                        "advisor_status": advisor_status,
                        "reparsed_from_observation_id": str(original.id),
                        "bridge_observation_id": str(reparsed_observation.id),
                        "bridge_invocation_id": invocation_id,
                        "output_sha256": output_sha256,
                        "parser_version": ADVISOR_SOURCE_PARSER_VERSION,
                        "usable": usable,
                        "structured_usable": canonicalization_eligible,
                        "canonicalization_eligible": canonicalization_eligible,
                        "warnings": parsed_output.get("warnings", []),
                        "consultation_type": consultation_type,
                        "output": parsed_output,
                        "bridge_turns_consumed": 0,
                        "new_observation_written": True,
                        "canonical_promotion": False,
                    },
                    message=(
                        "La sortie Bridge YARA persistée a été reparsée localement en v3 sans "
                        "nouvel appel Bridge."
                    ),
                )
            return ToolResult(
                ToolInvocationStatus.PARTIAL,
                observation_refs=(original.id,),
                output={
                    "advisor_status": "partial",
                    "reparsed_from_observation_id": str(original.id),
                    "bridge_invocation_id": invocation_id,
                    "output_sha256": output_sha256,
                    "parser_version": ADVISOR_SOURCE_PARSER_VERSION,
                    "usable": bool(advisory_text.strip())
                    if consultation_type in {"yara_draft", "suricata_draft"}
                    else False,
                    "structured_usable": False,
                    "canonicalization_eligible": False,
                    "warnings": warnings,
                    "consultation_type": consultation_type,
                    "output": legacy_output,
                    "bridge_turns_consumed": 0,
                    "new_observation_written": False,
                    "canonical_promotion": False,
                },
                message=(
                    "La sortie Bridge historique est restituée comme résultat consultatif "
                    "non fiable."
                ),
            )
        raw_reparse_context = persisted.get("reparse_context")
        if not isinstance(raw_reparse_context, Mapping):
            return ToolResult(
                ToolInvocationStatus.PARTIAL,
                error_code="legacy_context_unavailable",
                output={
                    "status": "legacy_context_unavailable",
                    "reparsed_from_observation_id": str(original.id),
                    "output_sha256": output_sha256,
                    "bridge_turns_consumed": 0,
                    "new_observation_written": False,
                },
            )
        if raw_reparse_context.get("transmitted_refs") != normalized_refs:
            return ToolResult(
                ToolInvocationStatus.FAILED,
                error_code="advisor_reparse_context_refs_invalid",
            )
        if consultation_type == "suricata_draft":
            network_facts = raw_reparse_context.get("network_facts")
            if not isinstance(network_facts, list) or not network_facts:
                return ToolResult(
                    ToolInvocationStatus.FAILED,
                    error_code="advisor_reparse_context_unavailable",
                )
            observation_refs = {
                (item["id"], item["sha256"])
                for item in normalized_refs
                if item["kind"] == "observation"
            }
            seen_fact_ids: set[str] = set()
            for fact in network_facts:
                if not isinstance(fact, Mapping):
                    return ToolResult(
                        ToolInvocationStatus.FAILED,
                        error_code="advisor_reparse_context_unavailable",
                    )
                fact_id = fact.get("fact_id")
                evidence_id = fact.get("evidence_id")
                observation_sha256 = fact.get("observation_sha256")
                field = fact.get("field")
                value = fact.get("value")
                if (
                    not isinstance(fact_id, str)
                    or not fact_id.strip()
                    or fact_id in seen_fact_ids
                    or not isinstance(evidence_id, str)
                    or not evidence_id.strip()
                    or not isinstance(observation_sha256, str)
                    or re.fullmatch(r"[0-9a-f]{64}", observation_sha256) is None
                    or not isinstance(field, str)
                    or not field.strip()
                    or not isinstance(value, str)
                    or not value.strip()
                ):
                    return ToolResult(
                        ToolInvocationStatus.FAILED,
                        error_code="advisor_reparse_context_unavailable",
                    )
                if (evidence_id, observation_sha256) not in observation_refs:
                    return ToolResult(
                        ToolInvocationStatus.FAILED,
                        error_code="advisor_reparse_context_refs_invalid",
                    )
                seen_fact_ids.add(fact_id)
            prompt_data = dict(raw_reparse_context)
        elif consultation_type == "yara_draft":
            prompt_data = dict(raw_reparse_context)
        else:
            prompt_data = dict(raw_reparse_context)
        parsed = parse_advisor_semantic_response(
            raw_text,
            consultation_type=consultation_type,
            prompt_data=prompt_data,
            operational_secret_values=configured_operational_secret_values(self._settings),
        )
        if parsed.get("status") in {"invalid", "ambiguous"}:
            return ToolResult(
                ToolInvocationStatus.NEEDS_REVIEW,
                error_code=f"advisor_reparse_{parsed['status']}",
                output={
                    **parsed,
                    "reparsed_from_observation_id": str(original.id),
                    "output_sha256": output_sha256,
                    "bridge_turns_consumed": 0,
                    "new_observation_written": False,
                },
            )
        usable = parsed.get("usable") is True
        advisor_status = str(parsed.get("status", "invalid"))
        parsed_output = {
            **dict(parsed),
            "advisor_status": advisor_status,
            "consultation_type": consultation_type,
            "output_sha256": output_sha256,
            "untrusted": True,
            "usable": usable,
            "parser_version": ADVISOR_SOURCE_PARSER_VERSION_V4,
            "bridge_provenance": {
                "bridge_invocation_id": invocation_id,
                "bridge_invocation_id_kind": persisted.get(
                    "bridge_invocation_id_kind", "conversation_turn"
                ),
                "idempotency_key": persisted.get("idempotency_key"),
                "input_sha256": persisted.get("input_sha256"),
                "input_refs": normalized_refs,
                "output_sha256": output_sha256,
                "provider_usage": persisted.get("provider_usage", {}),
                "measurement_catalog": persisted.get("measurement_catalog"),
                "dossier_manifest": (
                    list(prompt_data.get("dossier_manifest", ()))
                    if isinstance(prompt_data.get("dossier_manifest"), (list, tuple))
                    else []
                ),
            },
        }
        appended_payload = {
            "schema": "operator-advisor-call.v1",
            "advisor_response_schema": ADVISOR_RESPONSE_SCHEMA_V4,
            "consultation_type": consultation_type,
            "advisor_status": parsed_output["advisor_status"],
            "bridge_invocation_id": invocation_id,
            "bridge_invocation_id_kind": parsed_output["bridge_provenance"][
                "bridge_invocation_id_kind"
            ],
            "idempotency_key": persisted.get("idempotency_key"),
            "input_sha256": persisted.get("input_sha256"),
            "input_refs": normalized_refs,
            "input_observation_refs": list(
                dict.fromkeys(
                    [
                        *input_observation_refs,
                        str(original.id),
                    ]
                )
            ),
            "input_source_refs": input_source_refs,
            "output_sha256": output_sha256,
            "provider_usage": persisted.get("provider_usage", {}),
            "measurement_catalog": persisted.get("measurement_catalog"),
            "bridge_turns_consumed": 0,
            "reparsed_from_observation_id": str(original.id),
            "parser_version": ADVISOR_SOURCE_PARSER_VERSION_V4,
            "output": parsed_output,
        }
        if consultation_type == "review_text":
            review_units = persisted.get("review_units")
            if isinstance(review_units, list):
                appended_payload["review_units"] = review_units
            reviewed_text_sha256 = persisted.get("reviewed_text_sha256")
            if isinstance(reviewed_text_sha256, str):
                appended_payload["reviewed_text_sha256"] = reviewed_text_sha256
            review_target = persisted.get("review_target")
            if isinstance(review_target, Mapping):
                appended_payload["review_target"] = dict(review_target)
        try:
            reparsed_observation = await self._recorder.record_json(
                investigation_id=context.investigation_id,
                kind=EvidenceKind.OTHER,
                payload=appended_payload,
                source=ADVISOR_TOOL_NAME,
                source_version=ADVISOR_SOURCE_PARSER_VERSION_V4,
                object_type="advisor_call",
                object_id=consultation_type,
                limitations=(
                    "Reparse local d'une sortie Bridge persistée; aucune nouvelle consultation "
                    "n'a été soumise.",
                    "La sortie reste non fiable et ne modifie pas le corpus de règles.",
                ),
                invocation_ref=original.invocation_ref,
                idempotency_key=(
                    f"advisor-reparse:{original.id}:{ADVISOR_SOURCE_PARSER_VERSION_V4}"
                ),
            )
        except Exception as exc:
            return ToolResult(
                ToolInvocationStatus.NEEDS_REVIEW,
                error_code="advisor_reparse_persistence_uncertain",
                exception_class=type(exc).__name__,
            )
        status = ToolInvocationStatus.SUCCEEDED if usable else ToolInvocationStatus.PARTIAL
        return ToolResult(
            status,
            observation_refs=(original.id, reparsed_observation.id),
            output={
                "advisor_status": parsed_output["advisor_status"],
                "reparsed_from_observation_id": str(original.id),
                "bridge_observation_id": str(reparsed_observation.id),
                "bridge_invocation_id": invocation_id,
                "output_sha256": output_sha256,
                "parser_version": ADVISOR_SOURCE_PARSER_VERSION_V4,
                "usable": usable,
                "warnings": parsed_output.get("warnings", []),
                "consultation_type": consultation_type,
                "output": parsed_output,
            },
            message="La sortie Bridge persistée a été reparsée sans nouvel appel Bridge.",
        )


def register_advisor_reparse_tool(
    registry: ToolRegistry,
    *,
    adapter: ReparsePersistedAdvisorOutputTool,
) -> None:
    registry.register(
        ToolDefinition(
            name=ADVISOR_REPARSE_TOOL_NAME,
            schema_version=ADVISOR_REPARSE_SCHEMA_VERSION,
            input_schema={
                "type": "object",
                "properties": {
                    "observation_id": {
                        "type": "string",
                        "pattern": (
                            r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
                        ),
                    },
                    "parser_version": {
                        "type": "string",
                        "enum": [
                            ADVISOR_SOURCE_PARSER_VERSION,
                            ADVISOR_SOURCE_PARSER_VERSION_V4,
                        ],
                    },
                },
                "required": ["observation_id"],
                "additionalProperties": False,
            },
            effect=ToolEffect.LOCAL_COMPUTE,
            cost_model={},
            confidentiality=ToolConfidentiality.CONFIDENTIAL,
            limitations=(
                "Relit une sortie advisor persistée après vérification SHA-256; "
                "ne contacte pas Bridge.",
                "Ajoute une observation versionnée sans modifier l'observation d'origine.",
            ),
            capability_key="advisor.reparse",
        ),
        adapter,
    )


def _compact_advisor_data(data: dict[str, Any], consultation_type: str) -> dict[str, Any]:
    del consultation_type
    compact = dict(data)
    compact["truncation"] = dict(compact.get("truncation", {}))
    return compact


def _missing_revision_aliases(prompt_data: Mapping[str, Any], dossier: AdvisorDossier) -> list[str]:
    revision = prompt_data.get("revision_target")
    if not isinstance(revision, Mapping):
        return []
    refs = revision.get("references", ())
    if not isinstance(refs, (list, tuple)):
        return []
    missing: list[str] = []
    for reference in refs:
        if not isinstance(reference, Mapping):
            continue
        old_alias = reference.get("old_alias")
        canonical_kind = reference.get("kind")
        canonical_id = reference.get("id")
        if not isinstance(old_alias, str):
            continue
        if reference.get("resolved") is False:
            # The source dossier could not resolve this alias. It stays in the
            # correction table as explicitly non-verifiable; no current-dossier
            # identity exists to require.
            continue
        if canonical_kind not in {"finding", "observation"} or not isinstance(canonical_id, str):
            continue
        if not any(
            item.get("kind") == canonical_kind and item.get("id") == canonical_id
            for item in dossier.manifest
        ):
            missing.append(old_alias)
    return list(dict.fromkeys(missing))


def _fit_advisor_prompt(
    consultation_type: str,
    raw_data: Mapping[str, Any],
    *,
    dossier: AdvisorDossier | None = None,
) -> str:
    data = dict(raw_data)
    truncation = raw_data.get("truncation", {})
    data["truncation"] = dict(truncation) if isinstance(truncation, Mapping) else {}
    prompt = render_advisor_prompt(consultation_type, data, dossier=dossier)
    if isinstance(raw_data, dict):
        raw_data["truncation"] = dict(data.get("truncation", {}))
    return prompt


def _critical_prompt_data_was_truncated(
    consultation_type: str, prompt_data: Mapping[str, Any]
) -> bool:
    truncation = prompt_data.get("truncation", {})
    if not isinstance(truncation, Mapping):
        return True
    required = {
        "draft_text": {"assertions", "evidence"},
        "yara_draft": {"measurements"},
        "suricata_draft": {"network_facts"},
        "figure_plan": {"evidence", "findings", "measured_facts"},
        "pivot_strategy": {"measurements"},
    }.get(consultation_type, set())
    if consultation_type == "review_text":
        required = {
            "units" if "units" in prompt_data else "review_text",
            "evidence",
            "findings",
            "measured_facts",
        }
    if consultation_type == "draft_text":
        required = set(required) | {"findings", "measured_facts"}
    if consultation_type in _TYPED_CONSULTATION_TYPES - {"review_text"}:
        required = set(required) | {"measurements"}
    return bool(truncation.get("brief")) or any(truncation.get(item) for item in required)


def _validate_editorial_unit_targets(
    units: list[Any] | tuple[Any, ...],
    *,
    valid_targets: tuple[dict[str, Any], ...] | None = None,
) -> None:
    seen: set[str] = set()
    seen_targets: set[tuple[Any, Any, Any]] = set()
    valid_unit_targets = (
        {
            (target["block_type"], target["form"], target["anchor"])
            for target in valid_targets
            if target.get("request_shape") == "units"
        }
        if valid_targets is not None
        else None
    )
    for unit in units:
        if not isinstance(unit, Mapping):
            raise _AdvisorInputValidationError(
                "editorial_unit_invalid",
                valid_targets=valid_targets or (),
            )
        unit_id = unit.get("id")
        form = unit.get("form")
        anchor = unit.get("anchor")
        block_type = unit.get("block_type")
        if (
            not isinstance(unit_id, str)
            or re.fullmatch(r"U[1-9][0-9]*", unit_id) is None
            or unit_id in seen
            or form not in {"body", "analyst_note"}
            or block_type
            not in {
                item.value
                for item in OpinionBlockType
                if item is not OpinionBlockType.ANALYST_OBSERVATIONS
            }
            or (form == "body" and anchor is not None)
            or (
                form == "analyst_note"
                and (
                    not isinstance(anchor, str)
                    or re.fullmatch(r"[a-z][a-z0-9:_-]{0,127}", anchor) is None
                )
            )
        ):
            raise _AdvisorInputValidationError(
                "editorial_unit_target_invalid",
                valid_targets=valid_targets or (),
            )
        target = (block_type, form, anchor)
        if valid_unit_targets is not None and target not in valid_unit_targets:
            raise _AdvisorInputValidationError(
                "editorial_unit_target_invalid",
                valid_targets=valid_targets or (),
            )
        if target in seen_targets:
            raise _AdvisorInputValidationError(
                "editorial_unit_target_duplicate",
                valid_targets=valid_targets or (),
            )
        seen.add(unit_id)
        seen_targets.add(target)


def _unit_assertion_references(
    units: object,
    *,
    warnings: list[dict[str, str]] | None = None,
    field: str = "units.assertions",
    require_target_fields: bool = False,
) -> list[dict[str, str]]:
    """Extract only well-formed canonical refs from optional draft annotations."""

    def warn() -> None:
        if warnings is None:
            return
        item = {
            "field": field,
            "code": "optional_draft_assertion_ignored",
            "detail_safe": "A malformed optional assertion or reference was omitted.",
        }
        if item not in warnings:
            warnings.append(item)

    if not isinstance(units, (list, tuple)):
        return []
    allowed_kinds = {"observation", "finding", "article", "measurement"}
    references: dict[tuple[str, str], dict[str, str]] = {}
    for unit in units:
        if not isinstance(unit, Mapping):
            continue
        assertions = unit.get("assertions", ())
        if not isinstance(assertions, (list, tuple)):
            if "assertions" in unit and assertions is not None:
                warn()
            continue
        for assertion in assertions:
            if not isinstance(assertion, Mapping):
                warn()
                continue
            assertion_id = assertion.get("id")
            text = assertion.get("text")
            nature = assertion.get("nature")
            if (
                not isinstance(assertion_id, str)
                or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", assertion_id) is None
                or not isinstance(text, str)
                or not text.strip()
                or nature not in {"article", "analyse", "deduction", "contradiction", "insuffisant"}
            ):
                warn()
                continue
            if require_target_fields and (
                assertion.get("block_type")
                not in {
                    kind.value
                    for kind in OpinionBlockType
                    if kind is not OpinionBlockType.ANALYST_OBSERVATIONS
                }
                or assertion.get("form") not in {"body", "analyst_note"}
                or (assertion.get("form") == "body" and assertion.get("anchor") is not None)
                or (
                    assertion.get("form") == "analyst_note"
                    and not isinstance(assertion.get("anchor"), str)
                )
            ):
                warn()
                continue
            target_mismatch = any(
                key in assertion and assertion[key] != unit.get(key)
                for key in ("block_type", "form", "anchor")
                if key in unit
            )
            if target_mismatch:
                warn()
                continue
            raw_refs = assertion.get("refs", ())
            if not isinstance(raw_refs, (list, tuple)) or not raw_refs:
                warn()
                continue
            parsed_refs: list[tuple[str, str, str | None]] = []
            valid_assertion = True
            for raw_ref in raw_refs:
                if not isinstance(raw_ref, Mapping):
                    valid_assertion = False
                    break
                kind = raw_ref.get("kind")
                if kind not in allowed_kinds:
                    valid_assertion = False
                    break
                raw_identifier = raw_ref.get("id")
                if not isinstance(raw_identifier, (str, UUID)) or not str(raw_identifier).strip():
                    valid_assertion = False
                    break
                identifier = str(raw_identifier)
                if kind in {"observation", "finding"}:
                    try:
                        identifier = str(UUID(identifier))
                    except ValueError:
                        valid_assertion = False
                        break
                declared_sha256 = raw_ref.get("sha256")
                if declared_sha256 is not None and (
                    not isinstance(declared_sha256, str)
                    or re.fullmatch(r"[0-9a-f]{64}", declared_sha256) is None
                ):
                    valid_assertion = False
                    break
                parsed_refs.append(
                    (
                        str(kind),
                        identifier,
                        declared_sha256 if isinstance(declared_sha256, str) else None,
                    )
                )
            if not valid_assertion:
                warn()
                continue
            for kind, identifier, declared_sha256 in parsed_refs:
                key = (str(kind), identifier)
                previous = references.get(key)
                if previous is not None:
                    previous_sha256 = previous.get("sha256")
                    if (
                        previous_sha256 is not None
                        and declared_sha256 is not None
                        and previous_sha256 != declared_sha256
                    ):
                        warn()
                        continue
                    if previous_sha256 is None and declared_sha256 is not None:
                        previous["sha256"] = declared_sha256
                    continue
                reference = {"kind": str(kind), "id": identifier}
                if isinstance(declared_sha256, str):
                    reference["sha256"] = declared_sha256
                references[key] = reference
    return list(references.values())


def _opinion_review_targets(opinion: Any) -> tuple[dict[str, Any], ...]:
    targets: list[dict[str, Any]] = []
    for source_block in getattr(opinion, "blocks", ()):
        block_type = getattr(source_block, "block_type", None)
        if block_type in {
            OpinionBlockType.ANALYST_OBSERVATIONS,
            OpinionBlockType.IMPLANT_MATERIALS,
        }:
            if block_type is OpinionBlockType.ANALYST_OBSERVATIONS:
                continue
            block = getattr(opinion, "implant_materials_section", None)
            if block is None:
                continue
            block_type = getattr(block, "block_type", block_type)
        title = getattr(block_type, "value", str(block_type))
        targets.append(
            {
                "block_type": title,
                "form": "body",
                "anchor": None,
                "title": title,
                "request_shape": "units",
            }
        )
    implant_section = getattr(opinion, "implant_materials_section", None)
    implant_materials = tuple(getattr(opinion, "implant_materials", ()))
    if (implant_section is not None or implant_materials) and not any(
        target["block_type"] == OpinionBlockType.IMPLANT_MATERIALS.value
        and target["form"] == "body"
        for target in targets
    ):
        targets.append(
            {
                "block_type": OpinionBlockType.IMPLANT_MATERIALS.value,
                "form": "body",
                "anchor": None,
                "title": OpinionBlockType.IMPLANT_MATERIALS.value,
                "request_shape": "units",
            }
        )
    for note in getattr(opinion, "observations", ()):
        note_block_type = getattr(note, "bridge_block_type", None)
        targets.append(
            {
                "block_type": (
                    getattr(note_block_type, "value", None) if note_block_type is not None else None
                ),
                "form": "analyst_note",
                "anchor": getattr(note, "anchor", None),
                "title": (
                    getattr(note_block_type, "value", "analyst_observations")
                    if note_block_type is not None
                    else "analyst_observations"
                ),
                "request_shape": "units" if note_block_type is not None else "top_level",
            }
        )
    return tuple(targets)


def _format_opinion_review_target(target: Mapping[str, Any]) -> str:
    block_type = target.get("block_type") or "untyped analyst note"
    anchor = target.get("anchor")
    anchor_text = "null" if anchor is None else str(anchor)
    target_text = f"{block_type}/{target.get('form')} (anchor={anchor_text})"
    if target.get("request_shape") == "top_level":
        return target_text + " [top-level selectors]"
    return target_text


def _redact_advisor_payload(
    value: Any, *, settings: Settings | None = None
) -> tuple[Any, tuple[PublicationSecretFinding, ...]]:
    return redact_operational_secrets_with_findings(
        value, settings=settings, include_host_paths=False
    )


_ADVISOR_SECRET_CONTENT_KEYS = frozenset(
    {"body", "content", "payload", "text", "raw", "raw_bytes", "bytes", "base64", "excerpt"}
)
_ADVISOR_SECRET_LISTS = {
    "evidence": ("observation", "evidence_id"),
    "samples": ("sample", "sample_sha256"),
    "measured_facts": ("measurement", "measurement_id"),
    "findings": ("finding", "finding_id"),
    "candidate_rules": ("rule", "rule_id"),
    "article_passages": ("article", "claim_id"),
}


def _disclosure_label_values(source: Any) -> dict[str, Any]:
    disclosure = getattr(source, "disclosure", source)
    tlp = getattr(disclosure, "tlp", None)
    if tlp is None:
        tlp = getattr(source, "tlp", None)
    tlp = getattr(tlp, "value", tlp)
    external_llm_allowed = getattr(disclosure, "external_llm_allowed", None)
    if external_llm_allowed is None:
        external_llm_allowed = getattr(source, "external_llm_allowed", None)
    do_not_submit = getattr(disclosure, "do_not_submit", None)
    if do_not_submit is None:
        do_not_submit = getattr(source, "do_not_submit", None)
    license_restriction = getattr(source, "license_restriction", None)
    return {
        "tlp": tlp if isinstance(tlp, str) or tlp is None else str(tlp),
        "external_llm_allowed": (
            external_llm_allowed if isinstance(external_llm_allowed, bool) else None
        ),
        "do_not_submit": do_not_submit if isinstance(do_not_submit, bool) else None,
        "license_restricted": bool(str(license_restriction or "").strip()),
    }


def _advisor_disclosure_audit(
    policy: Any,
    *,
    snapshot: Any,
    envelope: Any,
    prompt_data: Mapping[str, Any],
) -> dict[str, Any]:
    samples = [
        {
            "sample_sha256": item.get("sha256"),
            "sample_id": item.get("sample_id"),
            "association_id": item.get("association_id"),
            "labels": {
                key: item.get(key)
                for key in (
                    "tlp",
                    "external_llm_allowed",
                    "do_not_submit",
                    "license_restricted",
                    "association_status",
                )
                if key in item
            },
        }
        for item in prompt_data.get("samples", ())
        if isinstance(item, Mapping)
    ]
    return {
        "profile": policy.profile,
        "origin_labels": {
            "article": _disclosure_label_values(snapshot),
            "envelope": _disclosure_label_values(envelope),
            "samples": samples,
        },
    }


def _advisor_redaction_marker(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("[clé masquée]", "[redacted-autowork-credential]")
    if isinstance(value, Mapping):
        return {key: _advisor_redaction_marker(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_advisor_redaction_marker(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_advisor_redaction_marker(item) for item in value)
    return value


def _advisor_scrub_encoded_leaves(value: Any, *, settings: Settings | None) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _advisor_scrub_encoded_leaves(item, settings=settings)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_advisor_scrub_encoded_leaves(item, settings=settings) for item in value]
    if isinstance(value, tuple):
        return tuple(_advisor_scrub_encoded_leaves(item, settings=settings) for item in value)
    if isinstance(value, str | bytes | bytearray | memoryview):
        if _contains_encoded_operational_secrets(value, settings=settings):
            return "[redacted-autowork-credential]"
    return value


def _sanitize_advisor_prompt_secrets(
    prompt_data: Mapping[str, Any],
    *,
    explicit_reference_ids: frozenset[str],
    settings: Settings | None,
) -> tuple[dict[str, Any], tuple[PublicationSecretFinding, ...], list[dict[str, str]]]:
    """Omit secret-bearing automatic evidence and redact cited evidence in place."""
    cleaned = dict(prompt_data)
    omissions = [
        dict(item) for item in cleaned.get("_advisor_omissions", ()) if isinstance(item, Mapping)
    ]
    findings: dict[tuple[str, str], PublicationSecretFinding] = {}

    for section, (kind, id_key) in _ADVISOR_SECRET_LISTS.items():
        rows = cleaned.get(section)
        if not isinstance(rows, (list, tuple)):
            continue
        retained: list[Any] = []
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                retained.append(row)
                continue
            encoded = _contains_encoded_operational_secrets(row, settings=settings)
            redacted_row, direct = _redact_advisor_payload(row, settings=settings)
            if not encoded and not direct:
                retained.append(row)
                continue
            identifier_value = row.get(id_key)
            if not isinstance(identifier_value, str):
                identifier_value = row.get("id") or row.get("sha256") or f"{section}:{index}"
            identifier = str(identifier_value)
            explicitly_cited = (section == "evidence" and identifier in explicit_reference_ids) or (
                section == "measured_facts"
                and str(row.get("evidence_id", "")) in explicit_reference_ids
            )
            if explicitly_cited:
                for item in (*encoded, *direct):
                    findings[(item.location, item.secret_type)] = item
                cited_row = dict(redacted_row) if isinstance(redacted_row, Mapping) else {}
                if encoded:
                    cited_row = _redact_encoded_advisor_content(
                        cited_row,
                        settings=settings,
                    )
                retained.append(cited_row)
                continue
            omissions.append(
                {
                    "kind": kind,
                    "id": identifier,
                    "reason": "autowork_credential_or_signed_url",
                }
            )
        cleaned[section] = retained

    redacted, direct = _redact_advisor_payload(cleaned, settings=settings)
    for item in direct:
        findings[(item.location, item.secret_type)] = item
    safe = _advisor_redaction_marker(redacted)
    safe = _advisor_scrub_encoded_leaves(safe, settings=settings)
    if omissions:
        safe["_advisor_omissions"] = omissions
    return safe, tuple(findings.values()), omissions


def _redact_encoded_advisor_content(
    value: Any,
    *,
    settings: Settings | None,
    encoding: str | None = None,
) -> Any:
    """Decode encoded evidence strings so only secret fragments are redacted."""
    if isinstance(value, Mapping):
        declared = value.get("encoding", value.get("kind"))
        current_encoding = declared.casefold() if isinstance(declared, str) else encoding
        cleaned: dict[Any, Any] = {}
        for key, child in value.items():
            key_name = str(key).casefold()
            if key_name == "encoding":
                cleaned[key] = child
                continue
            child_encoding = current_encoding
            if "base64" in key_name:
                child_encoding = "base64"
            elif "hex" in key_name:
                child_encoding = "hex"
            elif "byte" in key_name or "raw" in key_name:
                child_encoding = "bytes"
            cleaned[key] = _redact_encoded_advisor_content(
                child,
                settings=settings,
                encoding=child_encoding,
            )
        return cleaned
    if isinstance(value, list | tuple) and encoding in {"bytes", "raw_bytes"}:
        if value and all(type(item) is int and 0 <= item <= 255 for item in value):
            return _redact_encoded_advisor_content(bytes(value), settings=settings)
        return [
            _redact_encoded_advisor_content(item, settings=settings, encoding=encoding)
            for item in value
        ]
    if isinstance(value, bytes | bytearray | memoryview):
        raw = bytes(value)
        for candidate_encoding in ("utf-8", "utf-16le", "utf-16be", "latin-1"):
            decoded = raw.decode(candidate_encoding, errors="ignore")
            redacted, findings = _redact_advisor_payload(decoded, settings=settings)
            if findings:
                return redacted
        return value
    if isinstance(value, str) and encoding in {"base64", "hex", "bytes", "raw_bytes"}:
        try:
            decoded_bytes = (
                base64.b64decode(re.sub(r"\s+", "", value), validate=True)
                if encoding == "base64"
                else bytes.fromhex(re.sub(r"\s+", "", value))
                if encoding == "hex"
                else value.encode("latin-1")
            )
        except (ValueError, binascii.Error, UnicodeEncodeError):
            return value
        redacted = _redact_encoded_advisor_content(decoded_bytes, settings=settings)
        return redacted.decode("latin-1") if isinstance(redacted, bytes) else redacted
    return value


def _contains_advisor_redaction_marker(value: Any) -> bool:
    if isinstance(value, str):
        return "[redacted-autowork-credential]" in value
    if isinstance(value, Mapping):
        return any(_contains_advisor_redaction_marker(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_advisor_redaction_marker(item) for item in value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return b"[redacted-autowork-credential]" in bytes(value)
    return False


def _marked_secret_field_survives(value: Any, *, settings: Settings | None = None) -> bool:
    def restore_guard_marker(item: Any) -> Any:
        if isinstance(item, str):
            return item.replace("[redacted-autowork-credential]", "[clé masquée]")
        if isinstance(item, Mapping):
            return {key: restore_guard_marker(child) for key, child in item.items()}
        if isinstance(item, list):
            return [restore_guard_marker(child) for child in item]
        if isinstance(item, tuple):
            return tuple(restore_guard_marker(child) for child in item)
        if isinstance(item, bytes):
            return item.replace(b"[redacted-autowork-credential]", "[clé masquée]".encode())
        if isinstance(item, bytearray):
            return bytearray(restore_guard_marker(bytes(item)))
        return item

    return contains_operational_secrets(
        restore_guard_marker(value), settings=settings, include_host_paths=False
    )


def _contains_encoded_operational_secrets(
    value: Any, *, settings: Settings | None = None
) -> tuple[PublicationSecretFinding, ...]:
    """Detect actual AutoWork credentials and signed URLs inside byte encodings.

    Only byte values explicitly represented as bytes, hex, or Base64 are
    decoded. CTI tokens and other ordinary evidence remain eligible for
    disclosure under the surrounding consultation authorization.
    """

    def decode_hex_fragment(text: str) -> bytes | None:
        compact = re.sub(r"\s+", "", text)
        if compact and len(compact) % 2 == 0 and re.fullmatch(r"(?i)[0-9a-f]+", compact):
            try:
                return bytes.fromhex(compact)
            except ValueError:
                return None
        chunks: list[str] = []
        for line in text.splitlines():
            data = line.split("|", 1)[0]
            data = re.sub(r"^\s*(?:0x)?[0-9a-f]{4,16}:\s*", "", data, flags=re.IGNORECASE)
            tokens = re.findall(r"(?i)\b[0-9a-f]{2,}\b", data)
            if tokens and all(len(token) % 2 == 0 for token in tokens):
                chunks.extend(tokens)
        if not chunks:
            return None
        try:
            return bytes.fromhex(" ".join(chunks))
        except ValueError:
            return None

    def decoded_fragments(
        item: Any,
        *,
        path: tuple[JsonPathKey | int, ...] = (),
        inherited_encoding: str | None = None,
    ) -> Sequence[tuple[bytes, tuple[JsonPathKey | int, ...]]]:
        if isinstance(item, bytes | bytearray | memoryview):
            return ((bytes(item), path),)
        if isinstance(item, Mapping):
            encoding_value = item.get("encoding", item.get("kind"))
            if encoding_value is None:
                encoding_value = item.get("kind")
            encoding = (
                encoding_value.casefold() if isinstance(encoding_value, str) else inherited_encoding
            )
            found: list[tuple[bytes, tuple[JsonPathKey | int, ...]]] = []
            for key_index, (raw_key, child) in enumerate(item.items()):
                found.extend(
                    decoded_fragments(
                        child,
                        path=(*path, JsonPathKey(str(raw_key), key_index)),
                        inherited_encoding=encoding,
                    )
                )
            return tuple(found)
        if isinstance(item, (list, tuple)):
            if (
                path
                and any("byte" in str(part) or "raw" in str(part) for part in path)
                and all(type(element) is int and 0 <= element <= 255 for element in item)
            ):
                return ((bytes(item), path),)
            return tuple(
                candidate
                for index, child in enumerate(item)
                for candidate in decoded_fragments(
                    child, path=(*path, index), inherited_encoding=inherited_encoding
                )
            )
        if not isinstance(item, str):
            return ()
        names = (*map(str, path), inherited_encoding or "")
        normalized = " ".join(names).casefold()
        compact = re.sub(r"\s+", "", item)
        if "hex" in normalized or "hexdump" in normalized or "byte" in normalized:
            decoded_hex = decode_hex_fragment(item)
            if decoded_hex is not None:
                return ((decoded_hex, path),)
        if "base64" in normalized or "byte" in normalized:
            try:
                return ((base64.b64decode(compact, validate=True), path),)
            except (ValueError, binascii.Error):
                return ()
        return ()

    text_encodings = ("utf-8", "utf-16le", "utf-16be", "latin-1")
    findings: list[PublicationSecretFinding] = []
    for fragment, path in decoded_fragments(value):
        for encoding in text_encodings:
            decoded_text = fragment.decode(encoding, errors="ignore")
            _cleaned, matches = redact_operational_secrets_with_findings(
                decoded_text, settings=settings, include_host_paths=False
            )
            if matches:
                location = safe_json_path(path, settings=settings)
                findings.extend(
                    PublicationSecretFinding(location, "encoded_credential") for _ in matches
                )
                break
    return tuple(findings)


def _advisor_unit_provenance(
    prompt_data: Mapping[str, Any],
    result: ToolResult,
    *,
    bridge_invocation_id: str | None,
    output_sha256: str | None,
) -> dict[str, dict[str, Any]]:
    units = prompt_data.get("units")
    if not isinstance(units, list):
        review = prompt_data.get("review_text")
        units = [{"unit_id": "U1", **dict(review)}] if isinstance(review, Mapping) else []
    if result.output.get("consultation_type") == "review_text":
        return {
            str(unit.get("unit_id", unit.get("id"))): {
                "bridge_invocation_id": bridge_invocation_id,
                "output_sha256": output_sha256,
                "text_sha256": unit.get("reviewed_text_sha256"),
                "reviewed_text_sha256": unit.get("reviewed_text_sha256"),
                "form": unit.get("form"),
                "block_type": unit.get("block_type"),
                "anchor": unit.get("anchor"),
            }
            for unit in units
            if isinstance(unit, Mapping)
        }
    output_blocks = result.output.get("blocks", ())
    blocks = (
        {
            str(item.get("unit_id")): item
            for item in output_blocks
            if isinstance(item, Mapping) and isinstance(item.get("unit_id"), str)
        }
        if isinstance(output_blocks, (list, tuple))
        else {}
    )
    provenance: dict[str, dict[str, Any]] = {}
    for unit in units:
        if not isinstance(unit, Mapping):
            continue
        unit_id = str(unit.get("id", unit.get("unit_id", "")))
        block = blocks.get(unit_id)
        if block is None:
            continue
        sentences = block.get("sentences", ())
        text = (
            " ".join(
                str(item.get("text"))
                for item in sentences
                if isinstance(item, Mapping) and isinstance(item.get("text"), str)
            )
            if isinstance(sentences, (list, tuple))
            else ""
        )
        if not text:
            continue
        provenance[unit_id] = {
            "bridge_invocation_id": bridge_invocation_id,
            "output_sha256": output_sha256,
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "form": unit.get("form"),
            "block_type": unit.get("block_type"),
            "anchor": unit.get("anchor"),
        }
    return provenance


def _bridge_turns_consumed(submission: TurnSubmission) -> int:
    prior_consumed = int(submission.prior_submission_made)
    if submission.status is TurnSubmissionStatus.BLOCKED:
        return prior_consumed
    if submission.submission_state == "pre_submission":
        return prior_consumed
    if submission.status is TurnSubmissionStatus.NEEDS_REVIEW:
        return max(prior_consumed, 1)
    if submission.status in {
        TurnSubmissionStatus.SUCCEEDED,
    }:
        return prior_consumed + 1
    return prior_consumed + int(
        submission.submission_state
        in {"submission_attempted", "post_submission", "external_state_unknown"}
    )


def _submission_proves_no_execution(submission: TurnSubmission) -> bool:
    return (
        not submission.prior_submission_made
        and submission.submission_state == "pre_submission"
        and _bridge_turns_consumed(submission) == 0
        and submission.status is not TurnSubmissionStatus.SUCCEEDED
        and submission.output_text is None
    )


def _advisor_payload_was_submitted(submission: TurnSubmission) -> bool:
    if submission.prior_submission_made:
        return True
    if (
        submission.status
        in {
            TurnSubmissionStatus.BLOCKED,
            TurnSubmissionStatus.PRE_SUBMISSION_RETRY_EXHAUSTED,
        }
        or submission.submission_state == "pre_submission"
    ):
        return False
    return submission.status is TurnSubmissionStatus.SUCCEEDED or submission.submission_state in {
        "submission_attempted",
        "post_submission",
    }


def _advisor_invocation_stage(submission: TurnSubmission) -> str:
    if submission.prior_submission_made:
        return "submitted"
    if submission.status is TurnSubmissionStatus.BLOCKED:
        return "prevalidation"
    if submission.output_text is not None:
        return "run_confirmed"
    state = submission.submission_state
    if state == "pre_submission":
        return "pretransport_failure"
    code = (submission.error_code or "").casefold()
    if (
        submission.status is TurnSubmissionStatus.NEEDS_REVIEW
        or any(term in code for term in ("timeout", "submission_unknown", "ui_timeout"))
        or state == "external_state_unknown"
    ):
        return "timeout_ambiguous"
    if state in {"submission_attempted", "post_submission"}:
        return "submitted"
    return "submission_failed"


def _extract_partial_json_text_fields(raw: str) -> dict[str, str]:
    """Recover complete prose string fields from an incomplete JSON envelope."""
    recovered: dict[str, str] = {}
    for key in ("summary", "opinion", "text", "answer", "response"):
        match = re.search(
            rf"""["']{key}["']\s*:\s*("(?:\\.|[^"\\])*")""",
            raw,
            re.DOTALL,
        )
        if match is None:
            continue
        try:
            value = json.loads(match.group(1))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(value, str) and value.strip():
            recovered["summary"] = value.strip()
            break
    return recovered


def _advisor_reply_is_readable(raw: str) -> bool:
    text = raw.strip()
    if len(text) < 10 or text.casefold() in {"json", "null", "none", "n/a"}:
        return False
    words = re.findall(r"[\w]+", text)
    return len(words) >= 2 or bool(re.search(r"(?m)^\s*(?:rule|alert)\b", text, re.I))


def _extract_advisor_markdown(raw: str) -> dict[str, list[Any]]:
    sections: list[dict[str, str]] = []
    heading: str | None = None
    content: list[str] = []
    items: list[str] = []
    section_items: list[tuple[str | None, str]] = []

    def flush() -> None:
        if heading is not None:
            section_text = "\n".join(content).strip()
            if section_text:
                sections.append({"heading": heading, "text": section_text})

    for line in raw.splitlines():
        match = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if match is not None:
            flush()
            heading = match.group(1).strip()
            content = []
            continue
        if heading is not None:
            content.append(line)
        item = re.match(r"^\s*(?:\d+[.)]|[-*+])\s+(.+?)\s*$", line)
        if item is not None:
            item_text = item.group(1).strip()
            items.append(item_text)
            section_items.append((heading, item_text))

    flush()
    critiques = [
        item
        for item in sections
        if re.search(r"(?i)(critique|review|analyse|assessment)", item["heading"])
    ]
    warnings = [
        item
        for item in sections
        if re.search(r"(?i)(warning|avertissement|limitation|risk|risque)", item["heading"])
    ]
    pivots = [
        item
        for section_heading, item in section_items
        if section_heading is not None and re.search(r"(?i)pivot", section_heading)
    ]
    return {
        "sections": sections,
        "items": items,
        "pivots": pivots,
        "critiques": critiques,
        "warnings": warnings,
    }


def _mark_rule_advisory_readability(parsed: dict[str, Any], raw_text: str) -> None:
    """Expose archived rule prose to operators without changing parser eligibility."""
    if parsed.get("consultation_type") not in {"yara_draft", "suricata_draft"}:
        return
    canonicalization_eligible = (
        parsed.get("canonicalization_eligible", parsed.get("usable")) is True
    )
    parsed["structured_usable"] = canonicalization_eligible
    parsed["canonicalization_eligible"] = canonicalization_eligible
    parsed["usable"] = bool(raw_text.strip())


def _advisor_response_state(result: ToolResult, submission: TurnSubmission) -> str:
    if submission.output_text is None and (
        submission.status is TurnSubmissionStatus.NEEDS_REVIEW
        or submission.submission_state == "external_state_unknown"
        or submission.prior_submission_made
    ):
        return "submission_ambiguous"
    if submission.output_text is not None:
        if result.output.get("parse_status") in {"partially_parsed", "unparsed"}:
            return "partial_response_received"
        return "response_received"
    if (
        result.output.get("confirmed_non_execution") is True
        or submission.submission_state == "pre_submission"
    ):
        return "pre_send_failure"
    return "response_not_received"


def _advisor_operation_reservation(
    context: ToolExecutionContext, operation_key: str
) -> BudgetReservation | None:
    return next(
        (
            item
            for item in context.budget.reservations
            if item.operation_key == operation_key
            and item.status is BudgetReservationStatus.RESERVED
        ),
        None,
    )


def _advisor_reserved_budget(
    registry: ToolRegistry,
    context: ToolExecutionContext | None = None,
    *,
    reservation_key: str | None = None,
) -> dict[str, int]:
    if context is not None:
        reservation = _advisor_operation_reservation(
            context, reservation_key or context.idempotency_key
        )
        if reservation is not None:
            return {dimension.value: amount for dimension, amount in reservation.amounts.items()}
    try:
        definitions = registry.list_registered()
    except (AttributeError, TypeError):
        return {}
    for definition in definitions:
        if getattr(definition, "name", None) == ADVISOR_TOOL_NAME:
            return {dimension.value: amount for dimension, amount in definition.cost_model.items()}
    return {}


def _advisor_tool_seconds_limit(settings: Any) -> int:
    value = getattr(settings, "investigation_max_tool_seconds", MAX_ADVISOR_TOOL_SECONDS)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 3_600


def _attest_advisor_pre_submission(result: ToolResult) -> ToolResult:
    """Attach typed proof only when advisor code has a zero-turn no-send result."""
    if result.framework_pre_submission_proof is not None:
        return result
    if (
        result.status
        not in {
            ToolInvocationStatus.FAILED,
            ToolInvocationStatus.UNAVAILABLE,
            ToolInvocationStatus.POLICY_DENIED,
            ToolInvocationStatus.NEEDS_REVIEW,
        }
        or result.output.get("confirmed_non_execution") is not True
        or result.output.get("bridge_turns_consumed", 0) != 0
        or result.budget_consumed.get(BudgetDimension.BRIDGE_TURNS, 0) != 0
        or result.output.get("prior_submission_made") is True
        or result.output.get("failure_stage")
        not in {
            "pre_transport_validation",
            "external_effect_authority",
            "binding_missing",
            "binding_invalid",
            "coordinator_validation_refused",
            "coordinator_consume_refused",
            "secret_preflight",
            "sample_disclosure_restricted",
            "evidence_preflight",
            "advisor_context_preparation",
            "preflight",
            "bridge_transport_pre_submission",
            "pre_submission",
        }
    ):
        return result
    return replace(
        result,
        framework_pre_submission_proof=(
            FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
        ),
    )


def _advisor_minimum_execution_seconds(settings: Any) -> int | None:
    """Return a conservative full-operation window from configured Bridge phases.

    The deadline covers maximum pacing jitter, connection and capability
    preflight, Bridge archival, and the documented local preparation margin.
    Invalid phase settings fail closed instead of lowering the admission floor.
    """
    pacing = getattr(
        settings, "openai_bridge_min_submission_interval_seconds", DEFAULT_ADVISOR_PACING_SECONDS
    )
    jitter = getattr(settings, "openai_bridge_submission_jitter_fraction", 0.3)
    connect = getattr(
        settings, "openai_bridge_connect_timeout_seconds", DEFAULT_ADVISOR_CONNECT_SECONDS
    )
    capabilities = getattr(
        settings,
        "openai_bridge_capabilities_timeout_seconds",
        DEFAULT_ADVISOR_CAPABILITIES_SECONDS,
    )
    archive = getattr(
        settings, "openai_bridge_archive_timeout_seconds", DEFAULT_ADVISOR_ARCHIVE_SECONDS
    )
    values = (pacing, jitter, connect, capabilities, archive)
    if any(
        isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value)
        for value in values
    ):
        return None
    if pacing < 0 or not 0 <= jitter <= 0.3 or min(connect, capabilities, archive) <= 0:
        return None
    maximum_paced_wait = pacing * (1 + jitter)
    protected_phase = max(archive, MIN_ADVISOR_PREPARATION_MARGIN_SECONDS)
    return math.ceil(maximum_paced_wait + connect + capabilities + protected_phase)


def _advisor_execution_timeout(
    context: ToolExecutionContext,
    settings: Any,
) -> tuple[int, ToolResult | None]:
    """Return the per-call hang guard, independent of accounting reservations.

    Duration-based cost estimation from ModelRun.duration_ms is DEFERred; this
    enforces only the configured execution bound and never predicts provider cost.
    """
    reservation = next(
        (
            item
            for item in context.budget.reservations
            if item.operation_key == context.idempotency_key
        ),
        None,
    )
    if reservation is None or reservation.status is not BudgetReservationStatus.RESERVED:
        reason = "advisor_operation_reservation_missing_or_inactive"
        return 0, _advisor_budget_refusal(reason)
    if reservation.amounts.get(BudgetDimension.BRIDGE_TURNS, 0) < 1:
        return 0, _advisor_budget_refusal("bridge_turn_reservation_missing_or_insufficient")
    minimum_execution_seconds = _advisor_minimum_execution_seconds(settings)
    if minimum_execution_seconds is None:
        return 0, _advisor_budget_refusal("bridge_phase_timeout_settings_invalid")

    role_timeout = getattr(settings, "openai_bridge_wait_timeout_research_seconds", 7_200.0)
    if (
        isinstance(role_timeout, bool)
        or not isinstance(role_timeout, int | float)
        or not math.isfinite(role_timeout)
        or role_timeout <= 0
    ):
        return 0, _advisor_budget_refusal("research_role_timeout_invalid")
    effective_timeout = math.floor(min(_advisor_tool_seconds_limit(settings), role_timeout))
    if effective_timeout < minimum_execution_seconds:
        return 0, _advisor_budget_refusal("effective_execution_timeout_below_minimum")
    return effective_timeout, None


def _advisor_reserved_bridge_turns(context: ToolExecutionContext) -> int:
    reservation = next(
        (
            item
            for item in context.budget.reservations
            if item.operation_key == context.idempotency_key
        ),
        None,
    )
    if reservation is None or reservation.status is not BudgetReservationStatus.RESERVED:
        return 0
    return reservation.amounts.get(BudgetDimension.BRIDGE_TURNS, 0)


def _advisor_budget_refusal(reason: str) -> ToolResult:
    return ToolResult(
        ToolInvocationStatus.NEEDS_REVIEW,
        error_code="advisor_unavailable",
        message=(
            "Bridge consultation refused before transport because the approved G2 "
            "budget does not cover the bounded operation."
        ),
        output={
            "advisor_status": "needs_review",
            "failure_stage": "budget_admission",
            "failure_reason": reason,
            "confirmed_non_execution": True,
            "bridge_turns_consumed": 0,
            "retry": False,
        },
        budget_consumed={dimension: 0 for dimension in BudgetDimension},
    )


def _advisor_reparse_context(
    consultation_type: str, prompt_data: Mapping[str, Any]
) -> dict[str, Any]:
    if consultation_type in {
        "draft_text",
        "review_text",
        "figure_plan",
        "yara_draft",
        "suricata_draft",
    }:
        keys = (
            "transmitted_refs",
            "evidence",
            "findings",
            "assertions",
            "units",
            "evidence_refs",
            "observation_refs",
            "finding_refs",
            "measurements",
            "network_facts",
            "dossier_manifest",
        )
    else:
        return {}
    context = {
        key: thaw_json(prompt_data[key])
        for key in keys
        if isinstance(prompt_data.get(key), (list, tuple))
    }
    article_source_ref = prompt_data.get("article_source_ref")
    if isinstance(article_source_ref, str):
        context["article_source_ref"] = article_source_ref
    if consultation_type == "review_text":
        review_text = prompt_data.get("review_text")
        if isinstance(review_text, Mapping):
            context["review_text"] = thaw_json(review_text)
    return context


def _legacy_advisor_reparse_context(
    consultation_type: str,
    output: Mapping[str, Any],
    transmitted_refs: list[dict[str, str]],
    *,
    review_units: object = None,
    review_target: object = None,
    reviewed_text_sha256: object = None,
) -> dict[str, Any] | None:
    context: dict[str, Any] = {"transmitted_refs": transmitted_refs}
    if consultation_type == "figure_plan":
        return context
    if consultation_type == "review_text":
        if isinstance(review_units, list):
            context["units"] = [dict(item) for item in review_units if isinstance(item, Mapping)]
        elif isinstance(review_target, Mapping) and isinstance(reviewed_text_sha256, str):
            context["units"] = [
                {
                    "unit_id": "U1",
                    **dict(review_target),
                    "reviewed_text_sha256": reviewed_text_sha256,
                }
            ]
        else:
            return None
        return context
    if consultation_type != "draft_text":
        return None
    raw_blocks = output.get("blocks")
    if not isinstance(raw_blocks, list):
        return None
    units: list[dict[str, Any]] = []
    assertions: list[dict[str, Any]] = []
    seen_units: set[str] = set()
    seen_assertions: set[str] = set()
    reference_rows = [
        {"kind": item["kind"], "id": item["id"], "sha256": item["sha256"]}
        for item in transmitted_refs
    ]
    for block in raw_blocks:
        if not isinstance(block, Mapping):
            continue
        unit_id = block.get("unit_id")
        target = {
            "block_type": block.get("block_type"),
            "form": block.get("form"),
            "anchor": block.get("anchor"),
        }
        if isinstance(unit_id, str) and unit_id not in seen_units:
            units.append({"id": unit_id, **target})
            seen_units.add(unit_id)
        for sentence in block.get("sentences", ()):
            if not isinstance(sentence, Mapping):
                continue
            for assertion_id in sentence.get("assertion_ids", ()):
                if not isinstance(assertion_id, str) or assertion_id in seen_assertions:
                    continue
                assertion = {
                    "id": assertion_id,
                    **target,
                    "refs": reference_rows,
                }
                if isinstance(unit_id, str):
                    assertion["unit_id"] = unit_id
                assertions.append(assertion)
                seen_assertions.add(assertion_id)
    if units:
        context["units"] = units
    context["assertions"] = assertions
    return context


def _combine_editorial_batch_results(results: list[ToolResult]) -> ToolResult:
    if not results:
        return ToolResult(
            ToolInvocationStatus.FAILED,
            error_code="advisor_editorial_batch_empty",
            output={"advisor_status": "output_invalid", "usable": False},
        )
    statuses = [item.status for item in results]
    readable_outputs: list[tuple[int, ToolResult, str]] = []
    for index, item in enumerate(results, start=1):
        raw_output = item.output.get("raw_output")
        if isinstance(raw_output, str) and _advisor_reply_is_readable(raw_output):
            readable_outputs.append((index, item, raw_output))
    has_usable_content = any(
        item.output.get("usable") is True
        or any(
            isinstance(item.output.get(key), list) and bool(item.output[key])
            for key in ("blocks", "reviews")
        )
        for item in results
    )
    has_incomplete_batch = any(
        item.status
        in {
            ToolInvocationStatus.NEEDS_REVIEW,
            ToolInvocationStatus.UNAVAILABLE,
            ToolInvocationStatus.FAILED,
            ToolInvocationStatus.PARTIAL,
        }
        for item in results
    )
    if readable_outputs:
        status = ToolInvocationStatus.SUCCEEDED
    elif ToolInvocationStatus.POLICY_DENIED in statuses:
        status = ToolInvocationStatus.POLICY_DENIED
    elif has_usable_content and has_incomplete_batch:
        status = ToolInvocationStatus.PARTIAL
    elif ToolInvocationStatus.NEEDS_REVIEW in statuses:
        status = ToolInvocationStatus.NEEDS_REVIEW
    elif ToolInvocationStatus.UNAVAILABLE in statuses:
        status = ToolInvocationStatus.UNAVAILABLE
    elif ToolInvocationStatus.FAILED in statuses:
        status = ToolInvocationStatus.FAILED
    elif ToolInvocationStatus.PARTIAL in statuses:
        status = ToolInvocationStatus.PARTIAL
    else:
        status = ToolInvocationStatus.SUCCEEDED
    output: dict[str, Any] = {
        "advisor_status": (
            "succeeded"
            if status is ToolInvocationStatus.SUCCEEDED
            else status.value
            if status
            in {
                ToolInvocationStatus.UNAVAILABLE,
                ToolInvocationStatus.FAILED,
                ToolInvocationStatus.NEEDS_REVIEW,
                ToolInvocationStatus.POLICY_DENIED,
            }
            else "partial"
        ),
        "consultation_type": results[0].output.get("consultation_type"),
        "usable": has_usable_content,
        "blocks": [
            block
            for item in results
            for block in item.output.get("blocks", ())
            if isinstance(block, Mapping)
        ],
        "reviews": [
            review
            for item in results
            for review in item.output.get("reviews", ())
            if isinstance(review, Mapping)
        ],
        "unprocessed_unit_ids": tuple(
            dict.fromkeys(
                unit_id
                for item in results
                for unit_id in item.output.get("unprocessed_unit_ids", ())
                if isinstance(unit_id, str)
            )
        ),
        "limitations": list(
            dict.fromkeys(
                limitation
                for item in results
                for limitation in item.output.get("limitations", ())
                if isinstance(limitation, str)
            )
        ),
        "warnings": list(
            dict.fromkeys(
                warning
                for item in results
                for warning in item.output.get("warnings", ())
                if isinstance(warning, str)
            )
        ),
        "batch_statuses": [
            {
                **(
                    {"batch_index": item.output["batch_index"]}
                    if isinstance(item.output.get("batch_index"), int)
                    else {}
                ),
                "unit_ids": list(item.output.get("unit_ids", ())),
                "status": item.status.value,
                **({"error_code": item.error_code} if item.error_code else {}),
                **(
                    {"failure_stage": item.output["failure_stage"]}
                    if isinstance(item.output.get("failure_stage"), str)
                    else {}
                ),
                **(
                    {"failure_reason": item.output["failure_reason"]}
                    if isinstance(item.output.get("failure_reason"), str)
                    else {}
                ),
                **(
                    {"preflight_status": item.output["preflight_status"]}
                    if isinstance(item.output.get("preflight_status"), str)
                    else {}
                ),
                **(
                    {"preflight_cause": dict(item.output["preflight_cause"])}
                    if isinstance(item.output.get("preflight_cause"), Mapping)
                    else {}
                ),
                **(
                    {"missing_refs": list(item.output["missing_refs"])}
                    if isinstance(item.output.get("missing_refs"), (list, tuple))
                    else {}
                ),
                **(
                    {"additional_missing_ref_count": item.output["additional_missing_ref_count"]}
                    if isinstance(item.output.get("additional_missing_ref_count"), int)
                    and not isinstance(item.output.get("additional_missing_ref_count"), bool)
                    else {}
                ),
                **(
                    {"refusal_guidance": item.output["refusal_guidance"]}
                    if isinstance(item.output.get("refusal_guidance"), str)
                    else {}
                ),
                **(
                    {"next_action": item.output["next_action"]}
                    if isinstance(item.output.get("next_action"), str)
                    else {}
                ),
            }
            for item in results
        ],
    }
    if readable_outputs:
        raw_outputs = [
            {
                "batch_index": index,
                "raw_output": raw_text,
                "output_sha256": item.output.get("output_sha256")
                or hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
                "parse_status": item.output.get("parse_status", "unparsed"),
            }
            for index, item, raw_text in readable_outputs
        ]
        combined_raw = (
            raw_outputs[0]["raw_output"]
            if len(raw_outputs) == 1
            else "\n\n".join(
                f"[Bridge response {row['batch_index']}]\n{row['raw_output']}"
                for row in raw_outputs
            )
        )
        parse_statuses = {row["parse_status"] for row in raw_outputs}
        aggregate_parse_status = (
            "parsed"
            if parse_statuses == {"parsed"}
            else "unparsed"
            if parse_statuses == {"unparsed"}
            else "partially_parsed"
        )
        output.update(
            {
                "advisory_text": "[UNTRUSTED ADVISORY]\n" + combined_raw,
                "raw_output": combined_raw,
                "raw_outputs": raw_outputs,
                "raw_output_sha256": hashlib.sha256(combined_raw.encode("utf-8")).hexdigest(),
                "output_sha256": hashlib.sha256(combined_raw.encode("utf-8")).hexdigest(),
                "parse_status": aggregate_parse_status,
                "extracted_elements": {
                    "blocks": output["blocks"],
                    "reviews": output["reviews"],
                },
                "readable": True,
                "response_state": (
                    "partial_response_received"
                    if aggregate_parse_status != "parsed"
                    else "response_received"
                ),
            }
        )
    input_warnings: dict[bytes, dict[str, Any]] = {}
    for result in results:
        for warning in result.output.get("input_warnings", ()):
            if not isinstance(warning, Mapping):
                continue
            warning_payload = dict(warning)
            input_warnings.setdefault(canonical_json_bytes(warning_payload), warning_payload)
    if input_warnings:
        output["input_warnings"] = list(input_warnings.values())
    first_failure = next(
        (item.output for item in results if isinstance(item.output.get("failure_stage"), str)),
        None,
    )
    if first_failure is not None:
        output["failure_stage"] = first_failure["failure_stage"]
        output["failure_reason"] = first_failure.get("failure_reason", "unspecified")
        output["confirmed_non_execution"] = first_failure.get("confirmed_non_execution") is True
        for key in (
            "preflight_status",
            "preflight_cause",
            "missing_refs",
            "additional_missing_ref_count",
            "refusal_guidance",
            "next_action",
        ):
            if key in first_failure:
                output[key] = first_failure[key]
    batches: list[dict[str, Any]] = []
    unit_provenance: dict[str, Any] = {}
    redacted_count = 0
    for item in results:
        provenance = item.output.get("bridge_provenance")
        if isinstance(provenance, Mapping):
            batches.append(dict(provenance))
            units = provenance.get("unit_provenance")
            if isinstance(units, Mapping):
                unit_provenance.update(units)
            count = provenance.get("redacted_secret_count")
            if isinstance(count, int) and not isinstance(count, bool):
                redacted_count += count
    output["redacted_secret_count"] = redacted_count
    output["bridge_provenance"] = {
        "bridge_invocation_id": None,
        "bridge_invocation_id_kind": "batch",
        "batches": batches,
        "unit_provenance": unit_provenance,
        "redacted_secret_count": redacted_count,
    }
    budget: dict[BudgetDimension, int] = {}
    for item in results:
        for dimension, amount in item.budget_consumed.items():
            budget[dimension] = budget.get(dimension, 0) + amount
    observations = tuple(dict.fromkeys(ref for item in results for ref in item.observation_refs))
    error_code = next((item.error_code for item in results if item.error_code), None)
    all_batches_pre_submission = (
        status
        not in {
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.EMPTY,
            ToolInvocationStatus.PARTIAL,
        }
        and budget.get(BudgetDimension.BRIDGE_TURNS, 0) == 0
        and all(
            item.framework_pre_submission_proof
            is FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
            for item in results
        )
    )
    return ToolResult(
        status,
        observation_refs=observations,
        budget_consumed=budget,
        output=output,
        error_code=error_code,
        message="Bridge editorial batches completed with per-unit provenance.",
        framework_pre_submission_proof=(
            FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
            if all_batches_pre_submission
            else None
        ),
    )


def _consultation_article_passages(snapshot: Any, question: str) -> list[dict[str, Any]]:
    """Resolve cited local claim IDs into the verified article snapshot."""
    passages = [
        {
            "claim_id": getattr(item, "claim_id", ""),
            "heading": getattr(item, "heading", ""),
            "text": getattr(item, "text", ""),
            **(
                {"section_index": item.section_index}
                if type(getattr(item, "section_index", None)) is int
                else {}
            ),
            "source_document_ids": [
                str(document_id) for document_id in getattr(item, "source_document_ids", ())
            ],
        }
        for item in getattr(snapshot, "article_passages", ())
    ]
    article = getattr(snapshot, "article", None)
    local_claims = {
        str(getattr(item, "id", "")).casefold(): item
        for item in getattr(article, "claims", ())
        if isinstance(getattr(item, "id", None), str)
    }
    cited_claims = {item.casefold(): item for item in _ARTICLE_CLAIM_ID.findall(question)}
    cited_claim_ids = set(cited_claims)
    passage_ids = {
        str(item.get("claim_id", "")).casefold() for item in passages if isinstance(item, Mapping)
    }
    publication_anchors = tuple(getattr(article, "publication_anchors", ()))

    def matching_anchor(text: str) -> Any | None:
        folded = text.casefold()
        return next(
            (
                anchor
                for anchor in publication_anchors
                if isinstance(getattr(anchor, "excerpt", None), str)
                and anchor.excerpt.strip().casefold() in folded
            ),
            None,
        )

    for passage in passages:
        anchor = matching_anchor(str(passage.get("text", "")))
        if anchor is not None and isinstance(getattr(anchor, "anchor", None), str):
            passage["anchor"] = anchor.anchor
    for claim_id in sorted(cited_claim_ids - passage_ids):
        claim = local_claims.get(claim_id)
        if claim is None:
            continue
        statement = str(getattr(claim, "statement", "")).strip()
        if not statement:
            continue
        anchor = matching_anchor(statement)
        passages.append(
            {
                "claim_id": str(claim.id),
                "heading": "Claim canonique",
                "text": statement,
                "source_document_ids": [],
                **(
                    {"anchor": str(anchor.anchor)}
                    if anchor is not None and isinstance(getattr(anchor, "anchor", None), str)
                    else {}
                ),
            }
        )
    return passages


def _advisor_input_context_gaps(warnings: Sequence[object]) -> list[dict[str, str]]:
    """Turn local selector warnings into short, safe dossier notes."""
    rows: list[dict[str, str]] = []
    for warning in warnings:
        if not isinstance(warning, Mapping):
            continue
        raw_field = warning.get("field")
        field = (
            _safe_ignored_advisor_field(raw_field)
            if isinstance(raw_field, str)
            else "entrée facultative"
        )
        code = warning.get("code")
        code = code if isinstance(code, str) else "optional_input_omitted"
        if code == "advisor_evidence_reference_mismatch":
            reason = "un lien documentaire facultatif n'a pas pu être vérifié"
            tool = "charger le document source canonique"
        elif field == "sample_sha256":
            reason = "le SHA-256 facultatif n'est pas associé à cette enquête"
            tool = "sample.analyze après association du bon échantillon"
        elif code.startswith("optional_draft_assertion"):
            reason = "une assertion ou référence éditoriale facultative a été écartée"
            tool = "apporter une référence canonique valide si elle est nécessaire"
        elif code == "optional_measurements_ignored":
            reason = "une sélection de mesures facultative n'a pas été retenue"
            tool = "sample.analyze sur l'échantillon associé"
        elif code.startswith("autowork_credential"):
            reason = "un fragment contenant un secret opérationnel a été expurgé"
            tool = "fournir un extrait expurgé si ce contexte est nécessaire"
        else:
            reason = "une sélection facultative était mal formée ou indisponible"
            tool = "fournir une référence canonique valide ou demander à Bridge la source utile"
        reference = warning.get("reference")
        safe_reference = ""
        if isinstance(reference, str) and (
            re.fullmatch(r"[0-9a-fA-F-]{36}", reference) or re.fullmatch(r"[0-9a-f]{64}", reference)
        ):
            safe_reference = reference
        rows.append(
            {
                "missing": f"{field}: {safe_reference}" if safe_reference else field,
                "reason": reason,
                "tool": tool,
            }
        )
    return rows[:5]


def _typed_transmitted_refs(data: Mapping[str, Any], snapshot: Any) -> list[dict[str, str]]:
    references: dict[tuple[str, str], dict[str, str]] = {}

    def add(kind: str, reference_id: object, sha256: object) -> None:
        if (
            isinstance(reference_id, str)
            and isinstance(sha256, str)
            and re.fullmatch(r"[0-9a-f]{64}", sha256)
        ):
            references[(kind, reference_id)] = {
                "kind": kind,
                "id": reference_id,
                "sha256": sha256,
            }

    add(
        "article",
        getattr(snapshot, "synthesis_sha256", None),
        getattr(snapshot, "synthesis_sha256", None),
    )
    synthesis_sha256 = getattr(snapshot, "synthesis_sha256", None)
    for passage in data.get("article_passages", ()):
        if not isinstance(passage, Mapping):
            continue
        for document_id in passage.get("source_document_ids", ()):
            add("source_document", document_id, synthesis_sha256)
    evidence_sha: dict[str, str] = {}
    for item in data.get("evidence", ()):
        if isinstance(item, Mapping):
            reference_id = item.get("evidence_id")
            sha256 = item.get("sha256")
            if isinstance(reference_id, str) and isinstance(sha256, str):
                evidence_sha[reference_id] = sha256
                add("observation", reference_id, sha256)
    for item in data.get("assertions", ()):
        if not isinstance(item, Mapping):
            continue
        for reference in item.get("refs", ()):
            if isinstance(reference, Mapping):
                add(str(reference.get("kind")), reference.get("id"), reference.get("sha256"))
    for item in data.get("findings", ()):
        if isinstance(item, Mapping):
            add("finding", item.get("finding_id"), item.get("sha256"))
    for item in data.get("measurements", ()):
        if isinstance(item, Mapping):
            evidence_id = item.get("evidence_id")
            add(
                "observation",
                evidence_id,
                evidence_sha.get(str(evidence_id), item.get("evidence_sha256")),
            )
            measurement_id = item.get("measurement_id")
            if isinstance(measurement_id, str):
                measurement_sha = hashlib.sha256(canonical_json_bytes(item)).hexdigest()
                add("measurement", measurement_id, measurement_sha)
    for item in data.get("network_facts", ()):
        if isinstance(item, Mapping):
            add("observation", item.get("evidence_id"), item.get("observation_sha256"))
    return [references[key] for key in sorted(references)]


def _transmitted_refs_for_dossier(
    data: Mapping[str, Any], snapshot: Any, manifest: tuple[dict[str, Any], ...]
) -> list[dict[str, str]]:
    """Limit attached provenance to facts that the text dossier actually sends."""
    selected: set[tuple[str, str]] = set()
    for item in manifest:
        kind = item.get("kind")
        identifier = item.get("id")
        if isinstance(kind, str) and isinstance(identifier, str):
            if kind == "article" and identifier.startswith("article:"):
                identifier = identifier.partition(":")[2]
            if kind in {"article", "observation", "finding", "measurement"}:
                selected.add((kind, identifier))
                if kind == "article":
                    passage_claim_id = item.get("claim_id")
                    for passage in data.get("article_passages", ()):
                        if (
                            isinstance(passage, Mapping)
                            and passage.get("claim_id") == passage_claim_id
                        ):
                            selected.update(
                                ("source_document", str(document_id))
                                for document_id in passage.get("source_document_ids", ())
                                if isinstance(document_id, str)
                            )
            if kind in {"measurement", "fact"}:
                evidence_id = item.get("evidence_id")
                if isinstance(evidence_id, str):
                    selected.add(("observation", evidence_id))
        if item.get("origin") == "consultation_context_summary" and _safe_text(
            data.get("article_summary"), 1_000_000
        ):
            selected.add(("article", _safe_text(getattr(snapshot, "synthesis_sha256", ""), 64)))
    all_refs = _typed_transmitted_refs(data, snapshot)
    return [item for item in all_refs if (item["kind"], item["id"]) in selected]


def _prompt_transmitted_refs(prompt_data: Mapping[str, Any]) -> tuple[dict[str, str], ...]:
    raw = prompt_data.get("transmitted_refs")
    if not isinstance(raw, list):
        return ()
    refs = []
    for item in raw:
        if (
            isinstance(item, Mapping)
            and set(item) == {"kind", "id", "sha256"}
            and isinstance(item.get("kind"), str)
            and isinstance(item.get("id"), str)
            and isinstance(item.get("sha256"), str)
        ):
            refs.append({"kind": item["kind"], "id": item["id"], "sha256": item["sha256"]})
    return tuple(refs)


async def _advisor_external_effect_evidence_refs(
    transmitted_refs: tuple[dict[str, str], ...],
    evidence: Sequence[EvidenceObservation],
    *,
    observation_repository: Any,
    investigation_id: UUID,
    snapshot: Any,
    synthesis_artifact_id: UUID,
    source_document_repository: Any | None,
    blob_repository: Any,
    record_repo_call: Callable[[], None] | None = None,
    warnings: list[dict[str, str]] | None = None,
) -> tuple[EvidenceReference, ...]:
    """Resolve transmitted observations and source documents canonically."""
    observations = {str(item.id): item for item in evidence}
    references: dict[tuple[str, str], EvidenceReference] = {}
    for reference in transmitted_refs:
        if reference["kind"] == "article":
            synthesis_sha256 = getattr(snapshot, "synthesis_sha256", None)
            artifact_id = getattr(snapshot, "synthesis_artifact_id", None) or synthesis_artifact_id
            if (
                reference["id"] != synthesis_sha256
                or reference["sha256"] != synthesis_sha256
                or not isinstance(synthesis_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", synthesis_sha256) is None
                or not isinstance(artifact_id, UUID)
            ):
                raise _AdvisorInputValidationError("advisor_evidence_reference_mismatch")
            synthesis_version = getattr(snapshot, "synthesis_version", None)
            resolved = EvidenceReference(
                kind="article",
                id=str(artifact_id),
                version=(
                    f"synthesis:v{synthesis_version}"
                    if type(synthesis_version) is int and synthesis_version > 0
                    else f"synthesis-artifact:{artifact_id}"
                ),
                sha256=synthesis_sha256,
            )
            references[(resolved.kind, resolved.id)] = resolved
            continue
        if reference["kind"] == "source_document":
            if (
                source_document_repository is None
                or blob_repository is None
                or reference["sha256"] != getattr(snapshot, "synthesis_sha256", None)
            ):
                _warn_optional_source_document(warnings, reference["id"])
                continue
            try:
                document_id = UUID(reference["id"])
            except ValueError:
                _warn_optional_source_document(warnings, reference["id"])
                continue
            if record_repo_call is not None:
                record_repo_call()
            document = await source_document_repository.get(document_id)
            if document is None or document.subject_id != getattr(snapshot, "subject_id", None):
                _warn_optional_source_document(warnings, reference["id"])
                continue
            if record_repo_call is not None:
                record_repo_call()
            blob = await blob_repository.get(document.blob_id)
            blob_descriptor = getattr(blob, "descriptor", None)
            blob_sha256 = getattr(blob_descriptor, "sha256", None)
            if (
                not isinstance(blob_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", blob_sha256) is None
            ):
                _warn_optional_source_document(warnings, reference["id"])
                continue
            resolved = EvidenceReference(
                kind="source_document",
                id=str(document.id),
                version=f"blob:{document.blob_id}",
                sha256=blob_sha256,
            )
            references[(resolved.kind, resolved.id)] = resolved
            continue
        if reference["kind"] != "observation":
            continue
        observation = observations.get(reference["id"])
        if observation is None:
            try:
                observation_id = UUID(reference["id"])
            except ValueError as exc:
                raise _AdvisorInputValidationError("advisor_evidence_reference_mismatch") from exc
            if record_repo_call is not None:
                record_repo_call()
            observation = await observation_repository.get(observation_id)
        if (
            observation is None
            or observation.investigation_id != investigation_id
            or observation.sha256 != reference["sha256"]
        ):
            raise _AdvisorInputValidationError("advisor_evidence_reference_mismatch")
        resolved = EvidenceReference(
            kind="evidence_observation",
            id=str(observation.id),
            version=observation.source_version,
            sha256=observation.sha256,
        )
        references[(resolved.kind, resolved.id)] = resolved
    return tuple(references[key] for key in sorted(references))


def _warn_optional_source_document(
    warnings: list[dict[str, str]] | None, reference_id: str
) -> None:
    if warnings is None:
        return
    warning = {
        "field": "source_document_ids",
        "code": "advisor_evidence_reference_mismatch",
        "detail_safe": (
            "An optional source-document link could not be verified and was omitted; "
            "the verified article snapshot remains available."
        ),
        "reference": reference_id,
    }
    if warning not in warnings:
        warnings.append(warning)


def _attach_advisor_provenance(result: ToolResult, provenance: Mapping[str, Any]) -> ToolResult:
    output = {**dict(result.output), "bridge_provenance": dict(provenance)}
    budget = dict(result.budget_consumed)
    return ToolResult(
        result.status,
        observation_refs=result.observation_refs,
        budget_consumed=budget,
        suggested_alternatives=result.suggested_alternatives,
        output=output,
        message=result.message,
        exception_class=result.exception_class,
        error_code=result.error_code,
        framework_pre_submission_proof=result.framework_pre_submission_proof,
    )


def _advisor_response_schema(consultation_type: str) -> str:
    return (
        ADVISOR_RESPONSE_SCHEMA_V3
        if consultation_type in _TYPED_CONSULTATION_TYPES
        else ADVISOR_RESPONSE_SCHEMA_V2
    )


def _provider_usage_payload(value: object) -> dict[str, Any]:
    allowed_keys = {
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
    }
    if not isinstance(value, Mapping) or value.get("estimated") is True:
        return {"status": "usage_unavailable"}
    actual = {
        key: count
        for key, count in value.items()
        if key in allowed_keys
        and isinstance(count, int)
        and not isinstance(count, bool)
        and count >= 0
    }
    return {"status": "available", **actual} if actual else {"status": "usage_unavailable"}


def _advisor_source_sha256(kind: str, source: Any) -> str:
    if kind == "observation":
        value = source.sha256
    elif kind == "experiment":
        value = getattr(source, "identity_sha256", None)
        if not isinstance(value, str):
            payload = source.to_payload()
            value = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    elif kind == "finding":
        payload = {
            "id": str(source.id),
            "version": source.version,
            "kind": source.kind.value,
            "assessment": source.assessment.value,
            "statement": source.statement,
            "observation_refs": [str(item) for item in source.observation_refs],
            "claim_refs": list(source.claim_refs),
            "limitations": list(source.limitations),
        }
        value = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    else:
        raise ValueError("Assertion reference kind is invalid")
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("Assertion source hash is invalid")
    return value


def _advisor_output_result_status(
    parsed: Mapping[str, Any],
) -> tuple[str, ToolInvocationStatus]:
    """Map parser outcomes without treating explicit v4 failures as success."""
    status = parsed.get("status")
    rule_source = parsed.get("rule_source")
    singular_yara_source_usable = isinstance(rule_source, str) and bool(rule_source.strip())
    raw_rules = parsed.get("rules")
    multiple_yara_sources_usable = isinstance(raw_rules, list) and any(
        isinstance(rule, Mapping)
        and isinstance(rule.get("rule_source"), str)
        and bool(rule["rule_source"].strip())
        and isinstance(rule.get("rule_source_sha256"), str)
        and hashlib.sha256(rule["rule_source"].encode("utf-8")).hexdigest()
        == rule["rule_source_sha256"]
        for rule in raw_rules
    )
    if (
        parsed.get("normalization_method") == "local_yara_prose_v1"
        and status == "succeeded"
        and parsed.get("usable") is True
        and (singular_yara_source_usable or multiple_yara_sources_usable)
    ):
        return "succeeded", ToolInvocationStatus.SUCCEEDED
    if parsed.get("parser_version") == ADVISOR_SOURCE_PARSER_VERSION_V4:
        if status == "refused":
            return "refused", ToolInvocationStatus.PARTIAL
        if status == "partial":
            return "partial", ToolInvocationStatus.PARTIAL
        if status == "succeeded" and parsed.get("usable") is True:
            return "succeeded", ToolInvocationStatus.SUCCEEDED
        if status in {"invalid", "ambiguous"}:
            return str(status), ToolInvocationStatus.NEEDS_REVIEW
        return "needs_review", ToolInvocationStatus.NEEDS_REVIEW

    partial = status == "partial" or parsed.get("normalization_status") == "partial"
    if status == "refused":
        return "refused", ToolInvocationStatus.PARTIAL
    if partial:
        return "partial", ToolInvocationStatus.PARTIAL
    return "succeeded", ToolInvocationStatus.SUCCEEDED


def _parse_advisor_output(
    raw: str,
    *,
    prompt: str,
    available_tools: Mapping[str, str],
    available_tool_schemas: Mapping[str, Mapping[str, Any]],
    evidence_refs: tuple[UUID, ...],
    source_refs: tuple[str, ...],
    consultation_type: str,
    validation_rejection: dict[str, Any] | None = None,
    prompt_data: Mapping[str, Any] | None = None,
    parser_version: str = ADVISOR_SOURCE_PARSER_VERSION,
    operational_secret_values: Sequence[str] = (),
) -> dict[str, Any] | None:
    if parser_version == ADVISOR_SOURCE_PARSER_VERSION_V4:
        return parse_advisor_semantic_response(
            raw,
            consultation_type=consultation_type,
            prompt_data=prompt_data or {},
            operational_secret_values=operational_secret_values,
        )
    if parser_version != ADVISOR_SOURCE_PARSER_VERSION:
        if validation_rejection is not None:
            validation_rejection.update(code="advisor_parser_version_unsupported", path="$")
        return None
    if consultation_type in _TYPED_CONSULTATION_TYPES:
        legacy_json = extract_json_object(raw)
        _, legacy_secret_count = redact_explicit_operational_secrets(
            raw,
            operational_secret_values=operational_secret_values,
        )
        preserve_legacy_review = (
            consultation_type == "review_text"
            and not legacy_secret_count
            and isinstance(legacy_json, Mapping)
            and legacy_json.get("schema") == ADVISOR_RESPONSE_SCHEMA_V2
            and any(
                key in legacy_json
                for key in (
                    "summary",
                    "alternative_hypotheses",
                    "discriminating_experiment",
                    "recommended_next_tools",
                )
            )
        )
        parsed_typed = (
            None
            if preserve_legacy_review
            else parse_typed_advisor_response(
                raw,
                consultation_type=consultation_type,
                prompt_data=prompt_data or {},
                safe_text=_safe_text,
                operational_secret_values=operational_secret_values,
            )
        )
        if parsed_typed is not None:
            return parsed_typed
        if consultation_type != "review_text":
            if validation_rejection is not None:
                validation_rejection.update(code="typed_response_invalid_or_truncated", path="$")
            return None
    ignored_references: list[str] = []
    normalizations: list[str] = []

    def reject(code: str, path: str) -> None:
        if validation_rejection is not None:
            validation_rejection.update(code=code, path=path)
            if normalizations:
                validation_rejection["normalization_status"] = "partial"
                validation_rejection["normalizations"] = list(normalizations)

    text = raw.strip()
    parsed = extract_json_object(text)
    if consultation_type not in _TYPED_CONSULTATION_TYPES:
        format_warnings: list[str] = []
        semantic_partial = False

        def is_exploitable_text(value: str) -> bool:
            words = re.findall(r"[A-Za-zÀ-ÿ0-9_]+", value)
            if len(value.strip()) < 10 or len(words) < 2:
                return False
            distinct_words = {word.casefold() for word in words}
            return len(words) <= 128 or len(distinct_words) >= min(16, len(words) // 10)

        def warn(code: str, path: str | None = None) -> None:
            if code not in format_warnings:
                format_warnings.append(code)

        if parsed is None:
            legacy_wire_output = _parse_advisor_wire_legacy(
                raw,
                consultation_type=consultation_type,
                prompt_data=prompt_data or {},
                evidence_refs=evidence_refs,
                source_refs=source_refs,
                available_tools=available_tools,
                available_tool_schemas=available_tool_schemas,
            )
            legacy_warnings = legacy_wire_output.get("warnings", ())
            if isinstance(legacy_warnings, Sequence) and not isinstance(
                legacy_warnings, str | bytes
            ):
                format_warnings.extend(item for item in legacy_warnings if isinstance(item, str))
            legacy_normalizations = legacy_wire_output.get("normalizations", ())
            existing_summary = legacy_wire_output.get("summary")
            summary = (
                existing_summary.strip()
                if isinstance(existing_summary, str) and existing_summary.strip()
                else text
            )
            if not text:
                return legacy_wire_output
            if legacy_wire_output.get("status") == "refused":
                return legacy_wire_output
            provenance_warnings = tuple(
                warning
                for warning in (*format_warnings, *legacy_normalizations)
                if isinstance(warning, str)
                if any(
                    marker in warning
                    for marker in (
                        "reference_alias_unknown",
                        "reference_kind_invalid",
                        "no_valid_references",
                    )
                )
            )
            content_usable = not provenance_warnings and (
                legacy_wire_output.get("usable") is True or is_exploitable_text(text)
            )
            if (
                "bridge_reported_partial" in format_warnings
                or provenance_warnings
                or not content_usable
            ):
                legacy_wire_output["status"] = "partial"
            else:
                legacy_wire_output["status"] = "succeeded"
            legacy_wire_output["summary"] = summary
            legacy_wire_output["usable"] = content_usable
            if content_usable:
                legacy_wire_output.pop("normalization_status", None)
            else:
                legacy_wire_output["normalization_status"] = "partial"
            if not isinstance(existing_summary, str) or not existing_summary.strip():
                format_warnings.append("unstructured_response")
            legacy_wire_output["warnings"] = list(dict.fromkeys(format_warnings))
            return legacy_wire_output

        parsed = _resolve_advisor_json_aliases(
            parsed,
            prompt_data=prompt_data or {},
            evidence_refs=evidence_refs,
            source_refs=source_refs,
        )
        if parsed.get("schema") != ADVISOR_RESPONSE_SCHEMA:
            warn("schema_missing_or_mismatched", "$.schema")
        if parsed.get("untrusted") is not True:
            warn("untrusted_marker_missing_or_mismatched", "$.untrusted")
        if parsed.get("consultation_type") not in {None, consultation_type}:
            warn("consultation_type_mismatched", "$.consultation_type")
        allowed_fields = {
            "schema",
            "consultation_type",
            "status",
            "refusal_reason",
            "untrusted",
            "summary",
            "opinion",
            "text",
            "alternative_hypotheses",
            "discriminating_experiment",
            "discarded_lead",
            "recommended_next_tools",
            "risks",
            "questions",
        }
        for unknown_field in sorted(set(parsed) - allowed_fields, key=str):
            safe_field = re.sub(r"[^A-Za-z0-9_.-]", "_", str(unknown_field))[:64] or "<unknown>"
            warn(f"unknown_field_ignored:$.{safe_field}", f"$.{safe_field}")

        status_value = parsed.get("status")
        status = status_value.strip().casefold() if isinstance(status_value, str) else "succeeded"
        if status_value is None or status not in {"succeeded", "partial", "refused"}:
            warn("status_missing_or_unrecognized", "$.status")
            status = "succeeded"
        if status == "refused":
            return {
                "schema": ADVISOR_RESPONSE_SCHEMA,
                "consultation_type": consultation_type,
                "status": "refused",
                "refusal_reason": parsed.get("refusal_reason", "Bridge refused the consultation."),
                "untrusted": True,
                "usable": False,
                "warnings": list(format_warnings),
            }

        raw_summary = next(
            (
                parsed.get(key)
                for key in ("summary", "opinion", "text")
                if isinstance(parsed.get(key), str) and parsed[key].strip()
            ),
            text,
        )
        summary = raw_summary.strip() if isinstance(raw_summary, str) else text
        if not summary:
            summary = text
            warn("summary_missing_raw_text_used", "$.summary")

        def bounded_rows(value: Any, path: str, *, maximum: int = 32) -> list[Any]:
            if isinstance(value, Mapping):
                value = [value]
                warn("object_normalized_to_array", path)
            if not isinstance(value, (list, tuple)):
                if value not in (None, ()):
                    warn("array_missing_or_invalid_ignored", path)
                return []
            rows = list(value)
            if len(rows) > maximum:
                warn(f"array_truncated:{path}:{maximum}", path)
                rows = rows[:maximum]
            return rows

        def clean_refs(value: Any, path: str, allowed: set[str]) -> list[str]:
            nonlocal semantic_partial
            scalar_input = isinstance(value, str)
            if isinstance(value, str):
                value = [part for part in re.split(r"[,;\s]+", value) if part]
                warn(f"reference_list_split:{path}")
            if value == [] or value == ():
                return []
            if value is None:
                semantic_partial = True
                warn(f"reference_list_invalid:{path}")
                normalizations.append(f"{path}:invalid_reference_list")
                if validation_rejection is not None:
                    validation_rejection.update(code="invalid_reference_list", path=path)
                return []
            if not isinstance(value, (list, tuple)):
                semantic_partial = True
                warn(f"reference_list_ignored:{path}")
                normalizations.append(f"{path}:invalid_reference_list")
                if validation_rejection is not None:
                    validation_rejection.update(code="invalid_reference_list", path=path)
                return []
            cleaned = _parse_basis_refs(
                value,
                allowed,
                path=path,
                ignored_references=ignored_references,
                normalizations=normalizations,
            )
            if cleaned is None:
                semantic_partial = True
                warn(f"reference_list_invalid:{path}")
                normalizations.append(f"{path}:invalid_reference_list")
                if validation_rejection is not None:
                    validation_rejection.update(code="invalid_reference_list", path=path)
                return []
            if len(cleaned) != len(value):
                semantic_partial = True
                warn("reference_list_filtered")
                if not cleaned and scalar_input:
                    normalizations.append(f"{path}:no_valid_references")
                    if validation_rejection is not None:
                        validation_rejection.update(code="invalid_reference_list", path=path)
            return cleaned

        allowed_observation_refs = {str(item) for item in evidence_refs}
        allowed_non_tool_refs = allowed_observation_refs | set(source_refs)
        tolerant_alternatives: list[dict[str, Any]] = []
        tolerant_raw_alternatives = bounded_rows(
            parsed.get("alternative_hypotheses", ()), "$.alternative_hypotheses"
        )
        for index, item in enumerate(tolerant_raw_alternatives):
            path = f"$.alternative_hypotheses[{index}]"
            if not isinstance(item, Mapping):
                warn(f"array_item_ignored:{path}", path)
                continue
            for unknown_field in sorted(
                set(item) - {"statement", "text", "hypothesis", "basis_refs", "refs"}, key=str
            ):
                safe_field = re.sub(r"[^A-Za-z0-9_.-]", "_", str(unknown_field))[:64] or "<unknown>"
                warn(f"unknown_field_ignored:{path}.{safe_field}")
            statement = next(
                (
                    item.get(key)
                    for key in ("statement", "text", "hypothesis")
                    if isinstance(item.get(key), str) and item[key].strip()
                ),
                "",
            )
            if not statement:
                warn(f"statement_missing:{path}", path)
                continue
            tolerant_basis = clean_refs(
                item.get("basis_refs", item.get("refs", [])),
                f"{path}.basis_refs",
                allowed_non_tool_refs,
            )
            if not tolerant_basis:
                warn(f"alternative_without_valid_basis:{path}")
                continue
            tolerant_alternatives.append(
                {"statement": statement.strip(), "basis_refs": tolerant_basis}
            )

        raw_experiment = parsed.get("discriminating_experiment", {})
        experiment_path = "$.discriminating_experiment"
        if not isinstance(raw_experiment, Mapping):
            warn("experiment_missing_or_invalid", experiment_path)
            raw_experiment = {}
        for unknown_field in sorted(
            set(raw_experiment)
            - {"question", "tool", "schema_version", "expected_signal", "basis_refs", "refs"},
            key=str,
        ):
            safe_field = re.sub(r"[^A-Za-z0-9_.-]", "_", str(unknown_field))[:64] or "<unknown>"
            warn(f"unknown_field_ignored:{experiment_path}.{safe_field}")
        experiment_question = raw_experiment.get("question", raw_experiment.get("text", ""))
        expected_signal = raw_experiment.get("expected_signal", "")
        if not isinstance(experiment_question, str):
            experiment_question = ""
            warn("experiment_question_ignored", f"{experiment_path}.question")
        if not isinstance(expected_signal, str):
            expected_signal = ""
            warn("experiment_signal_ignored", f"{experiment_path}.expected_signal")
        experiment_tool = raw_experiment.get("tool")
        experiment_schema = raw_experiment.get("schema_version")
        if (experiment_tool is None) != (experiment_schema is None):
            warn("tool_schema_incomplete", f"{experiment_path}.schema_version")
            experiment_tool = experiment_schema = None
        elif experiment_tool is not None and (
            not isinstance(experiment_tool, str)
            or not isinstance(experiment_schema, str)
            or available_tools.get(experiment_tool) != experiment_schema
        ):
            warn("tool_schema_unavailable", f"{experiment_path}.schema_version")
            experiment_tool = experiment_schema = None
        tolerant_experiment_basis = clean_refs(
            raw_experiment.get("basis_refs", raw_experiment.get("refs", [])),
            f"{experiment_path}.basis_refs",
            allowed_non_tool_refs,
        )

        raw_discarded = parsed.get("discarded_lead", {})
        discarded_path = "$.discarded_lead"
        if not isinstance(raw_discarded, Mapping):
            warn("discarded_lead_missing_or_invalid", discarded_path)
            raw_discarded = {}
        for unknown_field in sorted(
            set(raw_discarded) - {"lead", "reason", "basis_refs", "refs"}, key=str
        ):
            safe_field = re.sub(r"[^A-Za-z0-9_.-]", "_", str(unknown_field))[:64] or "<unknown>"
            warn(f"unknown_field_ignored:{discarded_path}.{safe_field}")
        discarded_lead = raw_discarded.get("lead", "")
        discarded_reason = raw_discarded.get("reason", "")
        if not isinstance(discarded_lead, str):
            discarded_lead = ""
            warn("discarded_lead_text_ignored", f"{discarded_path}.lead")
        if not isinstance(discarded_reason, str):
            discarded_reason = ""
            warn("discarded_lead_reason_ignored", f"{discarded_path}.reason")
        tolerant_discarded_basis = clean_refs(
            raw_discarded.get("basis_refs", raw_discarded.get("refs", [])),
            f"{discarded_path}.basis_refs",
            allowed_non_tool_refs,
        )

        recommendations: list[dict[str, Any]] = []
        raw_recommendations = bounded_rows(
            parsed.get("recommended_next_tools", ()), "$.recommended_next_tools"
        )
        for index, item in enumerate(raw_recommendations):
            path = f"$.recommended_next_tools[{index}]"
            if not isinstance(item, Mapping):
                warn(f"array_item_ignored:{path}", path)
                continue
            for unknown_field in sorted(
                set(item)
                - {
                    "tool",
                    "schema_version",
                    "why",
                    "args_hint",
                    "expected_signal",
                    "basis_refs",
                    "refs",
                },
                key=str,
            ):
                safe_field = re.sub(r"[^A-Za-z0-9_.-]", "_", str(unknown_field))[:64] or "<unknown>"
                warn(f"unknown_field_ignored:{path}.{safe_field}")
            name, version = item.get("tool"), item.get("schema_version")
            if (
                not isinstance(name, str)
                or not isinstance(version, str)
                or available_tools.get(name) != version
            ):
                warn("tool_schema_unavailable", f"{path}.schema_version")
                continue
            why = item.get("why", item.get("text", ""))
            signal = item.get("expected_signal", "")
            if not isinstance(why, str) or not isinstance(signal, str):
                warn("recommendation_text_incomplete", path)
                continue
            tolerant_basis = clean_refs(
                item.get("basis_refs", item.get("refs", [])),
                f"{path}.basis_refs",
                allowed_observation_refs,
            )
            if not tolerant_basis:
                if "reference_list_filtered" not in format_warnings:
                    warn(f"recommendation_without_valid_basis:{path}")
                semantic_partial = True
                continue
            args_hint_incomplete_by_shape = False
            if "args_hint" not in item:
                tolerant_args_hint: Any = {}
                args_hint_incomplete_by_shape = True
                normalizations.append(f"{path}.args_hint:absent_to_empty_object")
            else:
                tolerant_args_hint = item["args_hint"]
                if tolerant_args_hint is None:
                    tolerant_args_hint = {}
                    args_hint_incomplete_by_shape = True
                    normalizations.append(f"{path}.args_hint:null_to_empty_object")
                elif not isinstance(tolerant_args_hint, Mapping):
                    tolerant_args_hint = {}
                    args_hint_incomplete_by_shape = True
                    normalizations.append(f"{path}.args_hint:non_object_to_empty_object")
            normalizations_before_hint = len(normalizations)
            clean_args_hint, hint_incomplete = _validated_args_hint(
                tolerant_args_hint,
                input_schema=available_tool_schemas.get(name),
                path=path,
                normalizations=normalizations,
            )
            hint_incomplete = hint_incomplete or args_hint_incomplete_by_shape
            has_input_schema = available_tool_schemas.get(name) is not None
            if len(normalizations) > normalizations_before_hint:
                semantic_partial = True
            if hint_incomplete and (has_input_schema or args_hint_incomplete_by_shape):
                semantic_partial = True
            recommendation: dict[str, Any] = {
                "tool": name,
                "schema_version": version,
                "why": why.strip(),
                "args_hint": clean_args_hint,
                "expected_signal": signal.strip(),
                "basis_refs": tolerant_basis,
                "basis_observation_refs": tolerant_basis,
            }
            if hint_incomplete:
                recommendation["args_hint_incomplete"] = True
            recommendations.append(recommendation)

        tolerant_risks = [
            item.strip()
            for item in bounded_rows(parsed.get("risks", ()), "$.risks")
            if isinstance(item, str) and item.strip()
        ]
        tolerant_questions = [
            item.strip()
            for item in bounded_rows(parsed.get("questions", ()), "$.questions")
            if isinstance(item, str) and item.strip()
        ]
        for key in ("risks", "questions"):
            if parsed.get(key) is not None and not isinstance(parsed.get(key), (list, tuple)):
                warn(f"array_normalized:{key}", f"$.{key}")

        basis_observation_refs = tuple(
            dict.fromkeys(ref for item in recommendations for ref in item["basis_observation_refs"])
        )
        has_explicit_summary = any(
            isinstance(parsed.get(key), str) and parsed[key].strip()
            for key in ("summary", "opinion", "text")
        )
        tolerant_has_valid_reference = bool(
            tolerant_alternatives
            or tolerant_experiment_basis
            or tolerant_discarded_basis
            or recommendations
        )
        has_text = bool(
            (has_explicit_summary and is_exploitable_text(summary))
            or tolerant_alternatives
            or experiment_question.strip()
            or discarded_lead.strip()
            or recommendations
            or tolerant_risks
            or tolerant_questions
        )
        if not has_text:
            warn("response_text_unusable")
        response_status = (
            "partial" if status == "partial" or semantic_partial or not has_text else "succeeded"
        )
        tolerant_output: dict[str, Any] = {
            "schema": ADVISOR_RESPONSE_SCHEMA,
            "consultation_type": consultation_type,
            "summary": summary,
            "alternative_hypotheses": tolerant_alternatives,
            "discriminating_experiment": {
                "question": experiment_question.strip(),
                "tool": experiment_tool,
                "schema_version": experiment_schema,
                "expected_signal": expected_signal.strip(),
                "basis_refs": tolerant_experiment_basis,
            },
            "discarded_lead": {
                "lead": discarded_lead.strip(),
                "reason": discarded_reason.strip(),
                "basis_refs": tolerant_discarded_basis,
            },
            "basis_observation_refs": list(basis_observation_refs),
            "recommended_next_tools": recommendations,
            "risks": tolerant_risks,
            "questions": tolerant_questions,
            "untrusted": True,
            "usable": has_text and (not semantic_partial or tolerant_has_valid_reference),
            "status": response_status,
        }
        if format_warnings:
            tolerant_output["warnings"] = list(dict.fromkeys(format_warnings))
        if semantic_partial:
            tolerant_output["normalizations"] = normalizations
            tolerant_output["normalization_status"] = "partial"
        elif normalizations:
            tolerant_output["normalizations"] = normalizations
            tolerant_output["normalization_status"] = "complete_with_warnings"
        return tolerant_output

    if parsed is None:
        reject("invalid_json", "$")
        return None
    parsed = _resolve_advisor_json_aliases(
        parsed,
        prompt_data=prompt_data or {},
        evidence_refs=evidence_refs,
        source_refs=source_refs,
    )
    if parsed.get("schema") != ADVISOR_RESPONSE_SCHEMA:
        reject("schema_mismatch", "$.schema")
        return None
    if parsed.get("untrusted") is not True:
        reject("untrusted_marker_required", "$.untrusted")
        return None
    allowed_top_level = {
        "schema",
        "summary",
        "alternative_hypotheses",
        "discriminating_experiment",
        "discarded_lead",
        "recommended_next_tools",
        "risks",
        "questions",
        "untrusted",
    }
    unknown_top_level = set(parsed) - allowed_top_level
    if unknown_top_level:
        unknown_key = next(iter(unknown_top_level))
        safe_key = re.sub(r"[^A-Za-z0-9_.-]", "_", str(unknown_key))[:64] or "<unknown>"
        reject("unknown_field", f"$.{safe_key}")
        return None
    summary = parsed.get("summary", "")
    if not isinstance(summary, str) or not summary.strip():
        reject("non_empty_string_required", "$.summary")
        return None
    summary = summary.strip()
    risks = _bounded_text_list(parsed.get("risks", ()))
    questions = _bounded_text_list(parsed.get("questions", ()))
    if risks is None:
        reject("array_required", "$.risks")
        return None
    if questions is None:
        reject("array_required", "$.questions")
        return None

    allowed_observation_refs = {str(item) for item in evidence_refs}
    allowed_non_tool_refs = allowed_observation_refs | set(source_refs)
    raw_alternatives = parsed.get("alternative_hypotheses")
    if not isinstance(raw_alternatives, (list, tuple)) or not raw_alternatives:
        reject("array_size_out_of_range", "$.alternative_hypotheses")
        return None
    alternatives: list[dict[str, Any]] = []
    has_valid_reference = False
    for index, item in enumerate(raw_alternatives):
        path = f"$.alternative_hypotheses[{index}]"
        shape_error = _advisor_object_shape_error(item, {"statement", "basis_refs"}, path)
        if shape_error is not None:
            reject(*shape_error)
            return None
        statement = item.get("statement")
        basis = _parse_basis_refs(
            item.get("basis_refs"),
            allowed_non_tool_refs,
            path=f"{path}.basis_refs",
            ignored_references=ignored_references,
            normalizations=normalizations,
        )
        if not isinstance(statement, str):
            reject("string_required", f"{path}.statement")
            return None
        if basis is None:
            reject("invalid_reference_list", f"{path}.basis_refs")
            return None
        if not basis:
            continue
        has_valid_reference = True
        alternatives.append({"statement": statement.strip(), "basis_refs": basis})

    raw_experiment = parsed.get("discriminating_experiment")
    experiment_path = "$.discriminating_experiment"
    if not isinstance(raw_experiment, Mapping):
        reject("object_required", experiment_path)
        return None
    shape_error = _advisor_object_shape_error(
        raw_experiment,
        {"question", "tool", "schema_version", "expected_signal", "basis_refs"},
        experiment_path,
    )
    if shape_error is not None:
        reject(*shape_error)
        return None
    experiment_question = raw_experiment.get("question")
    expected_signal = raw_experiment.get("expected_signal")
    experiment_tool = raw_experiment.get("tool")
    experiment_schema = raw_experiment.get("schema_version")
    experiment_basis = _parse_basis_refs(
        raw_experiment.get("basis_refs"),
        allowed_non_tool_refs,
        path=f"{experiment_path}.basis_refs",
        ignored_references=ignored_references,
        normalizations=normalizations,
    )
    if not isinstance(experiment_question, str):
        reject("string_required", f"{experiment_path}.question")
        return None
    if not isinstance(expected_signal, str):
        reject("string_required", f"{experiment_path}.expected_signal")
        return None
    if experiment_basis is None:
        reject("invalid_reference_list", f"{experiment_path}.basis_refs")
        return None
    has_valid_reference = has_valid_reference or bool(experiment_basis)
    if (experiment_tool is None) != (experiment_schema is None):
        reject("tool_and_schema_must_match", f"{experiment_path}.tool")
        return None
    if experiment_tool is not None and (
        not isinstance(experiment_tool, str)
        or not isinstance(experiment_schema, str)
        or available_tools.get(experiment_tool) != experiment_schema
    ):
        reject("tool_schema_unavailable", f"{experiment_path}.schema_version")
        return None

    raw_discarded = parsed.get("discarded_lead")
    discarded_path = "$.discarded_lead"
    if not isinstance(raw_discarded, Mapping):
        reject("object_required", discarded_path)
        return None
    shape_error = _advisor_object_shape_error(
        raw_discarded, {"lead", "reason", "basis_refs"}, discarded_path
    )
    if shape_error is not None:
        reject(*shape_error)
        return None
    discarded_lead = raw_discarded.get("lead")
    discarded_reason = raw_discarded.get("reason")
    discarded_basis = _parse_basis_refs(
        raw_discarded.get("basis_refs"),
        allowed_non_tool_refs,
        path=f"{discarded_path}.basis_refs",
        ignored_references=ignored_references,
        normalizations=normalizations,
    )
    if not isinstance(discarded_lead, str):
        reject("string_required", f"{discarded_path}.lead")
        return None
    if not isinstance(discarded_reason, str):
        reject("string_required", f"{discarded_path}.reason")
        return None
    if discarded_basis is None:
        reject("invalid_reference_list", f"{discarded_path}.basis_refs")
        return None
    has_valid_reference = has_valid_reference or bool(discarded_basis)

    recommendations = parsed.get("recommended_next_tools", ())
    if not isinstance(recommendations, (list, tuple)):
        reject("array_size_out_of_range", "$.recommended_next_tools")
        return None
    clean_recommendations: list[dict[str, Any]] = []
    for index, item in enumerate(recommendations):
        path = f"$.recommended_next_tools[{index}]"
        shape_error = _advisor_object_shape_error(
            item,
            {"tool", "schema_version", "why", "args_hint", "expected_signal", "basis_refs"},
            path,
            optional_fields=frozenset({"args_hint"}),
        )
        if shape_error is not None:
            reject(*shape_error)
            return None
        name, version = item.get("tool"), item.get("schema_version")
        why = item.get("why")
        args_hint_incomplete_by_shape = False
        if "args_hint" not in item:
            args_hint: Any = {}
            normalizations.append(f"{path}.args_hint:absent_to_empty_object")
        else:
            args_hint = item["args_hint"]
            if args_hint is None:
                args_hint = {}
                args_hint_incomplete_by_shape = True
                normalizations.append(f"{path}.args_hint:null_to_empty_object")
        if not isinstance(args_hint, Mapping):
            args_hint = {}
            args_hint_incomplete_by_shape = True
            normalizations.append(f"{path}.args_hint:non_object_to_empty_object")
        recommendation_signal = item.get("expected_signal")
        basis = _parse_basis_refs(
            item.get("basis_refs"),
            allowed_observation_refs,
            path=f"{path}.basis_refs",
            ignored_references=ignored_references,
            normalizations=normalizations,
        )
        if not isinstance(name, str):
            reject("string_required", f"{path}.tool")
            return None
        if not isinstance(version, str) or available_tools.get(name) != version:
            reject("tool_schema_unavailable", f"{path}.schema_version")
            return None
        if not isinstance(why, str):
            reject("string_required", f"{path}.why")
            return None
        if not isinstance(recommendation_signal, str):
            reject("string_required", f"{path}.expected_signal")
            return None
        if basis is None:
            reject("invalid_reference_list", f"{path}.basis_refs")
            return None
        observation_basis = basis
        if not observation_basis:
            continue
        has_valid_reference = True
        clean_args_hint, schema_args_hint_incomplete = _validated_args_hint(
            args_hint,
            input_schema=available_tool_schemas.get(name),
            path=path,
            normalizations=normalizations,
        )
        args_hint_incomplete = args_hint_incomplete_by_shape or schema_args_hint_incomplete
        clean_recommendation: dict[str, Any] = {
            "tool": name,
            "schema_version": version,
            "why": why.strip(),
            "args_hint": clean_args_hint,
            "expected_signal": recommendation_signal.strip(),
            "basis_refs": basis,
            "basis_observation_refs": observation_basis,
        }
        if args_hint_incomplete:
            clean_recommendation["args_hint_incomplete"] = True
        clean_recommendations.append(clean_recommendation)
    basis_observation_refs = tuple(
        dict.fromkeys(
            ref
            for recommendation in clean_recommendations
            for ref in recommendation["basis_observation_refs"]
        )
    )
    output: dict[str, Any] = {
        "schema": ADVISOR_RESPONSE_SCHEMA,
        "consultation_type": consultation_type,
        "summary": summary,
        "alternative_hypotheses": alternatives,
        "discriminating_experiment": {
            "question": experiment_question.strip(),
            "tool": experiment_tool,
            "schema_version": experiment_schema,
            "expected_signal": expected_signal.strip(),
            "basis_refs": experiment_basis,
        },
        "discarded_lead": {
            "lead": discarded_lead.strip(),
            "reason": discarded_reason.strip(),
            "basis_refs": discarded_basis,
        },
        "basis_observation_refs": list(basis_observation_refs),
        "recommended_next_tools": clean_recommendations,
        "risks": risks,
        "questions": questions,
        "untrusted": True,
        "usable": has_valid_reference,
    }
    if normalizations:
        output["normalizations"] = normalizations
        output["status"] = "partial"
        output["normalization_status"] = "partial"
        warnings = []
        if ignored_references:
            warnings.append("Untransmitted references were removed; see normalizations for paths.")
        if any("args_hint:" in item for item in normalizations):
            warnings.append("One or more args_hint values were normalized and may be incomplete.")
        if warnings:
            output["warnings"] = warnings
    return output


def _parse_advisor_wire_legacy(
    raw: str,
    *,
    consultation_type: str,
    prompt_data: Mapping[str, Any],
    evidence_refs: tuple[UUID, ...],
    source_refs: tuple[str, ...],
    available_tools: Mapping[str, str],
    available_tool_schemas: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Normalize advisor-wire.v1 into the stable v2 consumer shape."""
    document = parse_advisor_wire(raw)
    fields = document.fields
    aliases = _advisor_reference_alias_map(prompt_data, evidence_refs, source_refs)

    warnings: list[str] = []

    def warn(code: str) -> None:
        if code not in warnings:
            warnings.append(code)

    if not document.has_header:
        warn("wire_header_missing")
    declared_type = next(iter(fields.get("type", ())), "")
    if not declared_type:
        warn("type_missing")
    elif declared_type.casefold() != consultation_type.casefold():
        warn("type_mismatch")
    raw_status = next(iter(fields.get("status", ())), "")
    status_match = re.match(
        r"(?i)^\s*(refused|succeeded|partial)(?:\s*\|\s*reason\s*=\s*(.*))?", raw_status
    )
    if not raw_status:
        warn("status_missing")
    elif status_match is None:
        warn("status_unrecognized")
    elif status_match.group(1).casefold() == "partial":
        warn("bridge_reported_partial")

    def safe(value: str, maximum: int, code: str) -> str | None:
        del maximum
        value = value.strip()
        if not value:
            warn(code)
            return None
        return value

    def parts(value: str) -> list[str]:
        return [item.strip() for item in value.split("|")]

    def parse_attrs(values: list[str]) -> tuple[list[str], dict[str, str]]:
        positional: list[str] = []
        attrs: dict[str, str] = {}
        for value in values:
            match = re.match(r"^\s*([A-Za-z][A-Za-z0-9_-]*)\s*=\s*(.*?)\s*$", value)
            if match:
                attrs[match.group(1).casefold().replace("-", "_")] = match.group(2)
            else:
                positional.append(value)
        return positional, attrs

    def refs(value: str, *, observation_only: bool = False, field: str) -> list[str]:
        result: list[str] = []
        tokens = [item for item in re.split(r"[,;\s]+", value.strip()) if item]
        if not tokens:
            warn(f"{field}:references_missing")
        for token in tokens:
            alias = token.strip("[](){}<>").upper()
            item = aliases.get(alias)
            if item is None:
                warn(f"{field}:reference_alias_unknown")
                continue
            identifier = item.get("id")
            kind = item.get("kind")
            if not isinstance(identifier, str) or (observation_only and kind != "observation"):
                warn(f"{field}:reference_kind_invalid")
                continue
            if identifier not in result:
                result.append(identifier)
        if not result and tokens:
            warn(f"{field}:no_valid_references")
        return result

    summary = safe(next(iter(fields.get("summary", ())), ""), 0, "summary_missing_or_invalid")
    if summary is None:
        summary = ""
    alternatives: list[dict[str, Any]] = []
    for index, value in enumerate(fields.get("alt", ())):
        positional, attrs = parse_attrs(parts(value))
        statement = safe(positional[0] if positional else "", 240, "alternative_invalid")
        basis = refs(attrs.get("refs", ""), field=f"alternative_{index + 1}")
        if statement and basis:
            alternatives.append({"statement": statement, "basis_refs": basis})
        else:
            warn("alternative_dropped")
    if not alternatives:
        warn("alternatives_missing")

    experiment: dict[str, Any] = {
        "question": "",
        "tool": None,
        "schema_version": None,
        "expected_signal": "",
        "basis_refs": [],
    }
    experiment_values = fields.get("experiment", ())
    if experiment_values:
        positional, attrs = parse_attrs(parts(experiment_values[0]))
        question = safe(positional[0] if positional else "", 240, "experiment_question_invalid")
        signal = safe(attrs.get("signal", ""), 240, "experiment_signal_invalid")
        basis = refs(attrs.get("refs", ""), field="experiment")
        tool_name, schema_version = attrs.get("tool"), attrs.get("schema")
        if (tool_name is None) != (schema_version is None):
            warn("experiment_tool_schema_incomplete")
            tool_name = schema_version = None
        elif tool_name is not None and available_tools.get(tool_name) != schema_version:
            warn("experiment_tool_unavailable")
            tool_name = schema_version = None
        if question and signal and basis:
            experiment = {
                "question": question,
                "tool": tool_name,
                "schema_version": schema_version,
                "expected_signal": signal,
                "basis_refs": basis,
            }
        else:
            warn("experiment_incomplete")
    else:
        warn("experiment_missing")

    discarded: dict[str, Any] = {"lead": "", "reason": "", "basis_refs": []}
    lead_values = fields.get("lead", ())
    if lead_values:
        positional, attrs = parse_attrs(parts(lead_values[0]))
        lead = safe(positional[0] if positional else "", 240, "lead_invalid")
        reason = safe(attrs.get("reason", ""), 240, "lead_reason_invalid")
        basis = refs(attrs.get("refs", ""), field="lead")
        if lead and reason and basis:
            discarded = {"lead": lead, "reason": reason, "basis_refs": basis}
        else:
            warn("lead_incomplete")
    else:
        warn("lead_missing")

    recommendations: list[dict[str, Any]] = []
    for index, value in enumerate(fields.get("rec", ())):
        positional, attrs = parse_attrs(parts(value))
        name = positional[0] if positional else ""
        why = safe(positional[1] if len(positional) > 1 else "", 200, "recommendation_why_invalid")
        version = attrs.get("schema")
        signal = safe(attrs.get("signal", ""), 220, "recommendation_signal_invalid")
        basis = refs(
            attrs.get("refs", ""), observation_only=True, field=f"recommendation_{index + 1}"
        )
        if not name or not isinstance(version, str) or available_tools.get(name) != version:
            warn("recommendation_tool_unavailable")
            continue
        if not why or not signal or not basis:
            warn("recommendation_incomplete")
            continue
        args_hint: dict[str, Any] = {}
        hint_text = attrs.get("args_hint", "")
        if hint_text and hint_text.casefold() not in {"none", "-"}:
            for pair in re.split(r"[;,]", hint_text):
                key, separator, value_text = pair.partition("=")
                if not separator or not key.strip():
                    warn("args_hint_incomplete")
                    args_hint = {}
                    break
                args_hint[key.strip()] = _wire_scalar(value_text.strip())
        clean_hint, hint_incomplete = _validated_args_hint(
            args_hint,
            input_schema=available_tool_schemas.get(name),
            path=f"$.recommended_next_tools[{index}]",
            normalizations=[],
        )
        recommendation: dict[str, Any] = {
            "tool": name,
            "schema_version": version,
            "why": why,
            "args_hint": clean_hint,
            "expected_signal": signal,
            "basis_refs": basis,
            "basis_observation_refs": basis,
        }
        if hint_incomplete:
            recommendation["args_hint_incomplete"] = True
            warn("args_hint_incomplete")
        recommendations.append(recommendation)

    risks = [item for value in fields.get("risk", ()) if (item := safe(value, 0, "risk_invalid"))]
    questions = [item for value in fields.get("gap", ()) if (item := safe(value, 0, "gap_invalid"))]
    for field_name, values in (("risks", fields.get("risk", ())), ("gaps", fields.get("gap", ()))):
        if not values:
            warn(f"{field_name}_missing")

    if status_match is not None and status_match.group(1).casefold() == "refused":
        reason = safe(
            status_match.group(2) or "Consultation refusée.", 400, "refusal_reason_invalid"
        )
        return {
            "schema": ADVISOR_RESPONSE_SCHEMA,
            "consultation_type": consultation_type,
            "status": "refused",
            "refusal_reason": reason or "Consultation refusée.",
            "untrusted": True,
            "usable": False,
        }

    observation_allowed = {str(item) for item in evidence_refs}
    basis_observation_refs = tuple(
        dict.fromkeys(
            ref
            for item in recommendations
            for ref in item["basis_observation_refs"]
            if ref in observation_allowed
        )
    )
    all_refs = [
        *[ref for item in alternatives for ref in item["basis_refs"]],
        *experiment["basis_refs"],
        *discarded["basis_refs"],
        *basis_observation_refs,
    ]
    usable = bool(all_refs)
    output: dict[str, Any] = {
        "schema": ADVISOR_RESPONSE_SCHEMA,
        "consultation_type": consultation_type,
        "summary": summary,
        "alternative_hypotheses": alternatives,
        "discriminating_experiment": experiment,
        "discarded_lead": discarded,
        "basis_observation_refs": list(basis_observation_refs),
        "recommended_next_tools": recommendations,
        "risks": risks,
        "questions": questions,
        "untrusted": True,
        "usable": usable,
    }
    if warnings:
        output.update(
            status="partial",
            normalization_status="partial",
            normalizations=warnings,
            warnings=["Some wire fields were omitted or recovered; inspect normalizations."],
        )
    return output


def _advisor_reference_alias_map(
    prompt_data: Mapping[str, Any],
    evidence_refs: tuple[UUID, ...],
    source_refs: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    wire_aliases = advisor_wire_aliases(prompt_data)
    aliases = dict(wire_aliases["refs"])
    for alias, item in wire_aliases.get("evidence", {}).items():
        if isinstance(item.get("measurement_id"), str) or isinstance(item.get("fact_id"), str):
            identifier = item.get("evidence_id")
            kind = "observation"
        else:
            identifier = item.get("id")
            kind = item.get("kind")
            if (
                kind == "article"
                and isinstance(identifier, str)
                and not identifier.startswith("article:")
            ):
                identifier = f"article:{identifier}"
        if isinstance(identifier, str) and isinstance(kind, str):
            aliases[alias] = {"kind": kind, "id": identifier}
    assigned = {(item.get("kind"), item.get("id")) for item in aliases.values()}
    for ref in evidence_refs:
        key = ("observation", str(ref))
        if key not in assigned:
            alias = f"R{len(aliases) + 1}"
            aliases[alias] = {"kind": key[0], "id": key[1]}
            assigned.add(key)
    for source_ref in source_refs:
        key = (
            ("article", source_ref)
            if source_ref.startswith("article:")
            else ("opinion", source_ref)
        )
        if key not in assigned:
            alias = f"R{len(aliases) + 1}"
            aliases[alias] = {"kind": key[0], "id": key[1]}
            assigned.add(key)
    return aliases


def _resolve_advisor_json_aliases(
    parsed: dict[str, Any],
    *,
    prompt_data: Mapping[str, Any],
    evidence_refs: tuple[UUID, ...],
    source_refs: tuple[str, ...],
) -> dict[str, Any]:
    aliases = _advisor_reference_alias_map(prompt_data, evidence_refs, source_refs)

    def walk(value: Any, key: str = "") -> Any:
        if isinstance(value, Mapping):
            return {name: walk(item, str(name)) for name, item in value.items()}
        if isinstance(value, list):
            return [walk(item, key) for item in value]
        if isinstance(value, str) and key.casefold() in {"basis_refs", "refs"}:
            return str(aliases.get(value.upper(), {}).get("id", value))
        return value

    return cast(dict[str, Any], walk(parsed))


def _wire_scalar(value: str) -> Any:
    if value.casefold() in {"true", "false"}:
        return value.casefold() == "true"
    if value.casefold() in {"none", "null", "-"}:
        return None
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", value):
        try:
            return int(value)
        except ValueError:
            return value
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value):
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _parse_basis_refs(
    value: Any,
    allowed_refs: set[str],
    *,
    path: str,
    ignored_references: list[str],
    normalizations: list[str],
) -> list[str] | None:
    if not isinstance(value, (list, tuple)) or not value:
        return None
    if any(not isinstance(item, str) for item in value):
        return None
    if len(set(value)) != len(value):
        return None
    valid: list[str] = []
    for index, item in enumerate(value):
        if item in allowed_refs:
            valid.append(item)
            continue
        trace = f"{path}[{index}]:ignored_ref:{item}"
        ignored_references.append(trace)
        normalizations.append(trace)
    return valid


def _advisor_object_shape_error(
    value: Any,
    expected_fields: set[str],
    path: str,
    *,
    optional_fields: frozenset[str] = frozenset(),
) -> tuple[str, str] | None:
    if not isinstance(value, Mapping):
        return "object_required", path
    missing = expected_fields - optional_fields - set(value)
    if missing:
        return "required_field_missing", f"{path}.{sorted(missing)[0]}"
    unknown = set(value) - expected_fields
    if unknown:
        safe_key = re.sub(r"[^A-Za-z0-9_.-]", "_", str(next(iter(unknown))))[:64]
        return "unknown_field", f"{path}.{safe_key or '<unknown>'}"
    return None


def _advisor_response_excerpt(raw: str) -> str:
    """Return a bounded structural excerpt without retaining response text values."""
    candidate = raw.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*|\s*```$", "", candidate, flags=re.I).strip()
    try:
        parsed = json.loads(candidate)
    except (json.JSONDecodeError, RecursionError):
        excerpt: dict[str, Any] = {
            "format": (
                "empty"
                if not candidate
                else "json_like"
                if candidate.startswith(("{", "["))
                else "text"
            ),
            "characters": len(raw),
        }
    else:
        if isinstance(parsed, Mapping):
            known_fields = {
                "schema",
                "summary",
                "alternative_hypotheses",
                "discriminating_experiment",
                "discarded_lead",
                "recommended_next_tools",
                "risks",
                "questions",
                "untrusted",
            }
            excerpt = {
                "format": "json_object",
                "fields": sorted(key for key in parsed if key in known_fields),
                "unknown_field_count": sum(key not in known_fields for key in parsed),
                "types": {key: type(parsed[key]).__name__ for key in known_fields if key in parsed},
                "array_lengths": {
                    key: len(parsed[key])
                    for key in (
                        "alternative_hypotheses",
                        "recommended_next_tools",
                        "risks",
                        "questions",
                    )
                    if isinstance(parsed.get(key), (list, tuple))
                },
            }
        else:
            excerpt = {"format": type(parsed).__name__, "characters": len(raw)}
    return json.dumps(excerpt, ensure_ascii=True, sort_keys=True, separators=(",", ":"))[:512]


def _opinion_source_ref(
    opinion_id: UUID, version: int, opinion_sha256: str, block_type: str
) -> str:
    return f"opinion:{opinion_id}:v{version}:{opinion_sha256}:{block_type}"


def _advisor_cited_observation_refs(
    prompt_data: Mapping[str, Any], *, prompt: str | None = None
) -> tuple[UUID, ...]:
    review_units = prompt_data.get("units", ())
    if not isinstance(review_units, (list, tuple)):
        review_units = ()
    review_text = prompt_data.get("review_text")
    if isinstance(review_text, Mapping):
        review_units = (*review_units, review_text)
    refs: list[UUID] = []
    for unit in review_units:
        if not isinstance(unit, Mapping):
            continue
        if prompt is not None and not _advisor_review_text_is_in_prompt(unit, prompt):
            continue
        unit_refs = unit.get("evidence_refs", ())
        if not isinstance(unit_refs, (list, tuple)):
            raise ValueError("Cited opinion evidence references are invalid")
        refs.extend(UUID(str(item)) for item in unit_refs)
    return tuple(dict.fromkeys(refs))


def _advisor_prompt_observation_refs(prompt_data: Mapping[str, Any]) -> tuple[str, ...]:
    """Return observation UUIDs explicitly carried by the advisor input payload."""
    refs: list[str] = []

    def add(value: Any) -> None:
        if not isinstance(value, str):
            return
        try:
            parsed = UUID(value)
        except ValueError:
            return
        canonical = str(parsed)
        if value == canonical:
            refs.append(canonical)

    def add_rows(key: str) -> None:
        rows = prompt_data.get(key, ())
        if not isinstance(rows, (list, tuple)):
            return
        for row in rows:
            if isinstance(row, Mapping):
                add(row.get("evidence_id"))

    add_rows("evidence")
    add_rows("measured_facts")
    add_rows("candidate_rules")
    add_rows("measurements")
    review_text = prompt_data.get("review_text")
    if isinstance(review_text, Mapping):
        review_refs = review_text.get("evidence_refs", ())
        if isinstance(review_refs, (list, tuple)):
            for ref in review_refs:
                add(ref)
    units = prompt_data.get("units", ())
    if isinstance(units, (list, tuple)):
        for unit in units:
            if not isinstance(unit, Mapping):
                continue
            review_refs = unit.get("evidence_refs", ())
            if isinstance(review_refs, (list, tuple)):
                for ref in review_refs:
                    add(ref)
    return tuple(dict.fromkeys(refs))


def _advisor_prompt_article_source_refs(prompt_data: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the article source reference when it is part of the advisor input payload."""
    article_ref = prompt_data.get("article_source_ref")
    if isinstance(article_ref, str) and article_ref:
        return (article_ref,)
    return ()


def _advisor_target_source_refs(prompt_data: Mapping[str, Any]) -> tuple[str, ...]:
    """Keep the reviewed canonical opinion attached locally, outside the prompt."""
    if prompt_data.get("consultation_type") != "review_text":
        return ()
    targets: list[Mapping[str, Any]] = []
    units = prompt_data.get("units")
    if isinstance(units, (list, tuple)):
        targets.extend(item for item in units if isinstance(item, Mapping))
    legacy = prompt_data.get("review_text")
    if isinstance(legacy, Mapping):
        targets.append(legacy)
    refs: list[str] = []
    for item in targets:
        opinion_id = item.get("opinion_id")
        version = item.get("opinion_version")
        digest = item.get("opinion_sha256")
        block_type = item.get("block_type")
        if (
            isinstance(opinion_id, str)
            and isinstance(version, int)
            and isinstance(digest, str)
            and isinstance(block_type, str)
        ):
            try:
                ref = _opinion_source_ref(UUID(opinion_id), version, digest, block_type)
            except (TypeError, ValueError):
                continue
            if ref not in refs:
                refs.append(ref)
    return tuple(refs)


def _advisor_transmitted_observation_refs(prompt: str) -> tuple[str, ...]:
    start_marker = "<UNTRUSTED_ADVISORY_INPUT>\n"
    end_marker = "\n</UNTRUSTED_ADVISORY_INPUT>"
    start = prompt.rfind(start_marker)
    end = prompt.rfind(end_marker)
    if start < 0 or end < start + len(start_marker):
        raise ValueError("Advisor prompt is missing its bounded input block")
    payload = json.loads(prompt[start + len(start_marker) : end])
    if not isinstance(payload, Mapping):
        raise ValueError("Advisor prompt input block must be an object")
    return _advisor_prompt_observation_refs(payload)


def _advisor_transmitted_source_refs(prompt: str) -> tuple[str, ...]:
    start_marker = "<UNTRUSTED_ADVISORY_INPUT>\n"
    end_marker = "\n</UNTRUSTED_ADVISORY_INPUT>"
    start = prompt.rfind(start_marker)
    end = prompt.rfind(end_marker)
    if start < 0 or end < start + len(start_marker):
        raise ValueError("Advisor prompt is missing its bounded input block")
    payload = json.loads(prompt[start + len(start_marker) : end])
    if not isinstance(payload, Mapping):
        raise ValueError("Advisor prompt input block must be an object")
    return _advisor_source_refs(payload, prompt=prompt)


def _advisor_prompt_wire_ref_aliases(prompt: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(re.findall(r"(?<![A-Za-z0-9_])[ER][1-9][0-9]*(?![A-Za-z0-9_])", prompt))
    )


def _advisor_dossier_opinion_source_refs(
    prompt_data: Mapping[str, Any], prompt: str
) -> tuple[str, ...]:
    """Resolve displayed opinion-section aliases to their exact local source refs."""
    aliases = advisor_wire_aliases(prompt_data)["evidence"]
    sent_aliases = set(_advisor_prompt_wire_ref_aliases(prompt))
    return tuple(
        dict.fromkeys(
            str(item["source_ref"])
            for alias, item in aliases.items()
            if alias in sent_aliases
            and item.get("kind") == "opinion"
            and isinstance(item.get("source_ref"), str)
        )
    )


def _advisor_review_text_is_in_prompt(review_text: Mapping[str, Any], prompt: str) -> bool:
    required = all(
        str(review_text.get(key, "")) in prompt
        for key in (
            "opinion_version",
            "opinion_sha256",
            "block_type",
            "text",
            "reviewed_text_sha256",
        )
    )
    if not required:
        return False
    opinion_id = review_text.get("opinion_id")
    if not isinstance(opinion_id, str):
        return False
    if opinion_id in prompt:
        identity_present = True
    else:
        identity_present = False
        start_marker = "<UNTRUSTED_ADVISORY_INPUT>\n"
        end_marker = "\n</UNTRUSTED_ADVISORY_INPUT>"
        start, end = prompt.rfind(start_marker), prompt.rfind(end_marker)
        if 0 <= start < end:
            try:
                payload = json.loads(prompt[start + len(start_marker) : end])
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, Mapping):
                prompt_review = payload.get("review_text")
                if prompt_review is None:
                    units = payload.get("units", ())
                    if isinstance(units, list):
                        prompt_review = next(
                            (
                                item
                                for item in units
                                if isinstance(item, Mapping)
                                and item.get("unit_id") == review_text.get("unit_id")
                            ),
                            None,
                        )
                catalog = payload.get("wire_ref_catalog", ())
                if isinstance(prompt_review, Mapping):
                    opinion_ref = prompt_review.get("opinion_id")
                    identity_present = bool(
                        isinstance(opinion_ref, str)
                        and re.fullmatch(r"R[1-9][0-9]*", opinion_ref)
                        and any(
                            isinstance(item, Mapping)
                            and item.get("ref") == opinion_ref
                            and item.get("kind") == "opinion"
                            for item in catalog
                        )
                    )
    return identity_present and all(
        not isinstance(review_text.get(key), str) or review_text[key] in prompt
        for key in ("form", "anchor", "reviewed_text_sha256")
    )


def _advisor_bridge_measurement_catalog(prompt_data: Mapping[str, Any]) -> list[dict[str, Any]]:
    aliases = advisor_wire_aliases(prompt_data).get("measurements", {})
    catalog: list[dict[str, Any]] = []
    for alias, measurement in aliases.items():
        catalog.append(
            {
                "alias": alias,
                "measurement_id": measurement.get("measurement_id"),
                "sha256": hashlib.sha256(canonical_json_bytes(measurement)).hexdigest(),
                "evidence_sha256": measurement.get("evidence_sha256"),
                "sample_sha256": measurement.get("sample_sha256"),
                "offset": measurement.get("offset"),
                "length": measurement.get("length"),
                "kind": measurement.get("kind"),
                "encoding": measurement.get("encoding"),
                "value": measurement.get("value"),
            }
        )
    return catalog


def _advisor_source_refs(
    prompt_data: Mapping[str, Any],
    *,
    prompt: str | None = None,
    include_opinion: bool = True,
) -> tuple[str, ...]:
    refs: list[str] = []
    article_ref = prompt_data.get("article_source_ref")
    if isinstance(article_ref, str) and article_ref and (prompt is None or article_ref in prompt):
        refs.append(article_ref)
    review_units = prompt_data.get("units", ())
    if not isinstance(review_units, (list, tuple)):
        review_units = ()
    review_text = prompt_data.get("review_text")
    if isinstance(review_text, Mapping):
        review_units = (*review_units, review_text)
    if include_opinion:
        for review_unit in review_units:
            if not isinstance(review_unit, Mapping):
                continue
            opinion_id = review_unit.get("opinion_id")
            opinion_version = review_unit.get("opinion_version")
            opinion_sha256 = review_unit.get("opinion_sha256")
            block_type = review_unit.get("block_type")
            if (
                isinstance(opinion_id, str)
                and isinstance(opinion_version, int)
                and isinstance(opinion_sha256, str)
                and isinstance(block_type, str)
                and (prompt is None or _advisor_review_text_is_in_prompt(review_unit, prompt))
            ):
                refs.append(
                    _opinion_source_ref(
                        UUID(opinion_id), opinion_version, opinion_sha256, block_type
                    )
                )
    return tuple(refs)


def _parse_advisor_blocks(text: str) -> dict[str, Any] | None:
    matches = list(re.finditer(r"(?m)^\s*@@([A-Z_]+)@@\s*$", text))
    if not matches:
        return None
    fields: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        fields[match.group(1).casefold()] = text[match.end() : end].strip()
    summary = fields.get("summary", "")
    if not summary:
        return None
    return {
        "summary": summary,
        "recommended_next_tools": _parse_json_array(fields.get("recommended_next_tools", "[]")),
        "risks": _parse_json_array(fields.get("risks", "[]")),
        "questions": _parse_json_array(fields.get("questions", "[]")),
    }


def _parse_json_array(value: str) -> list[Any]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _bounded_text_list(value: Any) -> list[str] | None:
    if not isinstance(value, (list, tuple)):
        return None
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _safe_args_hint(value: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or _SECRET.search(key):
            continue
        supported, clean_item = _safe_args_value(item, depth=0)
        if supported:
            result[key] = clean_item
    return result


def _safe_args_value(value: Any, *, depth: int) -> tuple[bool, Any]:
    if isinstance(value, str):
        return True, value
    if isinstance(value, bool | int) or value is None:
        return True, value
    if isinstance(value, float):
        return (True, value) if math.isfinite(value) else (False, None)
    if depth >= 128:
        return False, None
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or _SECRET.search(key):
                continue
            supported, clean_item = _safe_args_value(item, depth=depth + 1)
            if supported:
                result[key] = clean_item
        return True, result
    if isinstance(value, list | tuple):
        clean_items: list[Any] = []
        for item in value:
            supported, clean_item = _safe_args_value(item, depth=depth + 1)
            if supported:
                clean_items.append(clean_item)
        return True, clean_items
    return False, None


def _validated_args_hint(
    value: Mapping[str, Any],
    *,
    input_schema: Mapping[str, Any] | None,
    path: str,
    normalizations: list[str],
) -> tuple[dict[str, Any], bool]:
    if input_schema is None:
        return _safe_args_hint(value), True

    raw_properties = input_schema.get("properties", {})
    properties = raw_properties if isinstance(raw_properties, Mapping) else {}
    known_values: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        if key not in properties:
            safe_key = re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:64] or "<unknown>"
            normalizations.append(f"{path}.args_hint:unknown_property_removed:{safe_key}")
            continue
        known_values[key] = item

    clean = _safe_args_hint(known_values)
    try:
        validate_json_schema(clean, input_schema)
    except (TypeError, ValueError):
        return clean, True
    return clean, False


def _required_argument_names(tool: Any) -> list[str]:
    schema = getattr(tool, "input_schema", {})
    if not isinstance(schema, Mapping):
        return []
    required = schema.get("required", ())
    if not isinstance(required, (list, tuple)):
        return []
    return [_safe_text(name, 64) for name in required if isinstance(name, str)]


def _is_downloaded_sample_bytes_observation(observation: EvidenceObservation) -> bool:
    return observation.source.casefold() in {
        "vt.download_sample",
        "virustotal.sample_download",
        "investigation.subject_sample_reuse",
    } and observation.object_type.casefold() in {"binary_or_non_json", "sample"}


def _is_subject_sample_reuse_observation(observation: EvidenceObservation) -> bool:
    return observation.source.casefold() == "investigation.subject_sample_reuse"


def _is_sample_content_omitted_observation(observation: EvidenceObservation) -> bool:
    direct_virustotal_sample_bytes = (
        observation.source.casefold() == "virustotal"
        and observation.object_type.casefold() == "file"
        and _object_id_references_sample(observation.object_id, {observation.sha256})
    )
    return (
        direct_virustotal_sample_bytes
        or _is_subject_sample_reuse_observation(observation)
        or (
            _is_downloaded_sample_bytes_observation(observation)
            and observation.source.casefold() != "investigation.subject_sample_reuse"
        )
    )


def _sample_state_allows_advisor_disclosure(sample: Any) -> bool:
    return getattr(sample.state, "value", sample.state) in {
        "quarantined",
        "review_candidate",
    }


def _sample_blob_failure_reason(value: object) -> str:
    reasons = {
        "sample_blob_unavailable": (
            "Required quarantined sample blob is missing from the blob catalog."
        ),
        "sample_blob_hash_mismatch": "Required quarantined sample blob has the wrong SHA-256.",
        "sample_blob_wrong_bucket": (
            "Required sample blob is outside the samples quarantine bucket."
        ),
        "sample_blob_metadata_invalid": (
            "Required quarantined sample blob has invalid size metadata."
        ),
        "sample_blob_unreadable": "Required quarantined sample bytes could not be read.",
        "sample_content_hash_mismatch": (
            "Required quarantined sample bytes do not match the declared size or SHA-256."
        ),
    }
    if isinstance(value, str) and value in reasons:
        return reasons[value]
    return "Required canonical blob is unreadable or its read capability was not verified."


def _measurement_fragment_bytes(measurement: Mapping[str, Any]) -> bytes | None:
    value = measurement.get("value", measurement.get("sample_material"))
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, (list, tuple)) and all(
        type(byte) is int and 0 <= byte <= 255 for byte in value
    ):
        return bytes(value)
    if not isinstance(value, str):
        return None
    encoding = _safe_text(measurement.get("encoding"), 24).casefold().replace("-", "")
    kind = _safe_text(measurement.get("kind"), 24).casefold()
    if encoding == "legacy_typed":
        encoding = (
            "utf16le"
            if kind in {"wide", "wide_string"}
            else "ascii"
            if kind in {"string", "import", "function"}
            else "hex"
            if kind == "hex"
            else "base64"
            if kind == "base64"
            else encoding
        )
    if encoding in {"ascii", "utf8", "utf16le"}:
        try:
            return value.encode(
                "ascii" if encoding == "ascii" else "utf-8" if encoding == "utf8" else "utf-16le"
            )
        except UnicodeEncodeError:
            return None
    compact = re.sub(r"\s+", "", value)
    if encoding in {"raw", "hex", "hexdump", "legacytyped"} or kind == "hex":
        try:
            return bytes.fromhex(compact)
        except ValueError:
            return None
    if encoding == "base64" or kind == "base64":
        try:
            return base64.b64decode(compact, validate=True)
        except (ValueError, binascii.Error):
            return None
    return None


def _object_id_references_sample(object_id: object, sample_hashes: set[str]) -> bool:
    """Match exact sample hashes and sample-prefixed analysis object ids."""
    if not isinstance(object_id, str):
        return False
    return any(
        object_id == sample_hash or object_id.startswith(f"{sample_hash}:")
        for sample_hash in sample_hashes
    )


def _payload_references_sample_hash(value: object, sample_hash: str) -> bool:
    if isinstance(value, Mapping):
        if value.get("sample_sha256") == sample_hash:
            return True
        return any(_payload_references_sample_hash(item, sample_hash) for item in value.values())
    if isinstance(value, list | tuple):
        return any(_payload_references_sample_hash(item, sample_hash) for item in value)
    return False


def _payload_sample_hashes(value: object) -> set[str]:
    if isinstance(value, Mapping):
        hashes = {
            item
            for key, item in value.items()
            if key == "sample_sha256"
            and isinstance(item, str)
            and re.fullmatch(r"[0-9a-f]{64}", item)
        }
        for item in value.values():
            hashes.update(_payload_sample_hashes(item))
        return hashes
    if isinstance(value, list | tuple):
        return {sample_hash for item in value for sample_hash in _payload_sample_hashes(item)}
    return set()


def _stored_sample_string_evidence(value: object) -> list[str]:
    """Extract strings only from fields that store decoded sample string evidence."""
    string_fields = {
        "strings",
        "wide_strings",
        "decoded_strings",
        "decoded_values",
        "configuration_values",
        "string_values",
    }
    values: list[str] = []

    def collect_strings(item: object) -> None:
        if isinstance(item, str):
            values.append(item)
        elif isinstance(item, Mapping):
            for child in item.values():
                collect_strings(child)
        elif isinstance(item, list | tuple):
            for child in item:
                collect_strings(child)

    def walk(item: object) -> None:
        if isinstance(item, Mapping):
            for key, child in item.items():
                if str(key).casefold() in string_fields:
                    collect_strings(child)
                elif isinstance(child, Mapping | list | tuple):
                    walk(child)
        elif isinstance(item, list | tuple):
            for child in item:
                walk(child)

    walk(value)
    return values


def _drop_findings_linked_to_restricted_evidence(
    prompt_data: dict[str, Any],
    restricted_evidence_refs: tuple[UUID, ...],
) -> tuple[str, ...]:
    """Remove findings whose observations are disclosure-restricted."""
    if not restricted_evidence_refs:
        return ()
    restricted_ids = {str(item) for item in restricted_evidence_refs}
    kept: list[Any] = []
    dropped: list[str] = []
    for finding in prompt_data.get("findings", ()):
        if not isinstance(finding, Mapping):
            continue
        refs = {
            str(reference)
            for reference in finding.get("observation_refs", ())
            if isinstance(reference, str)
        }
        if restricted_ids & refs:
            identifier = finding.get("finding_id")
            if isinstance(identifier, str) and identifier:
                dropped.append(identifier)
            continue
        kept.append(finding)
    prompt_data["findings"] = kept
    return tuple(dropped)


def _safe_text(value: object, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def _truncate_context_text(value: str, max_chars: int) -> str:
    """Truncate prose without cutting a word and mark every shortened value."""
    text = value.strip()
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return "…"
    candidate = text[: max_chars - 1].rstrip()
    minimum_boundary = max(1, int(max_chars * 0.55))
    sentence_endings = list(re.finditer(r"[.!?…](?:[\"')\]]*)?(?=\s|$)", candidate))
    sentence_boundary = next(
        (match.end() for match in reversed(sentence_endings) if match.end() >= minimum_boundary),
        None,
    )
    if sentence_boundary is not None:
        return candidate[:sentence_boundary].rstrip() + "…"
    word_boundary = candidate.rfind(" ")
    if word_boundary >= minimum_boundary:
        return candidate[:word_boundary].rstrip() + "…"
    # A single unbroken token has no word boundary within the budget.
    return "…"


def _valid_hex_measurement(value: str) -> bool:
    """Accept compact bytes and whitespace-separated byte groups."""
    tokens = value.split()
    return bool(tokens) and all(
        len(token) % 2 == 0 and re.fullmatch(r"(?i)[0-9a-f]+", token) is not None
        for token in tokens
    )


__all__ = [
    "ADVISOR_SCHEMA_VERSION",
    "ADVISOR_TOOL_NAME",
    "TASK_CONTEXT_WARNINGS_ARGUMENT",
    "InvestigationAdvisorTool",
    "register_investigation_advisor_tool",
    "sanitize_advisor_task_context",
]
