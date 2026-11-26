import { useEffect, useState } from "react";
import { createPortal } from "react-dom";

import type { EditorialThreadRead } from "../../api/editorialWorkspace";

interface ReconcileStatus {
  isPending: boolean;
  isSuccess: boolean;
  isError: boolean;
  message: string | null;
  errorMessage: string | null;
  belongsToCurrentTarget: boolean;
}

interface StartSessionStatus {
  isPending: boolean;
  isSuccess: boolean;
  isError: boolean;
  errorMessage: string | null;
  belongsToCurrentTarget: boolean;
}

interface AbandonStatus {
  isPending: boolean;
  isSuccess: boolean;
  isError: boolean;
  message: string | null;
  errorMessage: string | null;
  belongsToCurrentTarget: boolean;
}

interface EditorialConversationStatusProps {
  data: EditorialThreadRead | undefined;
  isPending: boolean;
  queryErrorMessage: string | null;
  reconcile: ReconcileStatus;
  startSession: StartSessionStatus;
  abandon: AbandonStatus;
  onReconcile: () => void;
  onStartSession: () => void;
  onAbandon: (reason: string) => void;
  /** True when the Discussion tab is hidden by another inspector tab. */
  announceInPortal?: boolean;
}

/**
 * Renders the bridge-status live region at the document root so an
 * asynchronous reply is still announced while the Discussion panel itself is
 * `display: none` (inactive tab).
 */
function BridgeStatusAnnouncement({ text }: { text: string }) {
  const [container, setContainer] = useState<HTMLElement | null>(null);
  useEffect(() => {
    setContainer(document.body);
  }, []);
  if (!container) return null;
  return createPortal(
    <p
      className="editorial-visually-hidden"
      role="status"
      aria-live="polite"
      aria-atomic="true"
      data-testid="editorial-bridge-status-live"
    >
      {text}
    </p>,
    container,
  );
}

const bridgeLabels: Record<EditorialThreadRead["bridge_status"], string> = {
  ready: "La discussion est prête.",
  waiting_for_capacity:
    "Votre demande attend qu’une capacité Bridge soit disponible. Son état sera suivi dans ce fil.",
  generating:
    "Bridge traite votre demande. L’état sera mis à jour dans ce fil.",
  reply_available:
    "Une réponse est disponible dans ce fil. Consultez-la avant toute décision.",
  refused:
    "Bridge a refusé la demande. Aucune modification canonique n’a été appliquée.",
  session_lost:
    "Cette session Bridge est perdue. Ouvrez un nouveau fil pour poursuivre",
  reconciliation_required:
    "L’état de votre envoi est incertain. Vérifiez son état dans ce fil avant de continuer ; la demande ne sera pas renvoyée automatiquement.",
};

