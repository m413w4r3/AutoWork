/** Human confirmed recovery of a response already visible in Bridge. */

import { useState, type FormEvent } from "react";

import { createIdempotencyKey, toWorkshopApiError } from "../api/client";
import {
  useDeclareIrrecoverableAdvisorInvocation,
  useRecoverVisibleAdvisorResponse,
  type IrrecoverableAdvisorDecisionResponseV1,
  type InvestigationConsultationV1,
  type VisibleAdvisorRecoveryResponseV1,
} from "../api/plans";

function recoveryRefusalText(
  error: unknown,
  irrecoverableDecisionAvailable: boolean,
): string {
  const code = toWorkshopApiError(error).code;
  const nextAction = irrecoverableDecisionAvailable
    ? "Relancez cette consultation depuis le registre ou déclarez-la irrécupérable ci-dessous."
    : "Relancez cette consultation depuis le registre.";
  if (code === "bridge_run_unresolved") {
    return `Récupération non effectuée : le run Bridge associé n'a pas pu être résolu (${code}). Aucun texte n'a été adopté. ${nextAction}`;
  }
  if (code === "recovery_unavailable") {
    return `Récupération non effectuée : Bridge n'a pas fourni d'aperçu textuel récupérable (${code}). Aucun texte n'a été adopté. ${nextAction}`;
  }
  return `Récupération refusée : ${code}. Aucun texte n'a été adopté. ${nextAction}`;
}

export function VisibleAdvisorRecoveryAction({
  investigationId,
  consultation,
}: {
  investigationId: string;
  consultation: InvestigationConsultationV1;
}) {
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [idempotencyKey, setIdempotencyKey] = useState<string | null>(null);
  const [result, setResult] = useState<VisibleAdvisorRecoveryResponseV1 | null>(
    null,
  );
  const [irrecoverableReason, setIrrecoverableReason] = useState("");
  const [irrecoverableKey, setIrrecoverableKey] = useState<string | null>(null);
  const [irrecoverableResult, setIrrecoverableResult] =
    useState<IrrecoverableAdvisorDecisionResponseV1 | null>(null);
  const recovery = useRecoverVisibleAdvisorResponse(investigationId);
  const irrecoverable =
    useDeclareIrrecoverableAdvisorInvocation(investigationId);
  const unavailableReason = consultation.visible_recovery_disabled_reason;
  const canSubmit =
    consultation.visible_recovery_eligible &&
    reason.trim().length > 0 &&
    confirmed &&
    !recovery.isPending;
  const canDeclareIrrecoverable =
    consultation.invocation_status === "needs_review" &&
    irrecoverableReason.trim().length > 0 &&
    !irrecoverable.isPending;

  function resetRequest(nextReason: string) {
    setReason(nextReason);
    setConfirmed(false);
    setIdempotencyKey(null);
    setResult(null);
    recovery.reset();
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit) return;
    const key = idempotencyKey ?? createIdempotencyKey();
    setIdempotencyKey(key);
    recovery.mutate(
      {
        invocationId: consultation.invocation_id,
        input: { expected_version: consultation.invocation_version, reason },
        idempotencyKey: key,
      },
      { onSuccess: setResult },
    );
  }

  function submitIrrecoverable(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canDeclareIrrecoverable) return;
    const key = irrecoverableKey ?? createIdempotencyKey();
    setIrrecoverableKey(key);
    irrecoverable.mutate(
      {
        invocationId: consultation.invocation_id,
        input: {
          expected_version: consultation.invocation_version,
          reason: irrecoverableReason,
        },
        idempotencyKey: key,
      },
      { onSuccess: setIrrecoverableResult },
    );
  }

  return (
    <section
      className="m24-visible-recovery"
      aria-label="Récupération visible Bridge"
    >
      {result === null ? (
        <form onSubmit={submit}>
          <label>
            Motif de récupération
            <textarea
              required
              minLength={1}
              maxLength={4000}
              value={reason}
              disabled={
                !consultation.visible_recovery_eligible || recovery.isPending
              }
              onChange={(event) => resetRequest(event.currentTarget.value)}
            />
          </label>
          <label>
            <input
              type="checkbox"
              checked={confirmed}
              disabled={
                !consultation.visible_recovery_eligible || recovery.isPending
              }
              onChange={(event) => setConfirmed(event.currentTarget.checked)}
            />
            Je confirme récupérer le texte actuellement visible comme avis non
            probant.
          </label>
          <button type="submit" disabled={!canSubmit}>
            {recovery.isPending
              ? "Récupération en cours…"
              : "Récupérer la réponse visible"}
          </button>
          {!consultation.visible_recovery_eligible &&
          unavailableReason !== null ? (
            <p className="m24-muted" role="status">
              Récupération désactivée : {unavailableReason}. Aucun texte n'a
              été adopté.
              {consultation.invocation_status === "needs_review"
                ? " Relancez cette consultation depuis le registre ou déclarez-la irrécupérable ci-dessous."
                : ""}
            </p>
          ) : null}
          {recovery.isError && irrecoverableResult === null ? (
            <p className="error-message" role="alert">
              {recoveryRefusalText(
                recovery.error,
                consultation.invocation_status === "needs_review",
              )}
            </p>
          ) : null}
        </form>
      ) : (
        <div aria-live="polite">
          <p>
            <strong>Avis Bridge récupéré — non probant</strong>
          </p>
          <p>
            SHA-256 : <code>{result.sha256}</code>
          </p>
          <pre className="m24-bridge-response__text">{result.text}</pre>
        </div>
      )}
      {irrecoverableResult !== null ? (
        <p role="status">
          Consultation déclarée irrécupérable. AutoWork clôt le suivi sans
          conclure au résultat de Bridge.
        </p>
      ) : consultation.invocation_status === "needs_review" ? (
        <form onSubmit={submitIrrecoverable}>
          <label>
            Motif de déclaration irrécupérable
            <textarea
              required
              minLength={1}
              maxLength={4000}
              value={irrecoverableReason}
              disabled={irrecoverable.isPending}
              onChange={(event) => {
                setIrrecoverableReason(event.currentTarget.value);
                setIrrecoverableKey(null);
                setIrrecoverableResult(null);
                irrecoverable.reset();
              }}
            />
          </label>
          <button type="submit" disabled={!canDeclareIrrecoverable}>
            {irrecoverable.isPending
              ? "Enregistrement de la décision…"
              : "Déclarer la consultation irrécupérable"}
          </button>
          {irrecoverable.isError ? (
            <p className="error-message" role="alert">
              {toWorkshopApiError(irrecoverable.error).code ===
              "stale_invocation_version"
                ? "La consultation a changé. Rechargez le registre avant de décider."
                : `Décision refusée : ${toWorkshopApiError(irrecoverable.error).code}. Aucune clôture n'a été enregistrée.`}
            </p>
          ) : null}
        </form>
      ) : null}
    </section>
  );
}
