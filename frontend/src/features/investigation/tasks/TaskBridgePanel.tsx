/**
 * « Demander à Bridge » panel of one M24 task card.
 *
 * A verified human asks Bridge to interpret, critique or propose pivots for
 * this task. The request reuses the task-scoped consultation route (one
 * canonical `advisor.consult`, human requester, `context_task_id`), so it
 * never writes a task status, a task result, a proof or a decision — the panel
 * states that explicitly.
 *
 * No implicit resubmission: one idempotency key is frozen with the exact
 * request body. After a transport failure the panel shows "état inconnu",
 * offers "vérifier le registre", and only replays the same key while the form
 * is unchanged. A typed refusal proves the request did not run, so the next
 * attempt rebuilds its body under the current working-state version.
 */

import { useEffect, useId, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { MouseEvent } from "react";

import {
  getInvestigation,
  investigationQueryKeys,
} from "../../../api/investigation";
import { navigate } from "../../../navigation";
import {
  createIdempotencyKey,
  toWorkshopApiError,
  type WorkshopApiError,
} from "../api/client";
import type {
  ConsultationParseStatus,
  ConsultationReconciliationState,
} from "../api/plans";
import type { TaskView } from "../api/tasks";
import {
  deriveTaskConsultationState,
  taskConsultationTypeLabel,
  TASK_CONSULTATION_STATE_LABELS,
  useRequestTaskConsultation,
  useTaskConsultationContextPreview,
  useTaskConsultations,
  type TaskConsultationErrorCode,
  type TaskConsultationRequestV1,
  type TaskConsultationType,
} from "../api/taskConsultations";
import type { TaskStatus } from "../api/types";
import { BridgeResponseDetails } from "../consultations/BridgeResponseDetails";
import { TaskConsultationContextPreview } from "../consultations/TaskConsultationContextPreview";
import { WorkshopLongOperationState } from "../shell/WorkshopStates";
import { formatTimestamp } from "./labels";

const TERMINAL_TASK_STATUSES: ReadonlySet<TaskStatus> = new Set<TaskStatus>([
  "completed",
  "cancelled",
  "failed",
]);

const PARSE_STATUS_LABELS: Record<ConsultationParseStatus, string> = {
  parsed: "Parsée",
  partially_parsed: "Partiellement parsée",
  unparsed: "Non parsée — avis seulement",
};

const RECONCILIATION_LABELS: Record<ConsultationReconciliationState, string> = {
  not_required: "Non requise",
  required: "Requise",
  recorded: "Enregistrée",
  terminal: "Terminale",
};

const CONSULTATION_TYPES: ReadonlyArray<{
  value: TaskConsultationType;
  label: string;
}> = [
  { value: "interpretation", label: "Avis — interpréter la tâche" },
  { value: "critique", label: "Critique technique" },
  { value: "pivot_strategy", label: "Pistes de pivot" },
];

function describeTaskConsultationError(error: WorkshopApiError): string {
  const code = error.code as TaskConsultationErrorCode;
  switch (code) {
    case "task_consultation_task_terminal":
      return "La tâche est terminale : aucune consultation Bridge n’est acceptée. Le registre reste lisible.";
    case "task_consultation_question_required":
      return "La question est vide ; précisez la demande adressée à Bridge.";
    case "task_consultation_anchor_invalid":
      return "L’ancre éditoriale fournie n’est pas une ancre rendue de l’article courant.";
    case "task_consultation_context_invalid":
      return "Le contexte borné de la tâche ne peut pas être assemblé ; aucune demande n’a été envoyée à Bridge.";
    case "task_consultation_not_projected":
      return "La consultation n’apparaît pas au registre après l’appel. Vérifiez le registre avant toute nouvelle demande.";
    case "task_consultation_previous_not_found":
      return "La consultation précédente n’appartient pas à cette tâche ; aucun appel Bridge n’a été fait.";
    case "task_consultation_previous_response_unavailable":
      return "La réponse Bridge précédente n’est pas disponible pour un suivi ; aucun nouvel appel n’a été fait.";
    case "task_consultation_preview_stale":
      return "Le dossier a changé depuis l’aperçu. Aucun appel Bridge n’a été fait ; l’aperçu doit être actualisé.";
    case "stale_working_state":
      return "L’état de travail de l’enquête a changé (version obsolète). Les données sont rechargées ; vérifiez l’état puis réessayez.";
    case "bridge_checkpoint_pending":
      return "Bridge n’a pas encore traité son point de contrôle ; réessayez plus tard.";
    case "external_disclosure_denied":
      return "G2 refusé : la divulgation externe n’est pas autorisée pour cette enquête.";
    case "operator_mode_required":
      return "L’enquête n’est pas en mode opérateur ; la demande Bridge est indisponible.";
    case "investigation_not_started":
      return "L’enquête n’a pas démarré : aucune consultation ne peut être demandée.";
    case "operator_payload_invalid_or_sensitive":
      return "La demande transportait un contenu que la politique interdit de divulguer ; elle n’a pas été soumise.";
    case "network_error":
      return "Bridge est indisponible (échec réseau) : l’état de la demande est inconnu.";
    default:
      return `${error.code} (HTTP ${error.status})`;
  }
}

function workshopHref(
  params: Record<string, string>,
  clear: readonly string[] = [],
): string {
  const url = new URL(window.location.href);
  for (const key of clear) url.searchParams.delete(key);
  for (const [key, value] of Object.entries(params)) {
    url.searchParams.set(key, value);
  }
  return `${url.pathname}${url.search}${url.hash}`;
}

interface FrozenSubmission {
  formSignature: string;
  input: TaskConsultationRequestV1;
  idempotencyKey: string;
}

export interface TaskBridgePanelProps {
  investigationId: string;
  task: TaskView;
}

export function TaskBridgePanel({
  investigationId,
  task,
}: TaskBridgePanelProps) {
  const baseId = useId();
  const [open, setOpen] = useState(false);
  const [consultationType, setConsultationType] =
    useState<TaskConsultationType>("interpretation");
  const [question, setQuestion] = useState("");
  const [previewQuestion, setPreviewQuestion] = useState("");
  const [previousConsultationId, setPreviousConsultationId] = useState<
    string | null
  >(null);
  const [message, setMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [unknownState, setUnknownState] = useState(false);
  const frozenSubmission = useRef<FrozenSubmission | null>(null);

  useEffect(() => {
    const timer = window.setTimeout(() => setPreviewQuestion(question.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [question]);

  // Same query key as `useInvestigation`; gated on the panel so a closed card
  // sends no request, while the shared cache still deduplicates open panels.
  const investigation = useQuery({
    queryKey: investigationQueryKeys.detail(investigationId),
    queryFn: () => getInvestigation(investigationId),
    enabled: open,
  });
  const version = investigation.data?.version;
  const consultations = useTaskConsultations(investigationId, task.id, {
    enabled: open,
  });
  const contextPreview = useTaskConsultationContextPreview(
    investigationId,
    task.id,
    {
      consultation_type: consultationType,
      question: previewQuestion,
      include_previous_consultation: previousConsultationId !== null,
      ...(previousConsultationId === null
        ? {}
        : { previous_consultation_id: previousConsultationId }),
    },
    {
      enabled:
        open &&
        version !== undefined &&
        !unknownState &&
        previewQuestion !== "",
    },
  );
  const request = useRequestTaskConsultation(investigationId, task.id);

  const terminal = TERMINAL_TASK_STATUSES.has(task.status);
  const previewReady =
    contextPreview.data?.status === "ready" &&
    contextPreview.data.dossier_sha256 !== null &&
    previewQuestion === question.trim() &&
    !contextPreview.isFetching &&
    !contextPreview.isError;
  const ledger = [...(consultations.data?.consultations ?? [])].sort(
    (left, right) => right.created_at.localeCompare(left.created_at),
  );
  const busy = request.isPending;

  function submit() {
    const trimmed = question.trim();
    if (trimmed === "") return;
    if (version === undefined) {
      setMessage(null);
      setErrorMessage(
        "La version de l’état de l’enquête est indisponible ; la demande reste désactivée.",
      );
      return;
    }
    const preview = contextPreview.data;
    if (!previewReady || preview === undefined || preview.dossier_sha256 === null) {
      setMessage(null);
      setErrorMessage("Attendez un aperçu valide du dossier Bridge avant l’envoi.");
      return;
    }
    const expectedDossierSha256 = preview.dossier_sha256;
    // The freezing signature covers every user-editable field; the stored body
    // also pins the working-state version used by the first attempt so a
    // network retry replays the exact same idempotent operation.
    const formSignature = JSON.stringify([
      consultationType,
      trimmed,
      previousConsultationId,
      expectedDossierSha256,
    ]);
    let submission = frozenSubmission.current;
    if (submission === null || submission.formSignature !== formSignature) {
      submission = {
        formSignature,
        input: {
          consultation_type: consultationType,
          question: trimmed,
          include_previous_consultation: previousConsultationId !== null,
          ...(previousConsultationId === null
            ? {}
            : { previous_consultation_id: previousConsultationId }),
          expected_working_state_version: version,
          expected_dossier_sha256: expectedDossierSha256,
        },
        idempotencyKey: createIdempotencyKey(),
      };
      frozenSubmission.current = submission;
    }
    setMessage(null);
    setErrorMessage(null);
    request.mutate(
      { input: submission.input, idempotencyKey: submission.idempotencyKey },
      {
        onSuccess: (response) => {
          if (response.error_code === "task_consultation_preview_stale") {
            frozenSubmission.current = null;
            setUnknownState(false);
            setMessage(null);
            setErrorMessage(
              "Le dossier a changé depuis l’aperçu. Aucun appel Bridge n’a été fait ; l’aperçu est actualisé.",
            );
            void contextPreview.refetch();
            return;
          }
          const state = deriveTaskConsultationState(response.consultation);
          // The request is settled: a further explicit click is a new
          // consultation and must mint a new key under the new state version.
          frozenSubmission.current = null;
          setUnknownState(false);
          setMessage(
            `Demande : ${TASK_CONSULTATION_STATE_LABELS[state]} — ${PARSE_STATUS_LABELS[response.consultation.parse_status]}.`,
          );
        },
        onError: (error) => {
          const apiError = toWorkshopApiError(error);
          setMessage(null);
          setErrorMessage(describeTaskConsultationError(apiError));
          if (apiError.code === "network_error" || apiError.status === 0) {
            setUnknownState(true);
            return;
          }
          // A typed refusal proves the invocation did not run: forget the
          // frozen body so the next attempt uses the refreshed state version.
          setUnknownState(false);
          frozenSubmission.current = null;
          if (apiError.code === "stale_working_state") {
            void investigation.refetch();
          }
        },
      },
    );
  }

  async function verifyRegistry() {
    const result = await consultations.refetch();
    if (result.isError) return;
    // The registry tells whether a row exists, not whether it is this request:
    // the state stays "unknown" until a submission succeeds.
    setMessage(
      "Registre rafraîchi. Si aucune ligne n’apparaît, la demande n’a probablement pas été reçue : un nouvel envoi du même formulaire réutilise la même clé d’idempotence.",
    );
  }

  function followLink(
    event: MouseEvent<HTMLAnchorElement>,
    params: Record<string, string>,
    clear: readonly string[] = [],
  ) {
    event.preventDefault();
    navigate(workshopHref(params, clear));
  }

  const requestDisabled =
    busy ||
    terminal ||
    version === undefined ||
    question.trim() === "" ||
    !previewReady;
  const questionId = `${baseId}-question`;
  const typeId = `${baseId}-type`;
  const registryId = `${baseId}-registry`;
  const linksId = `${baseId}-links`;
  const opinionDraftParams: Record<string, string> = {
    vue: "opinion",
    task_id: task.id,
    bridge_intent: "draft_text",
  };
  const opinionReviewParams: Record<string, string> = {
    ...opinionDraftParams,
    bridge_intent: "review_text",
  };
  const planContextParams: Record<string, string> = {
    vue: "plan",
    context_task_id: task.id,
  };
  // Each destination owns its query contract: drop the other view's params so
  // a pre-filled task does not leak into a later visit.
  const opinionClears = ["context_task_id"];
  const planClears = ["task_id", "bridge_intent"];

  return (
    <section className="m24-task-card__results" aria-label="Demander à Bridge">
      <div className="m24-task-card__actions">
        <button
          type="button"
          className="m24-action m24-action--quiet"
          aria-expanded={open}
          aria-controls={`${baseId}-panel`}
          onClick={() => setOpen((current) => !current)}
        >
          {open ? "Masquer la demande Bridge" : "Demander à Bridge"}
        </button>
      </div>

      {open ? (
        <div id={`${baseId}-panel`}>
          <p className="m24-muted">
            Un avis Bridge reste consultatif : il n’écrit ni résultat de tâche,
            ni preuve, ni décision, et ne change pas le statut de la tâche. La
            demande est soumise à G2/TLP et à la divulgation externe.
          </p>

          <div className="m24-inline-form">
            <label htmlFor={typeId}>Type de demande</label>
            <select
              id={typeId}
              value={consultationType}
              onChange={(event) => {
                setConsultationType(event.target.value as TaskConsultationType)
                if (unknownState) setUnknownState(false);
              }}
            >
              {CONSULTATION_TYPES.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
            <label htmlFor={questionId}>Question pour Bridge</label>
            <textarea
              id={questionId}
              value={question}
              onChange={(event) => {
                setQuestion(event.target.value);
                if (unknownState) setUnknownState(false);
              }}
              rows={3}
              maxLength={8000}
              placeholder="Ce que Bridge doit interpréter, critiquer ou proposer…"
            />
            {previousConsultationId === null ? (
              <p className="m24-muted">
                Pour poser une question de suivi, choisissez une consultation
                reçue dans l’historique ; sa réponse sera jointe comme avis non
                probant.
              </p>
            ) : (
              <p className="m24-advisory">
                Suivi de la consultation <code>{previousConsultationId}</code> :
                sa réponse Bridge est incluse comme donnée non fiable et non
                probante.
                <button
                  type="button"
                  className="m24-action m24-action--quiet"
                  onClick={() => {
                    setPreviousConsultationId(null);
                    if (unknownState) setUnknownState(false);
                  }}
                >
                  Retirer le contexte précédent
                </button>
              </p>
            )}
            <p className="m24-muted">
              Version de l’état utilisée pour le CAS :{" "}
              {version ?? "indisponible"}. La clé d’idempotence est conservée
              tant que ce formulaire reste identique.
            </p>
            {terminal ? (
              <p className="m24-warning">
                Tâche terminale : une consultation n’est plus acceptée ; le
                registre ci-dessous reste lisible.
              </p>
            ) : null}
            {investigation.isError ? (
              <p role="alert" className="error-message">
                Version de l’état de l’enquête indisponible :{" "}
                {toWorkshopApiError(investigation.error).code}. La demande reste
                désactivée.
              </p>
            ) : null}
            <TaskConsultationContextPreview
              preview={contextPreview.data}
              isPending={contextPreview.isPending || contextPreview.isFetching}
              errorCode={
                contextPreview.isError
                  ? toWorkshopApiError(contextPreview.error).code
                  : undefined
              }
            />
            <div className="m24-inline-form__buttons">
              <button
                type="button"
                className="m24-action"
                onClick={submit}
                disabled={requestDisabled}
              >
                {busy
                  ? "Demande en cours auprès de Bridge…"
                  : unknownState
                    ? "Réessayer avec la même clé"
                    : "Envoyer la demande à Bridge"}
              </button>
            </div>
            {busy ? (
              <WorkshopLongOperationState
                label="Consultation Bridge en cours"
                detail="Opération longue : Bridge peut mettre plusieurs minutes à répondre. Aucune resoumission automatique n’est effectuée."
              />
            ) : null}
          </div>

          {unknownState ? (
            <div className="m24-advisory" role="alert">
              <p>
                <strong>État inconnu.</strong> La demande précédente a peut-être
                été reçue avant l’échec réseau. Vérifiez le registre avant de
                réessayer ; un nouvel envoi du même formulaire réutilise la même
                clé d’idempotence.
              </p>
              <div className="m24-inline-form__buttons">
                <button
                  type="button"
                  className="m24-action m24-action--quiet"
                  onClick={() => void verifyRegistry()}
                  disabled={consultations.isFetching}
                >
                  Vérifier le registre
                </button>
              </div>
            </div>
          ) : null}

          {message === null ? null : (
            <p role="status" className="m24-message">
              {message}
            </p>
          )}
          {errorMessage === null ? null : (
            <p role="alert" className="error-message">
              {errorMessage}
            </p>
          )}

          <section aria-labelledby={registryId}>
            <h5 id={registryId}>Consultations Bridge de cette tâche</h5>
            <div className="m24-inline-form__buttons">
              <button
                type="button"
                className="m24-action m24-action--quiet"
                onClick={() => void verifyRegistry()}
                disabled={consultations.isFetching}
              >
                {consultations.isFetching
                  ? "Rafraîchissement du registre…"
                  : "Rafraîchir le registre"}
              </button>
            </div>
            {consultations.isPending ? (
              <p role="status">Chargement du registre…</p>
            ) : consultations.isError ? (
              <p role="alert" className="error-message">
                Registre indisponible :{" "}
                {toWorkshopApiError(consultations.error).code}.
              </p>
            ) : ledger.length === 0 ? (
              <p className="empty-state">
                Aucune consultation Bridge enregistrée pour cette tâche.
              </p>
            ) : (
              <ul className="m24-consultations">
                {ledger.map((row) => {
                  const state = deriveTaskConsultationState(row);
                  return (
                    <li key={row.invocation_id}>
                      <p>
                        <strong>
                          {taskConsultationTypeLabel(row.consultation_type)}
                        </strong>{" "}
                        · {TASK_CONSULTATION_STATE_LABELS[state]} ·{" "}
                        {formatTimestamp(row.created_at)}
                      </p>
                      <p>
                        <strong>Question :</strong>{" "}
                        {row.question?.trim() || "Question non archivée"}
                      </p>
                      <p className="m24-muted">
                        Réponse : {row.response_observation_id === null
                          ? "pas encore reçue"
                          : row.readable
                            ? "reçue et lisible"
                            : "reçue mais illisible"}
                        {" · Dossier envoyé — SHA-256 : "}
                        {row.dossier_sha256 === null || row.dossier_sha256 === undefined
                          ? "non archivé"
                          : <code>{row.dossier_sha256}</code>}
                      </p>
                      <p className="m24-muted">
                        Analyse : {PARSE_STATUS_LABELS[row.parse_status]} ·
                        réconciliation :{" "}
                        {RECONCILIATION_LABELS[row.reconciliation_state]} ·{" "}
                        {row.advisory_only
                          ? "avis — non probant"
                          : "à vérifier"}
                        {row.usable ? " · texte exploitable" : ""}
                        {row.readable ? " · texte lisible" : ""} · invocation{" "}
                        <code title={row.invocation_id}>
                          {row.invocation_id.slice(0, 8)}…
                        </code>
                      </p>
                      {row.response_observation_id === null ? null : (
                        <BridgeResponseDetails
                          investigationId={investigationId}
                          invocationId={row.invocation_id}
                          label="Lire la réponse Bridge"
                        />
                      )}
                      {row.response_observation_id !== null && row.readable ? (
                        <button
                          type="button"
                          className="m24-action m24-action--quiet"
                          aria-pressed={previousConsultationId === row.invocation_id}
                          onClick={() => {
                            setPreviousConsultationId(row.invocation_id);
                            setMessage(null);
                            setErrorMessage(null);
                            if (unknownState) setUnknownState(false);
                          }}
                        >
                          {previousConsultationId === row.invocation_id
                            ? "Consultation choisie pour le suivi"
                            : "Poser une question de suivi"}
                        </button>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <section aria-labelledby={linksId}>
            <h5 id={linksId}>Rédaction, correction et plan</h5>
            <p className="m24-muted">
              Ces actions ouvrent la vue existante avec cette tâche pré-remplie
              ; elles ne modifient ni l’avis ni le plan depuis cette carte.
            </p>
            <ul className="m24-subtasks">
              <li>
                <a
                  href={workshopHref(opinionDraftParams, opinionClears)}
                  onClick={(event) =>
                    followLink(event, opinionDraftParams, opinionClears)
                  }
                >
                  Rédiger une Note avec Bridge
                </a>
              </li>
              <li>
                <a
                  href={workshopHref(opinionReviewParams, opinionClears)}
                  onClick={(event) =>
                    followLink(event, opinionReviewParams, opinionClears)
                  }
                >
                  Corriger une Note avec Bridge
                </a>
              </li>
              <li>
                <a
                  href={workshopHref(planContextParams, planClears)}
                  onClick={(event) =>
                    followLink(event, planContextParams, planClears)
                  }
                >
                  Réviser le plan Bridge avec cette tâche
                </a>
              </li>
            </ul>
          </section>
        </div>
      ) : null}
    </section>
  );
}
