from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4


class ModelProvider(StrEnum):
    OPENAI = "openai"
    GEMINI = "gemini"
    QWEN = "qwen"
    FAKE = "fake"


class ModelTransport(StrEnum):
    OPENAI_RESPONSES = "openai_responses"
    OPENAI_CHAT_COMPLETIONS = "openai_chat_completions"
    FAKE = "fake"


class ModelBackend(StrEnum):
    CHATGPT_BRIDGE = "chatgpt_bridge"
    GEMINI_WEBAI = "gemini_webai"
    QWEN = "qwen"
    FAKE = "fake"


class ModelRole(StrEnum):
    RESEARCH = "research"
    STRUCTURED_EXTRACTION = "structured_extraction"
    DRAFTING = "drafting"
    CRITIC = "critic"


class ModelRunStatus(StrEnum):
    RUNNING = "running"
    WAITING_BACKGROUND = "waiting_background"
    NEEDS_REVIEW = "needs_review"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"


class ModelSubmissionState(StrEnum):
    """What is known about the external submission, separately from run status."""

    NOT_SUBMITTED = "not_submitted"
    EXTERNAL_STATE_UNKNOWN = "external_state_unknown"
    SUBMISSION_IN_PROGRESS = "submission_in_progress"
    RESULT_OBTAINED = "result_obtained"
    VERIFIED_TERMINAL_FAILURE = "verified_terminal_failure"


EDITORIAL_DISCUSSION_PROMPT_ID = "editorial-discussion-message"
EDITORIAL_BRIDGE_TURN_ID_PARAMETER = "editorial_bridge_turn_id"
EDITORIAL_MODEL_RUN_SAFE_ERROR_CODES = frozenset(
    {
        "external_llm_blocked",
        "bridge_auth_failed",
        "bridge_rate_limited",
        "bridge_unreachable",
        "bridge_server_error",
        "bridge_timeout",
        "bridge_ui_timeout",
        "bridge_payload_conflict",
        "bridge_protocol_error",
        "model_submission_reconciliation_required",
        "model_background_progress_stalled",
        "model_background_safety_ceiling_exceeded",
        "model_provider_not_configured",
        "model_capability_unsupported",
        "editorial_model_call_failed",
    }
)
_EDITORIAL_MODEL_RUN_SAFE_MESSAGES = {
    "external_llm_blocked": "La politique de diffusion interdit cet appel externe.",
    "model_submission_reconciliation_required": (
        "La soumission du modèle doit être réconciliée avant toute nouvelle tentative."
    ),
    "bridge_rate_limited": "Bridge a limité la fréquence de cette demande.",
}
_EDITORIAL_MODEL_RUN_SAFE_FALLBACK = "Le tour éditorial a échoué."


def editorial_model_run_error_code(code: object) -> str:
    return (
        code
        if isinstance(code, str) and code in EDITORIAL_MODEL_RUN_SAFE_ERROR_CODES
        else "editorial_model_call_failed"
    )


def editorial_model_run_error_message(code: object) -> str:
    safe_code = editorial_model_run_error_code(code)
    return _EDITORIAL_MODEL_RUN_SAFE_MESSAGES.get(safe_code, _EDITORIAL_MODEL_RUN_SAFE_FALLBACK)


def editorial_model_run_error_details(
    code: object, submission_state: ModelSubmissionState
) -> dict[str, Any] | None:
    safe_code = editorial_model_run_error_code(code)
    if safe_code == "model_submission_reconciliation_required":
        return {"submission_state": submission_state.value}
    if safe_code == "bridge_rate_limited":
        return {"phase": "submission", "retryable": True, "completed_response": True}
    return None


class BridgeSubmissionState(StrEnum):
    """What the Bridge contract confirms about one submission attempt."""

    PRE_SUBMISSION = "pre_submission"
    SUBMISSION_ATTEMPTED = "submission_attempted"
    POST_SUBMISSION = "post_submission"
    EXTERNAL_STATE_UNKNOWN = "external_state_unknown"


