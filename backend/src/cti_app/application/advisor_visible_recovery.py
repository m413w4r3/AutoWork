"""Human recovery of an advisor answer already visible in the Bridge UI.

This path adopts captured text as an unparsed consultation. It never submits a
generation request, derives findings, or creates evidence usable by the CTI
finding and plan materializers.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol
from uuid import UUID

from cti_app.application.bridge_investigator import make_investigation_conversation_id
from cti_app.application.evidence_recorder import ProductionEvidenceRecorder
from cti_app.application.investigation_advisor_tools import ADVISOR_SCHEMA_VERSION
from cti_app.application.investigation_consultations import (
    ADVISOR_CALL_OBJECT_TYPE,
    ADVISOR_CALL_SOURCE,
    ADVISOR_RESPONSE_OBJECT_TYPE,
    ADVISOR_RESPONSE_SOURCE,
    extract_advisor_consultation,
)
from cti_app.application.investigation_persistence import VersionConflictError
from cti_app.application.model_gateway import ModelGateway, ModelRunUnitOfWork
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.domain.external_effects import (
    ADVISOR_CONSULTATION_CLAIM_FAMILIES,
    EffectClaimState,
)
from cti_app.domain.investigation import (
    BudgetReservation,
    BudgetReservationStatus,
    EvidenceKind,
    ToolInvocation,
    ToolInvocationStatus,
)
from cti_app.domain.model_runs import (
    ModelBackend,
    ModelRun,
    ModelRunStatus,
    ModelSubmissionState,
    ModelTransport,
)

_BRIDGE_RUN_ID = re.compile(r"^[A-Za-z0-9._:-]{1,255}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_TIMEOUT_CODES = frozenset({"transport_outcome_unknown", "timeout", "bridge_timeout"})
_RECOVERY_LIMITATION = (
    "Réponse visible récupérée depuis Bridge ; texte consultatif non probant, "
    "non analysé et non utilisable comme preuve ou finding."
)


class VisibleRecoveryBridge(Protocol):
    async def reconcile_bridge_submission(self, idempotency_key: str) -> dict[str, Any]: ...

    async def preview_visible_recovery(self, bridge_run_id: str) -> dict[str, Any]: ...


class AdvisorVisibleRecoveryError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class AdvisorVisibleRecoveryResult:
    invocation: ToolInvocation
    text: str
    sha256: str
    response_observation_id: UUID
    bridge_run_id: str | None
    actor_id: str
    reason: str
    idempotent_replay: bool = False
    provenance: str = "visible_recovery"


class AdvisorVisibleRecoveryService:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], Any],
        model_gateway: ModelGateway,
        bridge: VisibleRecoveryBridge | None,
        artifact_store: ProductionArtifactStore,
        claim_lookup: Callable[[UUID, UUID], Awaitable[Any]],
        authorization_check: Callable[[UUID], Awaitable[None]] | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._model_gateway = model_gateway
        self._bridge = bridge
        self._artifact_store = artifact_store
        self._claim_lookup = claim_lookup
        self._authorization_check = authorization_check

    async def recover(
        self,
        *,
        investigation_id: UUID,
        invocation_id: UUID,
        expected_version: int,
        idempotency_key: str,
        reason: str,
        actor_id: str,
    ) -> AdvisorVisibleRecoveryResult:
        clean_reason = " ".join(reason.split())
        if not clean_reason:
            raise AdvisorVisibleRecoveryError(
                "reason_required", "Le motif est obligatoire.", status_code=422
            )
        if not actor_id.strip() or not idempotency_key.strip():
            raise AdvisorVisibleRecoveryError(
                "recovery_request_invalid",
                "L'acteur et la clé d'idempotence sont obligatoires.",
                status_code=422,
            )

        async with self._uow_factory() as uow:
            invocation = await uow.tool_invocations.get(invocation_id)
            if invocation is None or invocation.investigation_id != investigation_id:
                raise AdvisorVisibleRecoveryError(
                    "invocation_not_eligible", "Cette invocation n'est pas récupérable."
                )
            if invocation.tool_name != "advisor.consult":
                raise AdvisorVisibleRecoveryError(
                    "invocation_not_eligible", "Seule une consultation Bridge est récupérable."
                )
            if invocation.status is ToolInvocationStatus.SUCCEEDED:
                replay = await self._replay_if_same_request(
                    uow,
                    invocation,
                    expected_version=expected_version,
                    idempotency_key=idempotency_key,
                    reason=clean_reason,
                    actor_id=actor_id,
                )
                if replay is not None:
                    return replay
                raise AdvisorVisibleRecoveryError(
                    "already_adopted", "Une réponse est déjà associée à cette consultation."
                )
            if invocation.version != expected_version:
                raise AdvisorVisibleRecoveryError(
                    "stale_invocation_version", "La version de l'invocation a changé."
                )
            if invocation.status not in {
                ToolInvocationStatus.NEEDS_REVIEW,
                ToolInvocationStatus.RUNNING,
            }:
                raise AdvisorVisibleRecoveryError(
                    "invocation_not_eligible",
                    "Cette invocation n'est pas dans un état récupérable.",
                )

            claims = await self._claim_lookup(investigation_id, invocation_id)
            claim, run, _turn = await self._resolve_claim(uow, investigation_id, invocation, claims)
            if _value(getattr(run, "status", None)) == ModelRunStatus.SUCCEEDED.value:
                raise AdvisorVisibleRecoveryError(
                    "already_adopted", "Une sortie est déjà adoptée pour ce ModelRun."
                )
            self._require_eligible_run(invocation, run)
            bridge_request_id = getattr(run, "bridge_request_id", None)

        await self._check_authorization(investigation_id)
        bridge_run_id = getattr(run, "response_id", None)
        if not isinstance(bridge_run_id, str) or not bridge_run_id:
            if not isinstance(bridge_request_id, str) or not bridge_request_id:
                raise AdvisorVisibleRecoveryError(
                    "bridge_run_unresolved", "L'identité du run Bridge est introuvable."
                )
            if _value(getattr(run, "transport", None)) != ModelTransport.OPENAI_RESPONSES.value:
                raise AdvisorVisibleRecoveryError(
                    "bridge_run_unresolved",
                    "Le transport Bridge ne possède pas de résolution de run vérifiée "
                    "en lecture seule.",
                )
            if self._bridge is None:
                raise AdvisorVisibleRecoveryError(
                    "bridge_run_unresolved", "Le run Bridge ne peut pas être résolu."
                )
            try:
                snapshot = await self._bridge.reconcile_bridge_submission(bridge_request_id)
            except Exception as exc:
                raise AdvisorVisibleRecoveryError(
                    "bridge_run_unresolved", "Le run Bridge ne peut pas être résolu."
                ) from exc
            candidate = snapshot.get("bridge_run_id") or snapshot.get("id")
            bridge_run_id = candidate if isinstance(candidate, str) else None
        if not isinstance(bridge_run_id, str) or not _BRIDGE_RUN_ID.fullmatch(bridge_run_id):
            raise AdvisorVisibleRecoveryError(
                "bridge_run_unresolved", "L'identité du run Bridge renvoyée est invalide."
            )
        if self._bridge is None:
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "La capture de la réponse visible est indisponible."
            )
        await self._check_authorization(investigation_id)
        try:
            preview = await self._bridge.preview_visible_recovery(bridge_run_id)
        except Exception as exc:
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "La réponse visible n'est pas récupérable."
            ) from exc
        if preview.get("bridge_run_id") != bridge_run_id:
            raise AdvisorVisibleRecoveryError(
                "bridge_run_unresolved", "Bridge a renvoyé un autre run que celui ciblé."
            )
        text = preview.get("text")
        if not isinstance(text, str) or not text.strip():
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "Aucun texte visible n'est disponible."
            )
        content = text.encode("utf-8")
        digest = hashlib.sha256(content).hexdigest()
        declared_digest = preview.get("sha256") or preview.get("text_sha256")
        if declared_digest is not None and declared_digest != digest:
            raise AdvisorVisibleRecoveryError(
                "visible_text_sha256_mismatch", "Le SHA-256 du texte visible ne correspond pas."
            )
        try:
            raw_response_blob_id = await self._artifact_store.put_bytes(
                content,
                bucket="model-outputs",
                mime_type="text/plain; charset=utf-8",
            )
        except Exception as exc:
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "La réponse récupérée ne peut pas être archivée."
            ) from exc

        response: dict[str, Any] = {}
        updated_invocation: ToolInvocation | None = None

        async def persist_consultation(
            recovery_uow: ModelRunUnitOfWork,
            adopted_run: ModelRun,
            _output_reference: str,
            adopted_sha256: str,
        ) -> None:
            nonlocal updated_invocation
            if adopted_sha256 != digest:
                raise AdvisorVisibleRecoveryError(
                    "visible_text_sha256_mismatch",
                    "Le SHA-256 adopté ne correspond pas au texte visible.",
                )
            invocation_repo = getattr(recovery_uow, "tool_invocations", None)
            observation_repo = getattr(recovery_uow, "evidence_observations", None)
            if invocation_repo is None or observation_repo is None:
                raise AdvisorVisibleRecoveryError(
                    "recovery_unavailable",
                    "Le registre consultatif n'est pas disponible.",
                    status_code=503,
                )
            current = await invocation_repo.get(invocation_id)
            if (
                current is None
                or current.investigation_id != investigation_id
                or current.version != expected_version
            ):
                raise AdvisorVisibleRecoveryError(
                    "stale_invocation_version", "La version de l'invocation a changé."
                )
            if current.status is not invocation.status or current.status not in {
                ToolInvocationStatus.NEEDS_REVIEW,
                ToolInvocationStatus.RUNNING,
            }:
                raise AdvisorVisibleRecoveryError(
                    "invocation_not_eligible",
                    "Cette invocation n'est plus dans un état récupérable.",
                )
            recovery = (adopted_run.error_details or {}).get("recovery")
            if (
                adopted_run.backend is not ModelBackend.CHATGPT_BRIDGE
                or adopted_run.status is not ModelRunStatus.SUCCEEDED
                or not isinstance(recovery, Mapping)
                or recovery.get("provenance") != "visible_recovery"
                or adopted_run.raw_output_sha256 != digest
            ):
                raise AdvisorVisibleRecoveryError(
                    "already_adopted", "Le ModelRun ne correspond pas à cette récupération visible."
                )
            audit = {
                "provenance": "visible_recovery",
                "actor_id": actor_id,
                "reason": clean_reason,
                "sha256": digest,
                "bridge_run_id": bridge_run_id,
                "idempotency_key": idempotency_key,
                "expected_version": expected_version,
            }
            consultation_type = current.normalized_parameters.get("consultation_type")
            if not isinstance(consultation_type, str) or not consultation_type.strip():
                consultation_type = "unknown"
            call_payload = {
                "schema": "operator-advisor-call.v1",
                "consultation_type": consultation_type,
                "advisor_status": "recovered_visible",
                "submission_status": "completed",
                "submission_state": ModelSubmissionState.RESULT_OBTAINED.value,
                "output_sha256": digest,
                "advisory_only": True,
                "non_probative": True,
                "is_evidence": False,
                "visible_recovery": audit,
                "output": {
                    "advisor_status": "recovered_visible",
                    "parse_status": "unparsed",
                    "readable": True,
                    "usable": False,
                    "advisory_only": True,
                    "non_probative": True,
                    "is_evidence": False,
                    "advisory_text": text,
                    "output_sha256": digest,
                    "extracted_elements": {},
                    "visible_recovery": audit,
                },
            }
            recovery_identity = hashlib.sha256(
                f"{invocation_id}:{idempotency_key}".encode()
            ).hexdigest()
            recorder = ProductionEvidenceRecorder(
                self._artifact_store,
                observation_repo,
                max_payload_bytes=None,
            )
            call_observation = await recorder.record_json(
                investigation_id=investigation_id,
                kind=EvidenceKind.OTHER,
                payload=call_payload,
                source=ADVISOR_CALL_SOURCE,
                source_version=ADVISOR_SCHEMA_VERSION,
                object_type=ADVISOR_CALL_OBJECT_TYPE,
                object_id=consultation_type,
                limitations=(_RECOVERY_LIMITATION,),
                invocation_ref=invocation_id,
                idempotency_key=f"visible-recovery:{recovery_identity}:call",
            )
            response_payload = {
                "schema": "operator-advisor-response-link.v1",
                "stage": "response_received",
                "consultation_type": consultation_type,
                "idempotency_key": current.operation_key,
                "raw_response_blob_id": str(raw_response_blob_id),
                "raw_response_sha256": digest,
                "response_bytes": len(content),
                "submission_status": "completed",
                "submission_state": ModelSubmissionState.RESULT_OBTAINED.value,
                "advisory_only": True,
                "non_probative": True,
                "is_evidence": False,
                "visible_recovery": audit,
            }
            response_observation = await recorder.record_json(
                investigation_id=investigation_id,
                kind=EvidenceKind.OTHER,
                payload=response_payload,
                source=ADVISOR_RESPONSE_SOURCE,
                source_version=ADVISOR_SCHEMA_VERSION,
                object_type=ADVISOR_RESPONSE_OBJECT_TYPE,
                object_id=current.operation_key,
                limitations=(_RECOVERY_LIMITATION,),
                invocation_ref=invocation_id,
                idempotency_key=f"visible-recovery:{recovery_identity}:response",
            )
            try:
                envelope_repo = getattr(recovery_uow, "investigation_envelopes", None)
                if current.reserved_budget and envelope_repo is not None:
                    envelope = await envelope_repo.get_for_update(investigation_id)
                    if envelope is not None:
                        copied_budget = replace(
                            envelope.budget,
                            _reservations={
                                item.operation_key: item for item in envelope.budget.reservations
                            },
                        )
                        envelope = replace(envelope, budget=copied_budget)
                        reservation = next(
                            (
                                item
                                for item in envelope.budget.reservations
                                if item.operation_key == current.operation_key
                            ),
                            None,
                        )
                        expected_reservation = BudgetReservation(
                            operation_key=current.operation_key,
                            amounts=current.reserved_budget,
                        )
                        if reservation is None or (
                            reservation.status is BudgetReservationStatus.RESERVED
                            and reservation.amounts != expected_reservation.amounts
                        ):
                            reservation = envelope.budget.restore_reservation(expected_reservation)
                        if reservation.status is BudgetReservationStatus.RESERVED:
                            envelope.budget.commit(
                                current.operation_key, dict(current.reserved_budget)
                            )
                            await envelope_repo.save_if_version(
                                replace(envelope, version=envelope.version + 1),
                                expected_version=envelope.version,
                            )
                claim_resolver = getattr(recovery_uow, "advisor_visible_recovery_claims", None)
                resolve_visible_recovery = getattr(claim_resolver, "resolve_visible_recovery", None)
                if not callable(resolve_visible_recovery):
                    raise AdvisorVisibleRecoveryError(
                        "recovery_unavailable",
                        "Le règlement de la claim Bridge n'est pas disponible.",
                        status_code=503,
                    )
                settled = await resolve_visible_recovery(
                    claim_id=claim.id,
                    investigation_id=investigation_id,
                    invocation_id=invocation_id,
                    model_run_id=adopted_run.id,
                    bridge_turn_id=claim.bridge_turn_id,
                    response_observation_id=response_observation.id,
                    response_observation_sha256=response_observation.sha256,
                    response_sha256=digest,
                )
                if not settled:
                    raise AdvisorVisibleRecoveryError(
                        "stale_effect_claim",
                        "La claim Bridge a changé pendant la récupération.",
                    )
                updated_invocation = current.adopt_advisor_visible_recovery(
                    response_refs=(call_observation.id, response_observation.id),
                    consumed_budget=current.reserved_budget,
                )
                updated_invocation = await invocation_repo.update_if_version(
                    updated_invocation,
                    expected_version=expected_version,
                )
            except VersionConflictError as exc:
                raise AdvisorVisibleRecoveryError(
                    "stale_invocation_version", "La version de l'invocation a changé."
                ) from exc
            response.update(
                response_observation_id=response_observation.id,
                call_observation_id=call_observation.id,
            )

        try:
            await self._check_authorization(investigation_id)
            adopted_run = await self._model_gateway.adopt_recovery_output(
                run.id,
                content,
                provenance="visible_recovery",
                actor_id=actor_id,
                recovery_reason=clean_reason,
                external_turn_id=None,
                bridge_response_id=bridge_run_id,
                atomic_recovery_effect=persist_consultation,
            )
        except AdvisorVisibleRecoveryError:
            raise
        except Exception as exc:
            raise AdvisorVisibleRecoveryError(
                "already_adopted"
                if getattr(run, "status", None) is ModelRunStatus.SUCCEEDED
                else "recovery_unavailable",
                "Le résultat visible ne peut pas être adopté dans l'état courant.",
            ) from exc
        if getattr(adopted_run, "raw_output_sha256", None) != digest:
            raise AdvisorVisibleRecoveryError(
                "visible_text_sha256_mismatch",
                "Le SHA-256 adopté ne correspond pas au texte visible.",
            )
        if updated_invocation is None or "response_observation_id" not in response:
            already_adopted = False
            async with self._uow_factory() as retry_uow:
                latest = await retry_uow.tool_invocations.get(invocation_id)
                if latest is not None and latest.status is ToolInvocationStatus.SUCCEEDED:
                    already_adopted = True
                    replay = await self._replay_if_same_request(
                        retry_uow,
                        latest,
                        expected_version=expected_version,
                        idempotency_key=idempotency_key,
                        reason=clean_reason,
                        actor_id=actor_id,
                    )
                    if replay is not None:
                        return replay
            if already_adopted:
                raise AdvisorVisibleRecoveryError(
                    "already_adopted", "Une réponse a déjà été adoptée pour cette consultation."
                )
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable",
                "L'adoption consultative n'a pas été persistée.",
                status_code=503,
            )
        return AdvisorVisibleRecoveryResult(
            invocation=updated_invocation,
            text=text,
            sha256=digest,
            response_observation_id=response["response_observation_id"],
            bridge_run_id=bridge_run_id,
            actor_id=actor_id,
            reason=clean_reason,
        )

    async def _resolve_claim(
        self,
        uow: Any,
        investigation_id: UUID,
        invocation: ToolInvocation,
        claims: Any,
    ) -> tuple[Any, ModelRun, Any]:
        if not isinstance(claims, (tuple, list)):
            claims = ()
        valid = [
            claim
            for claim in claims
            if getattr(claim, "investigation_id", None) == investigation_id
            and getattr(claim, "invocation_id", None) == invocation.id
            and _value(getattr(claim, "family", None)) in ADVISOR_CONSULTATION_CLAIM_FAMILIES
            and _value(getattr(claim, "provider", None)) == "bridge"
            and getattr(claim, "model_run_id", None) is not None
            and getattr(claim, "bridge_turn_id", None) is not None
            and _claim_matches_invocation_state(invocation.status, claim)
        ]
        unique = {(claim.model_run_id, claim.bridge_turn_id): claim for claim in valid}
        if len(unique) != 1:
            associated = [
                claim
                for claim in claims
                if getattr(claim, "investigation_id", None) == investigation_id
                and getattr(claim, "invocation_id", None) == invocation.id
                and _value(getattr(claim, "family", None)) in ADVISOR_CONSULTATION_CLAIM_FAMILIES
                and _value(getattr(claim, "provider", None)) == "bridge"
                and getattr(claim, "model_run_id", None) is not None
                and getattr(claim, "bridge_turn_id", None) is not None
            ]
            if associated:
                raise AdvisorVisibleRecoveryError(
                    "invocation_not_eligible",
                    "La claim Bridge ne prouve pas un handoff récupérable pour cette invocation.",
                )
            raise AdvisorVisibleRecoveryError(
                "bridge_run_unresolved", "L'identité de la tentative Bridge est introuvable."
            )
        claim = next(iter(unique.values()))
        run = await uow.model_runs.get(claim.model_run_id)
        turn = await uow.model_conversation_turns.get(claim.bridge_turn_id)
        if (
            run is None
            or turn is None
            or turn.model_run_id != run.id
            or turn.conversation_id != make_investigation_conversation_id(investigation_id)
        ):
            raise AdvisorVisibleRecoveryError(
                "bridge_run_unresolved", "Le ModelRun ou le tour Bridge est introuvable."
            )
        return claim, run, turn

    async def _check_authorization(self, investigation_id: UUID) -> None:
        if self._authorization_check is not None:
            await self._authorization_check(investigation_id)

    @staticmethod
    def _require_eligible_run(invocation: ToolInvocation, run: ModelRun) -> None:
        if run.backend is not ModelBackend.CHATGPT_BRIDGE:
            raise AdvisorVisibleRecoveryError(
                "invocation_not_eligible", "Cette invocation ne cible pas le Bridge."
            )
        state = _value(run.submission_state)
        run_status = _value(run.status)
        error_code = str(getattr(run, "error_code", "") or "").casefold()
        if invocation.status not in {
            ToolInvocationStatus.NEEDS_REVIEW,
            ToolInvocationStatus.RUNNING,
        }:
            raise AdvisorVisibleRecoveryError(
                "invocation_not_eligible",
                "Cette invocation n'est pas dans un état récupérable.",
            )
        if not (
            state == ModelSubmissionState.EXTERNAL_STATE_UNKNOWN.value
            or error_code in _TIMEOUT_CODES
            or "timeout" in error_code
        ):
            raise AdvisorVisibleRecoveryError(
                "invocation_not_eligible",
                "La réconciliation est réservée à une issue transport inconnue ou à un timeout.",
            )
        if run_status not in {
            ModelRunStatus.RUNNING.value,
            ModelRunStatus.NEEDS_REVIEW.value,
        }:
            raise AdvisorVisibleRecoveryError(
                "invocation_not_eligible", "Le ModelRun n'est pas dans un état récupérable."
            )
        if state not in {
            ModelSubmissionState.EXTERNAL_STATE_UNKNOWN.value,
            ModelSubmissionState.SUBMISSION_IN_PROGRESS.value,
        }:
            raise AdvisorVisibleRecoveryError(
                "invocation_not_eligible", "Le ModelRun ne porte pas de soumission ambiguë."
            )

    async def _replay_if_same_request(
        self,
        uow: Any,
        invocation: ToolInvocation,
        *,
        expected_version: int,
        idempotency_key: str,
        reason: str,
        actor_id: str,
    ) -> AdvisorVisibleRecoveryResult | None:
        observations = await uow.evidence_observations.list_for_investigation(
            invocation.investigation_id
        )
        extract = await extract_advisor_consultation(invocation, observations, self._artifact_store)
        visible = extract.output.get("visible_recovery")
        if not isinstance(visible, Mapping) or visible.get("idempotency_key") != idempotency_key:
            return None
        if (
            visible.get("reason") != reason
            or visible.get("actor_id") != actor_id
            or visible.get("expected_version") != expected_version
        ):
            raise AdvisorVisibleRecoveryError(
                "idempotency_conflict", "La clé d'idempotence est réutilisée avec un autre motif."
            )
        if extract.advisory_text is None or extract.output_sha256 is None:
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "La réponse récupérée n'est plus lisible."
            )
        response = next(
            (
                item
                for item in observations
                if item.id == extract.response_observation_id
                and item.source == ADVISOR_RESPONSE_SOURCE
                and item.object_type == ADVISOR_RESPONSE_OBJECT_TYPE
            ),
            None,
        )
        if response is None:
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "L'observation de réponse récupérée est introuvable."
            )
        response_payload = await self._artifact_store.read_json(response.blob_id, max_bytes=None)
        raw_response_blob_id = response_payload.get("raw_response_blob_id")
        raw_response_sha256 = response_payload.get("raw_response_sha256")
        if not isinstance(raw_response_blob_id, str) or not isinstance(raw_response_sha256, str):
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "Le lien vers les octets de la réponse est incomplet."
            )
        try:
            replay_text = await self._artifact_store.read_bytes(
                UUID(raw_response_blob_id), max_bytes=None
            )
        except Exception as exc:
            raise AdvisorVisibleRecoveryError(
                "recovery_unavailable", "Les octets de la réponse récupérée sont illisibles."
            ) from exc
        if (
            hashlib.sha256(replay_text).hexdigest() != raw_response_sha256
            or raw_response_sha256 != extract.output_sha256
        ):
            raise AdvisorVisibleRecoveryError(
                "visible_text_sha256_mismatch",
                "Le SHA-256 archivé ne correspond pas au texte visible.",
            )
        return AdvisorVisibleRecoveryResult(
            invocation=invocation,
            text=replay_text.decode("utf-8"),
            sha256=raw_response_sha256,
            response_observation_id=response.id,
            bridge_run_id=(
                visible.get("bridge_run_id")
                if isinstance(visible.get("bridge_run_id"), str)
                else None
            ),
            actor_id=actor_id,
            reason=reason,
            idempotent_replay=True,
        )


def _value(value: object) -> object:
    return getattr(value, "value", value)


def _claim_matches_invocation_state(invocation_status: object, claim: Any) -> bool:
    if getattr(claim, "handoff_established", False) is not True:
        return False
    claim_state = _value(getattr(claim, "state", None))
    if invocation_status is ToolInvocationStatus.NEEDS_REVIEW:
        return claim_state == EffectClaimState.NEEDS_REVIEW.value
    if invocation_status is ToolInvocationStatus.RUNNING:
        return claim_state == EffectClaimState.CONSUMED.value
    return False
