/** Human confirmed recovery of a response already visible in Bridge. */

import { useState, type FormEvent } from "react";

import { createIdempotencyKey, toWorkshopApiError } from "../api/client";
import {
  useRecoverVisibleAdvisorResponse,
  type InvestigationConsultationV1,
  type VisibleAdvisorRecoveryResponseV1,
} from "../api/plans";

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
  const recovery = useRecoverVisibleAdvisorResponse(investigationId);
  const unavailableReason = consultation.visible_recovery_disabled_reason;
  const canSubmit =
    consultation.visible_recovery_eligible &&
    reason.trim().length > 0 &&
    confirmed &&
    !recovery.isPending;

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
              Récupération désactivée : {unavailableReason}
            </p>
          ) : null}
          {recovery.isError ? (
            <p className="error-message" role="alert">
              Récupération refusée : {toWorkshopApiError(recovery.error).code}.
              Corrigez le motif si nécessaire, puis réessayez.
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
    </section>
  );
}