export function EditorialConversationStatus({
  data,
  isPending,
  queryErrorMessage,
  reconcile,
  startSession,
  abandon,
  onReconcile,
  onStartSession,
  onAbandon,
  announceInPortal = false,
}: EditorialConversationStatusProps) {
  const [abandonReason, setAbandonReason] = useState("");
  const bridgeStatusText =
    data && data.kind !== "unopened" ? bridgeLabels[data.bridge_status] : null;
  const capacityHolder =
    data?.kind === "open" ? data.bridge_capacity_holder : null;
  return (
    <>
      {isPending ? <p role="status">Chargement de la discussion…</p> : null}
      {queryErrorMessage ? <p role="alert">{queryErrorMessage}</p> : null}
      {data?.kind === "unopened" ? (
        <p>Aucune discussion n’a encore été ouverte pour ce bloc.</p>
      ) : null}
      {data?.kind === "stale" ? (
        <p role="status">
          {data.binding_state === "ambiguous"
            ? "L’identité de ce paragraphe historique est ambiguë."
            : "Ce paragraphe a changé. Rechargez l’atelier."}
        </p>
      ) : null}
      {data && data.kind !== "unopened" ? (
        <>
          {data.origin ? (
            <p className="editorial-conversation__origin">
              Version de référence du fil : v{data.origin.artifact_version}
            </p>
          ) : null}
          {!announceInPortal ? (
            <p role="status" aria-live="polite" aria-atomic="true">
              {bridgeStatusText}
            </p>
          ) : null}
          {data.bridge_status === "reconciliation_required" ? (
            <>
              <button
                className="editorial-conversation__reconcile"
                type="button"
                disabled={reconcile.isPending || abandon.isPending}
                onClick={onReconcile}
              >
                {reconcile.isPending
                  ? "Vérification en cours…"
                  : "Vérifier l’état de l’envoi"}
              </button>
              <label className="editorial-conversation__abandon-reason">
                Raison obligatoire pour abandonner ce tour
                <textarea
                  value={abandonReason}
                  maxLength={1000}
                  rows={2}
                  onChange={(event) =>
                    setAbandonReason(event.currentTarget.value)
                  }
                />
              </label>
              <button
                className="editorial-conversation__abandon"
                type="button"
                disabled={abandon.isPending || !abandonReason.trim()}
                onClick={() => onAbandon(abandonReason)}
              >
                {abandon.isPending
                  ? "Abandon en cours…"
                  : "Abandonner ce tour et libérer le Bridge"}
              </button>
            </>
          ) : null}
          {data.bridge_status === "waiting_for_capacity" && capacityHolder ? (
            <p
              className="editorial-conversation__capacity-holder"
              role={capacityHolder.attention_required ? "alert" : "status"}
              data-testid="editorial-bridge-capacity-holder"
            >
              Bridge est occupé par le sujet {capacityHolder.subject_id}, fil{" "}
              {capacityHolder.thread_id}, occurrence{" "}
              {capacityHolder.occurrence_id}, depuis{" "}
              {capacityHolder.acquired_at}.
              {capacityHolder.held_unknown
                ? capacityHolder.attention_required
                  ? ` Le tour reste incertain au-delà du délai de surveillance (${capacityHolder.attention_due_at}). Ouvrez le fil indiqué pour le réconcilier ou l’abandonner avec justification.`
                  : ` Le tour reste incertain. Vérification attendue après ${capacityHolder.attention_due_at}.`
                : null}
            </p>
          ) : null}
          {reconcile.isSuccess && reconcile.belongsToCurrentTarget ? (
            <p
              className="editorial-conversation__announcement"
              role="status"
              aria-live="polite"
              aria-atomic="true"
            >
              {reconcile.message}
            </p>
          ) : null}
          {reconcile.isError && reconcile.belongsToCurrentTarget ? (
            <p className="editorial-conversation__error" role="alert">
              {reconcile.errorMessage}
            </p>
          ) : null}
          {abandon.isSuccess && abandon.belongsToCurrentTarget ? (
            <p role="status" aria-live="polite" aria-atomic="true">
              {abandon.message}
            </p>
          ) : null}
          {abandon.isError && abandon.belongsToCurrentTarget ? (
            <p className="editorial-conversation__error" role="alert">
              {abandon.errorMessage}
            </p>
          ) : null}
          {data.bridge_status === "session_lost" ? (
            <button
              className="editorial-conversation__new-session"
              type="button"
              disabled={startSession.isPending}
              onClick={onStartSession}
            >
              {startSession.isPending
                ? "Démarrage en cours…"
                : "Démarrer une nouvelle discussion"}
            </button>
          ) : null}
          {data.bridge_status === "session_lost" &&
          startSession.isError &&
          startSession.belongsToCurrentTarget ? (
            <p className="editorial-conversation__error" role="alert">
              {startSession.errorMessage}
            </p>
          ) : null}
          {startSession.isSuccess && startSession.belongsToCurrentTarget ? (
            <p role="status" aria-live="polite" aria-atomic="true">
              Nouvelle discussion démarrée.
            </p>
          ) : null}
          {data.kind === "open" && data.previous_sessions.length > 0 ? (
            <ul aria-label="Sessions précédentes">
              {data.previous_sessions.map((sessionNumber) => (
                <li key={sessionNumber}>
                  Session précédente · {sessionNumber}
                </li>
              ))}
            </ul>
          ) : null}
        </>
      ) : null}
      {bridgeStatusText && announceInPortal ? (
        <BridgeStatusAnnouncement text={bridgeStatusText} />
      ) : null}
    </>
  );
}