@dataclass(frozen=True, slots=True)
class ModelUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    estimated: bool = False

    def __post_init__(self) -> None:
        if min(self.input_tokens, self.output_tokens, self.total_tokens) < 0:
            raise ValueError("Token usage cannot be negative")
        if self.total_tokens < self.input_tokens + self.output_tokens:
            raise ValueError("Total token usage is inconsistent")

    def snapshot(self) -> dict[str, int | bool]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "estimated": self.estimated,
        }


@dataclass(slots=True)
class ModelRun:
    provider: ModelProvider
    model_role: ModelRole
    requested_model: str
    prompt_template_id: str
    prompt_template_version: str
    authorized_input_hash: str
    evidence_pack_hash: str
    parameters: dict[str, Any]
    # Defaults preserve construction compatibility for imported fixtures; the
    # gateway always supplies the selected backend and transport explicitly.
    backend: ModelBackend = ModelBackend.CHATGPT_BRIDGE
    transport: ModelTransport = ModelTransport.OPENAI_RESPONSES
    id: UUID = field(default_factory=uuid4)
    actual_model_version: str | None = None
    duration_ms: int | None = None
    usage: ModelUsage | None = None
    status: ModelRunStatus = ModelRunStatus.RUNNING
    submission_state: ModelSubmissionState = ModelSubmissionState.NOT_SUBMITTED
    submission_attempt: int = 0
    bridge_request_id: str | None = None
    response_id: str | None = None
    output_references: tuple[str, ...] = ()
    error_code: str | None = None
    error_message: str | None = None
    error_details: dict[str, Any] | None = None
    raw_output_reference: str | None = None
    raw_output_sha256: str | None = None
    raw_output_chars: int | None = None
    normalized_output_reference: str | None = None
    normalized_output_sha256: str | None = None
    parser_stage: str | None = None
    serializer_version: str | None = None
    normalization_version: str | None = None
    json_error_line: int | None = None
    json_error_column: int | None = None
    validation_errors: tuple[dict[str, Any], ...] = ()
    transformations: tuple[str, ...] = ()
    citation_count: int = 0
    extracted_url_count: int = 0
    visible_citations: tuple[dict[str, Any], ...] = ()
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if (
            self.backend is ModelBackend.CHATGPT_BRIDGE
            and self.transport is ModelTransport.OPENAI_RESPONSES
            and self.provider is not ModelProvider.OPENAI
        ):
            defaults = {
                ModelProvider.GEMINI: (
                    ModelBackend.GEMINI_WEBAI,
                    ModelTransport.OPENAI_CHAT_COMPLETIONS,
                ),
                ModelProvider.QWEN: (
                    ModelBackend.QWEN,
                    ModelTransport.OPENAI_CHAT_COMPLETIONS,
                ),
                ModelProvider.FAKE: (ModelBackend.FAKE, ModelTransport.FAKE),
            }
            self.backend, self.transport = defaults.get(
                self.provider, (self.backend, self.transport)
            )
        expected = {
            ModelProvider.OPENAI: {
                (ModelBackend.CHATGPT_BRIDGE, ModelTransport.OPENAI_RESPONSES),
                (ModelBackend.CHATGPT_BRIDGE, ModelTransport.OPENAI_CHAT_COMPLETIONS),
            },
            ModelProvider.GEMINI: {
                (ModelBackend.GEMINI_WEBAI, ModelTransport.OPENAI_CHAT_COMPLETIONS),
            },
            ModelProvider.QWEN: {
                (ModelBackend.QWEN, ModelTransport.OPENAI_CHAT_COMPLETIONS),
            },
            ModelProvider.FAKE: {(ModelBackend.FAKE, ModelTransport.FAKE)},
        }[self.provider]
        if (self.backend, self.transport) not in expected:
            raise ValueError("Model provider, backend and transport are inconsistent")
        if not self.requested_model.strip():
            raise ValueError("Requested model must not be empty")
        if not self.prompt_template_id.strip() or not self.prompt_template_version.strip():
            raise ValueError("Prompt template identity and version are required")
        if self.submission_attempt < 0:
            raise ValueError("Submission attempt cannot be negative")
        for name, value in (
            ("authorized_input_hash", self.authorized_input_hash),
            ("evidence_pack_hash", self.evidence_pack_hash),
        ):
            if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
                raise ValueError(f"{name} must be a lowercase SHA-256")

    def wait_for_background(
        self,
        *,
        response_id: str,
        actual_model_version: str | None,
        usage: ModelUsage | None,
        now: datetime | None = None,
    ) -> None:
        self._require_active()
        if not response_id:
            raise ValueError("A background response id is required")
        self.status = ModelRunStatus.WAITING_BACKGROUND
        self.submission_state = ModelSubmissionState.SUBMISSION_IN_PROGRESS
        self.response_id = response_id
        self.actual_model_version = actual_model_version
        self.usage = usage
        self.updated_at = now or datetime.now(UTC)

    def succeed(
        self,
        *,
        actual_model_version: str | None,
        duration_ms: int,
        usage: ModelUsage,
        output_references: tuple[str, ...],
        response_id: str | None,
        now: datetime | None = None,
    ) -> None:
        self._require_active()
        if duration_ms < 0 or not output_references:
            raise ValueError("A completed run requires duration and stored output")
        timestamp = now or datetime.now(UTC)
        self.status = ModelRunStatus.SUCCEEDED
        self.submission_state = ModelSubmissionState.RESULT_OBTAINED
        self.actual_model_version = actual_model_version
        self.duration_ms = duration_ms
        self.usage = usage
        self.response_id = response_id or self.response_id
        self.output_references = output_references
        self.error_code = None
        self.error_message = None
        self.error_details = None
        self.finished_at = timestamp
        self.updated_at = timestamp

    def fail(
        self,
        code: str,
        public_message: str,
        *,
        blocked: bool = False,
        details: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        self._require_active()
        timestamp = now or datetime.now(UTC)
        if self.prompt_template_id == EDITORIAL_DISCUSSION_PROMPT_ID:
            code = editorial_model_run_error_code(code)
            public_message = editorial_model_run_error_message(code)
            details = editorial_model_run_error_details(code, self.submission_state)
        self.status = ModelRunStatus.BLOCKED if blocked else ModelRunStatus.FAILED
        self.error_code = code[:64]
        self.error_message = " ".join(public_message.replace("\x00", "").split())[:500]
        self.error_details = details
        self.finished_at = timestamp
        self.updated_at = timestamp

    def require_review(
        self,
        code: str,
        public_message: str,
        *,
        details: dict[str, Any] | None = None,
        response_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        self._require_active()
        timestamp = now or datetime.now(UTC)
        if self.prompt_template_id == EDITORIAL_DISCUSSION_PROMPT_ID:
            code = editorial_model_run_error_code(code)
            public_message = editorial_model_run_error_message(code)
            details = editorial_model_run_error_details(code, self.submission_state)
        self.status = ModelRunStatus.NEEDS_REVIEW
        self.error_code = code[:64]
        self.error_message = " ".join(public_message.replace("\x00", "").split())[:500]
        self.error_details = details
        if response_id:
            self.response_id = response_id
        self.finished_at = timestamp
        self.updated_at = timestamp

    def mark_orphaned_running_turn(self, *, now: datetime | None = None) -> None:
        """Move a Bridge run paired with an ownerless turn to explicit review."""
        if self.status not in {
            ModelRunStatus.RUNNING,
            ModelRunStatus.WAITING_BACKGROUND,
            ModelRunStatus.NEEDS_REVIEW,
            ModelRunStatus.FAILED,
        }:
            raise ValueError("ModelRun is not eligible for orphaned-turn review")
        timestamp = now or datetime.now(UTC)
        if self.submission_state in {
            ModelSubmissionState.SUBMISSION_IN_PROGRESS,
            ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
        }:
            self.submission_state = ModelSubmissionState.EXTERNAL_STATE_UNKNOWN
        self.status = ModelRunStatus.NEEDS_REVIEW
        self.error_code = "orphaned_running_turn"
        self.error_message = "Le job propriétaire s'est terminé sans sortie Bridge persistée."
        self.error_details = {
            **(self.error_details or {}),
            "recovery": "distinct_attempt_after_terminal_owner",
        }
        self.finished_at = timestamp
        self.updated_at = timestamp

    def mark_pre_submission_retryable(self, *, now: datetime | None = None) -> None:
        """Seal only a run whose durable state proves no provider handoff began."""
        if self.submission_state is not ModelSubmissionState.NOT_SUBMITTED:
            raise ValueError("ModelRun submission is not proven absent")
        if self.status not in {
            ModelRunStatus.RUNNING,
            ModelRunStatus.WAITING_BACKGROUND,
            ModelRunStatus.NEEDS_REVIEW,
            ModelRunStatus.FAILED,
        }:
            raise ValueError("ModelRun is not eligible for pre-submission recovery")
        timestamp = now or datetime.now(UTC)
        self.status = ModelRunStatus.FAILED
        self.error_code = "bridge_pre_submission_failure"
        self.error_message = "Le ModelRun confirme que le fournisseur n'a pas reçu ce tour."
        self.error_details = {
            "pre_submission_proof": {
                "submission_state": self.submission_state.value,
                "submission_attempt": self.submission_attempt,
            }
        }
        self.finished_at = timestamp
        self.updated_at = timestamp

    def seal_verified_no_handoff(self, *, claim_id: UUID, now: datetime | None = None) -> None:
        """Seal this run after its exact external-effect claim proves zero handoff."""
        if self.status not in {
            ModelRunStatus.RUNNING,
            ModelRunStatus.WAITING_BACKGROUND,
            ModelRunStatus.NEEDS_REVIEW,
            ModelRunStatus.FAILED,
        }:
            raise ValueError("ModelRun is not eligible for no-handoff reconciliation")
        if (
            self.response_id is not None
            or self.output_references
            or self.raw_output_reference
            or self.raw_output_sha256 is not None
            or (self.raw_output_chars is not None and self.raw_output_chars != 0)
        ):
            raise ValueError("ModelRun has provider output and cannot be sealed as unsubmitted")
        if not isinstance(claim_id, UUID):
            raise TypeError("claim_id must be UUID")
        proof = {
            "source": "external_effect_claim",
            "claim_id": str(claim_id),
        }
        previous = (self.error_details or {}).get("pre_submission_proof")
        if (
            self.status is ModelRunStatus.FAILED
            and self.error_code == "bridge_pre_submission_failure"
            and previous == proof
            and self.submission_state is ModelSubmissionState.NOT_SUBMITTED
        ):
            return
        timestamp = now or datetime.now(UTC)
        self.status = ModelRunStatus.FAILED
        self.submission_state = ModelSubmissionState.NOT_SUBMITTED
        self.error_code = "bridge_pre_submission_failure"
        self.error_message = "Une preuve serveur confirme que Bridge n'a pas reçu ce tour."
        self.error_details = {"pre_submission_proof": proof}
        self.finished_at = timestamp
        self.updated_at = timestamp

    def adopt_recovery(
        self,
        *,
        output_reference: str,
        output_sha256: str,
        output_chars: int,
        provenance: str,
        actor_id: str,
        reason: str | None = None,
        bridge_response_id: str | None = None,
        source_model_run_id: UUID | None = None,
        now: datetime | None = None,
    ) -> None:
        allowed = {ModelRunStatus.NEEDS_REVIEW}
        if provenance in {"manual_import", "visible_recovery"}:
            allowed |= {
                ModelRunStatus.WAITING_BACKGROUND,
                ModelRunStatus.FAILED,
            }
        if (
            provenance == "visible_recovery"
            and self.backend is ModelBackend.CHATGPT_BRIDGE
            and self.status is ModelRunStatus.RUNNING
            and self.submission_state
            in {
                ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
                ModelSubmissionState.SUBMISSION_IN_PROGRESS,
            }
        ):
            allowed.add(ModelRunStatus.RUNNING)
        if self.status not in allowed:
            raise ValueError("Model run is not eligible for this recovery")
        if bridge_response_id and self.response_id and self.response_id != bridge_response_id:
            raise ValueError("Recovered response identity does not match the ModelRun")
        timestamp = now or datetime.now(UTC)
        previous = dict(self.error_details or {})
        recovery = {
            "provenance": provenance,
            "actor_id": actor_id,
            "adopted_at": timestamp.isoformat(),
            "source_model_run_id": str(source_model_run_id) if source_model_run_id else None,
        }
        if reason is not None:
            recovery["reason"] = reason[:512]
            recovery["sha256"] = output_sha256
        previous["recovery"] = recovery
        self.status = ModelRunStatus.SUCCEEDED
        self.submission_state = ModelSubmissionState.RESULT_OBTAINED
        self.response_id = bridge_response_id or self.response_id
        self.output_references = (*self.output_references, output_reference)
        self.raw_output_reference = output_reference
        self.raw_output_sha256 = output_sha256
        self.raw_output_chars = output_chars
        self.error_code = None
        self.error_message = None
        self.error_details = previous
        self.duration_ms = max(0, int((timestamp - self.started_at).total_seconds() * 1000))
        self.usage = self.usage or ModelUsage(estimated=True)
        self.finished_at = timestamp
        self.updated_at = timestamp

    def abandon_uncertain_submission(self, *, actor_id: str, reason: str) -> None:
        """Close this local attempt after explicit operator abandonment.

        The external outcome remains unknown; the operator's disposition is
        recorded separately and callers must use a new idempotency identity.
        """
        if self.status is not ModelRunStatus.NEEDS_REVIEW:
            raise ValueError("Only a ModelRun needing review can be abandoned")
        timestamp = datetime.now(UTC)
        self.status = ModelRunStatus.FAILED
        self.error_code = "operator_abandoned"
        self.error_message = "L'opérateur a abandonné cette tentative ambiguë."
        self.error_details = {
            **(self.error_details or {}),
            "operator_abandonment": {
                "actor_id": actor_id,
                "reason": " ".join(reason.split())[:512],
                "disposition": "operator_asserted_not_executed",
                "external_outcome": self.submission_state.value,
                "abandoned_at": timestamp.isoformat(),
            },
        }
        self.finished_at = timestamp
        self.updated_at = timestamp

    def succeed_manual_import(
        self,
        *,
        output_reference: str,
        output_sha256: str,
        output_chars: int,
        actor_id: str,
        now: datetime | None = None,
    ) -> None:
        """No model was called; usage is marked estimated. Provenance is stored under
        error_details["recovery"] (legacy key name, format expected by
        _has_recovery_provenance)."""
        if self.status is not ModelRunStatus.RUNNING:
            raise ValueError("A manual import can only complete a running run")
        timestamp = now or datetime.now(UTC)
        self.status = ModelRunStatus.SUCCEEDED
        self.output_references = (*self.output_references, output_reference)
        self.raw_output_reference = output_reference
        self.raw_output_sha256 = output_sha256
        self.raw_output_chars = output_chars
        self.duration_ms = 0
        self.usage = ModelUsage(estimated=True)
        self.error_code = None
        self.error_message = None
        self.error_details = {
            "recovery": {
                "provenance": "manual_import",
                "actor_id": actor_id,
                "adopted_at": timestamp.isoformat(),
                "source_model_run_id": None,
            }
        }
        self.finished_at = timestamp
        self.updated_at = timestamp

    def restart_after_certain_pre_submission_failure(self, *, now: datetime | None = None) -> None:
        """Allow explicit retry only when caller proved provider saw no request."""
        if self.status is not ModelRunStatus.FAILED:
            raise ValueError("Only failed ModelRuns can restart")
        if self.submission_state is not ModelSubmissionState.NOT_SUBMITTED:
            raise ValueError("ModelRun failure is not proven pre-submission")
        timestamp = now or datetime.now(UTC)
        self.status = ModelRunStatus.RUNNING
        self.error_code = None
        self.error_message = None
        self.finished_at = None
        self.updated_at = timestamp

    def mark_verified_terminal_failure(
        self, *, response_id: str | None = None, now: datetime | None = None
    ) -> None:
        """Record an explicit provider guarantee that this attempt has no answer."""
        if self.status not in {ModelRunStatus.RUNNING, ModelRunStatus.WAITING_BACKGROUND}:
            raise ValueError("Only active ModelRuns can record a terminal provider failure")
        if self.submission_state not in {
            ModelSubmissionState.SUBMISSION_IN_PROGRESS,
            ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
        }:
            raise ValueError("ModelRun has no unresolved provider submission")
        self.status = ModelRunStatus.RUNNING
        self.submission_state = ModelSubmissionState.VERIFIED_TERMINAL_FAILURE
        self.response_id = response_id or self.response_id
        self.updated_at = now or datetime.now(UTC)

    def mark_external_state_unknown(self, *, now: datetime | None = None) -> None:
        if self.submission_state in {
            ModelSubmissionState.SUBMISSION_IN_PROGRESS,
            ModelSubmissionState.EXTERNAL_STATE_UNKNOWN,
        }:
            self.submission_state = ModelSubmissionState.EXTERNAL_STATE_UNKNOWN
            self.updated_at = now or datetime.now(UTC)

    def reopen_after_confirmed_terminal_failure(self, *, now: datetime | None = None) -> None:
        """Release the submission claim once the provider closed this attempt as failed.

        Only a provider that stated a terminal failure for the exact attempt proves
        that no result will ever exist for it, so a new attempt cannot double-submit.
        """
        if self.status is not ModelRunStatus.RUNNING:
            raise ValueError("Only running ModelRuns can reopen a submission")
        if self.submission_state is not ModelSubmissionState.VERIFIED_TERMINAL_FAILURE:
            raise ValueError("ModelRun terminal failure was not verified")
        self.submission_state = ModelSubmissionState.NOT_SUBMITTED
        self.updated_at = now or datetime.now(UTC)

    def reopen_after_verified_reconciliation_failure(
        self, *, bridge_status: str, now: datetime | None = None
    ) -> None:
        """Make a Bridge-confirmed terminal failure eligible for the next attempt."""
        if self.status is not ModelRunStatus.NEEDS_REVIEW:
            raise ValueError("Only a ModelRun needing review can resolve a submission")
        if self.submission_state is not ModelSubmissionState.EXTERNAL_STATE_UNKNOWN:
            raise ValueError("ModelRun has no unresolved external submission")
        status = " ".join(bridge_status.split()).casefold()
        if status not in {
            "failed",
            "error",
            "cancelled",
            "canceled",
            "rejected",
            "not_found",
        }:
            raise ValueError("Bridge did not confirm a terminal failure")

        timestamp = now or datetime.now(UTC)
        previous_details = dict(self.error_details or {})
        previous_details["verified_terminal_failure"] = {
            "bridge_status": status,
            "bridge_request_id_sha256": (
                hashlib.sha256(self.bridge_request_id.encode()).hexdigest()
                if self.bridge_request_id
                else None
            ),
            "response_id": self.response_id,
            "verified_at": timestamp.isoformat(),
        }
        self.status = ModelRunStatus.RUNNING
        self.submission_state = ModelSubmissionState.VERIFIED_TERMINAL_FAILURE
        self.error_code = None
        self.error_message = None
        self.error_details = previous_details
        self.finished_at = None
        self.updated_at = timestamp
        self.response_id = None
        self.reopen_after_confirmed_terminal_failure(now=timestamp)

    def begin_submission_attempt(
        self, *, bridge_request_id: str | None = None, now: datetime | None = None
    ) -> int:
        """Claim and persist a new provider submission before contacting it."""
        if self.status is not ModelRunStatus.RUNNING:
            raise ValueError("Only running ModelRuns can be submitted")
        if self.submission_state is not ModelSubmissionState.NOT_SUBMITTED:
            raise ValueError("ModelRun submission is already claimed")
        self.submission_attempt += 1
        self.submission_state = ModelSubmissionState.EXTERNAL_STATE_UNKNOWN
        self.bridge_request_id = bridge_request_id
        self.updated_at = now or datetime.now(UTC)
        return self.submission_attempt

    def _require_active(self) -> None:
        if self.status not in {ModelRunStatus.RUNNING, ModelRunStatus.WAITING_BACKGROUND}:
            raise ValueError(f"Model run is already terminal: {self.status.value}")


@dataclass(frozen=True, slots=True)
class ModelOutputRejection:
    model_run_id: UUID
    path: tuple[str, ...]
    error_type: str
    value_sha256: str
    raw_output_reference: str
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
