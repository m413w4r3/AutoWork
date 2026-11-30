import { useId, useRef, useState, type FormEvent } from "react";

import {
  useInvestigationSamples,
  type InvestigationSampleDetail,
} from "../../../api/investigationGovernance";
import {
  createIdempotencyKey,
  isWorkshopApiError,
  toWorkshopApiError,
  useAgentSessions,
  useAnnotateWorkspaceNote,
  useAskAgentToContinueFromNote,
  useAskBridgeToReviewNote,
  useProposeNoteObservationConversion,
  useTasks,
  type AskBridgeRequestV1,
  type NoteAskAgentRequestV1,
  type NoteBridgeReviewSubmissionV1,
  type NoteContributionMethod,
  type NoteContributionObjectType,
  type NoteIocType,
  type NoteObservationProposalRequestV1,
  type NoteViewResponseV1,
  type TaskView,
  type WorkspaceFileViewV1,
} from "../api";
import { BridgeResponseDetails } from "../consultations/BridgeResponseDetails";
import { useInvestigationWorkingState } from "../opinion/queries";
import {
  SAMPLE_ORIGIN_LABELS,
  SAMPLE_QUALIFICATION_LABELS,
} from "../samples/samplesLabels";
import { TASK_STATUS_LABELS } from "../tasks/labels";
import { ACTIVE_SESSION_STATES, sessionForTask } from "../tasks/taskActions";
import {
  ANNOTATION_KIND_LABELS,
  CONTRIBUTION_CATEGORY_LABELS,
  CONTRIBUTION_IMPORT_LABELS,
  CONTRIBUTION_METHODS,
  CONTRIBUTION_METHOD_LABELS,
  CONTRIBUTION_OBJECT_LABELS,
  CONTRIBUTION_OBJECT_TYPES,
  IOC_TYPE_LABELS,
  INSTRUCTION_STATE_LABELS,
  INVOCATION_STATUS_LABELS,
  NOTE_IOC_TYPES,
  ORIGIN_LABELS,
  formatBytes,
  formatTimestamp,
  labelOf,
  workshopErrorText,
} from "./workspaceLabels";

function isIocType(value: string): value is NoteIocType {
  return NOTE_IOC_TYPES.some((candidate) => candidate === value);
}

function isObjectType(value: string): value is NoteContributionObjectType {
  return CONTRIBUTION_OBJECT_TYPES.some((candidate) => candidate === value);
}

function isMethod(value: string): value is NoteContributionMethod {
  return CONTRIBUTION_METHODS.some((candidate) => candidate === value);
}

/** Mirrors `backend/src/cti_app/application/workspace_notes.py`. */
const MAX_NOTE_EXCERPT_CHARS = 20_000;

/** Code points, like Python's `len`, so the client never exceeds the server cap. */
function characterCount(value: string): number {
  return Array.from(value).length;
}

/**
 * Samples of one investigation often share the same G3 qualification, so the
 * truncated SHA-256 and the origin keep every selector option distinguishable.
 * File name, type and size are not exposed by the sample association API yet.
 */
function sampleLabelOf(sample: InvestigationSampleDetail): string {
  return `Échantillon · ${sample.sample_sha256.slice(0, 12)}… · ${
    SAMPLE_QUALIFICATION_LABELS[sample.qualification]
  } · ${SAMPLE_ORIGIN_LABELS[sample.origin]}`;
}

interface FrozenBridgeSubmission {
  formSignature: string;
  submission: NoteBridgeReviewSubmissionV1;
}

/** Typed refusals of the note review, in readable French and without raw codes. */
function noteBridgeErrorText(error: unknown): string {
  if (!isWorkshopApiError(error)) {
    return "La relecture Bridge a échoué (erreur réseau).";
  }
  switch (error.code) {
    case "external_disclosure_denied":
      return "G2 refusé : la divulgation externe n’est pas autorisée pour cette enquête ; la note n’a pas été transmise à Bridge.";
    case "operator_payload_invalid_or_sensitive":
      return "La politique de divulgation a refusé le contenu ; la demande n’a pas été transmise à Bridge.";
    case "bridge_checkpoint_pending":
      return "Bridge n’a pas encore traité son point de contrôle ; réessayez plus tard.";
    case "stale_working_state":
      return "L’état de travail de l’enquête a changé (version obsolète) ; rechargez puis réessayez.";
    case "operator_mode_required":
      return "L’enquête n’est pas en mode opérateur ; la demande Bridge est indisponible.";
    case "investigation_not_started":
      return "L’enquête n’a pas démarré : aucune consultation ne peut être demandée.";
    case "invalid_note_request":
      return "La demande est invalide (question ou extrait) ; aucune relecture n’a été demandée.";
    case "invalid_note_citation":
      return "Une référence de preuve ou de finding n’appartient pas à cette enquête ; aucune relecture n’a été demandée.";
    case "note_not_found":
      return "La révision de la note est introuvable ; rechargez la note.";
    case "note_action_unavailable":
      return "L’action Bridge est indisponible pour cette note.";
    case "network_error":
      return "Bridge est indisponible (échec réseau) : l’état de la demande est inconnu.";
    default:
      return `La relecture Bridge a été refusée (HTTP ${error.status}).`;
  }
}

export function NoteDetailPanel({
  investigationId,
  notePath,
  note,
  file,
  noteText,
  noteTextRevisionId,
  canWrite,
  onEdit,
}: {
  investigationId: string;
  notePath: string;
  note: NoteViewResponseV1;
  file: WorkspaceFileViewV1;
  noteText: string | null;
  noteTextRevisionId: string | null;
  canWrite: boolean;
  onEdit: () => void;
}) {
  const baseId = useId();
  const revisionId = note.latest.revision_id;
  const annotation = useAnnotateWorkspaceNote(
    investigationId,
    revisionId,
    notePath,
  );
  const askAgent = useAskAgentToContinueFromNote(
    investigationId,
    revisionId,
    notePath,
  );
  const askBridge = useAskBridgeToReviewNote(
    investigationId,
    revisionId,
    notePath,
  );
  const proposal = useProposeNoteObservationConversion(
    investigationId,
    revisionId,
  );
  // The M4 selectors read the existing lists instead of asking the analyst to
  // paste opaque UUIDs. The working state is the CAS source for the Bridge
  // review (M1); the session list proves whether an agent can be asked (M6).
  const tasksQuery = useTasks(investigationId);
  const samplesQuery = useInvestigationSamples(investigationId);
  const sessionsQuery = useAgentSessions(investigationId);
  const activityQuery = useInvestigationWorkingState(investigationId);
  const tasks = tasksQuery.data?.items ?? [];
  const samples = samplesQuery.data ?? [];
  const workingStateVersion =
    activityQuery.data?.working_state?.version ?? null;

  const [taskId, setTaskId] = useState("");
  const [iocType, setIocType] = useState<NoteIocType>("domain");
  const [iocValue, setIocValue] = useState("");
  const [sampleId, setSampleId] = useState("");
  const [agentQuestion, setAgentQuestion] = useState("");
  const defaultAgentTask = note.linked_task_ids[0] ?? "";
  const [agentTaskId, setAgentTaskId] = useState(defaultAgentTask);
  const selectedAgentTask = note.linked_task_ids.includes(agentTaskId)
    ? agentTaskId
    : defaultAgentTask;
  const [bridgeConsultationType, setBridgeConsultationType] = useState<
    "interpretation" | "critique"
  >("interpretation");
  const [bridgeQuestion, setBridgeQuestion] = useState("");
  // `null` follows the default (attach a note that fits); a click overrides it.
  const [attachNoteTextChoice, setAttachNoteTextChoice] = useState<
    boolean | null
  >(null);
  const [bridgeExcerpt, setBridgeExcerpt] = useState("");
  const frozenBridgeSubmission = useRef<FrozenBridgeSubmission | null>(null);
  const [proposalObjectType, setProposalObjectType] =
    useState<NoteContributionObjectType>("domain");
  const [proposalMethod, setProposalMethod] =
    useState<NoteContributionMethod>("dns_query");
  const [proposalTool, setProposalTool] = useState("");
  const [proposalObjectId, setProposalObjectId] = useState("");
  const [activeAction, setActiveAction] = useState<
    "task" | "agent" | "bridge" | "observation" | null
  >(null);

  // The attached text must be exactly the displayed revision's text: the
  // content read is usable only when it names the same revision as the view.
  const revisionNoteText =
    noteText !== null && noteTextRevisionId === note.latest.revision_id
      ? noteText
      : null;
  const revisionNoteTextCount =
    revisionNoteText === null ? 0 : characterCount(revisionNoteText);
  const revisionNoteTextTooLong =
    revisionNoteTextCount > MAX_NOTE_EXCERPT_CHARS;
  const attachNoteTextChecked =
    revisionNoteText !== null &&
    !revisionNoteTextTooLong &&
    (attachNoteTextChoice ?? true);
  const bridgeExcerptCount = characterCount(bridgeExcerpt);
  const bridgeExcerptTooLong = bridgeExcerptCount > MAX_NOTE_EXCERPT_CHARS;
  const usableBridgeExcerpt =
    bridgeExcerpt.trim() === "" || bridgeExcerptTooLong ? null : bridgeExcerpt;
  const attachedNoteText =
    revisionNoteText === null
      ? null
      : revisionNoteTextTooLong
        ? usableBridgeExcerpt
        : attachNoteTextChecked
          ? revisionNoteText
          : null;
  const attachedNoteTextCount =
    attachedNoteText === null ? 0 : characterCount(attachedNoteText);

  const agentSession = sessionForTask(
    sessionsQuery.data ?? [],
    selectedAgentTask,
  );
  const agentSessionActive =
    agentSession !== null && ACTIVE_SESSION_STATES.has(agentSession.state);

  function taskLabel(id: string): string {
    const task: TaskView | undefined = tasks.find((item) => item.id === id);
    return task === undefined
      ? "Tâche associée"
      : `${task.task_key} · ${task.title} · ${TASK_STATUS_LABELS[task.status]}`;
  }

  function sampleLabel(id: string): string {
    const sample = samples.find((item) => item.id === id);
    return sample === undefined ? "Échantillon lié" : sampleLabelOf(sample);
  }

  function submitTask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = taskId.trim();
    if (value === "") return;
    annotation.mutate({ kind: "link_task", task_id: value });
  }

  function submitIoc(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = iocValue.trim();
    if (value === "") return;
    annotation.mutate({
      kind: "link_ioc",
      ioc_type: iocType,
      ioc_value: value,
    });
  }

  function submitSample(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = sampleId.trim();
    if (value === "") return;
    annotation.mutate({ kind: "link_sample", sample_id: value });
  }

  function submitAgent(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const question = agentQuestion.trim();
    if (question === "" || selectedAgentTask === "") return;
    if (!agentSessionActive || agentSession === null) return;
    const input: NoteAskAgentRequestV1 = {
      task_id: selectedAgentTask,
      session_id: agentSession.id,
      question,
    };
    askAgent.mutate(input);
  }

  function submitBridge(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const question = bridgeQuestion.trim();
    if (question === "" || workingStateVersion === null) return;
    if (bridgeExcerptTooLong) return;
    const input: AskBridgeRequestV1 = {
      consultation_type: bridgeConsultationType,
      question,
      expected_working_state_version: workingStateVersion,
    };
    if (attachedNoteText !== null) input.note_excerpt = attachedNoteText;
    // An identical form keeps the same body and idempotency key so a retry
    // replays one operation; toggling the checkbox or editing the excerpt
    // changes the signature and therefore the key.
    const formSignature = JSON.stringify([
      bridgeConsultationType,
      question,
      attachedNoteText,
    ]);
    let frozen = frozenBridgeSubmission.current;
    if (frozen === null || frozen.formSignature !== formSignature) {
      frozen = {
        formSignature,
        submission: { input, idempotencyKey: createIdempotencyKey() },
      };
      frozenBridgeSubmission.current = frozen;
    }
    askBridge.mutate(frozen.submission, {
      onSuccess: () => {
        frozenBridgeSubmission.current = null;
        setBridgeQuestion("");
        setBridgeExcerpt("");
      },
      onError: (error) => {
        const apiError = toWorkshopApiError(error);
        // A typed refusal proves no invocation ran: the next click refreshes
        // the CAS version and mints a new key. A network failure keeps the
        // frozen submission for an idempotent retry.
        if (apiError.code !== "network_error" && apiError.status !== 0) {
          frozenBridgeSubmission.current = null;
        }
      },
    });
  }

  function submitProposal(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const tool = proposalTool.trim();
    if (tool === "") return;
    const input: NoteObservationProposalRequestV1 = {
      object_type: proposalObjectType,
      method: proposalMethod,
      tool,
    };
    const objectId = proposalObjectId.trim();
    if (objectId !== "") input.object_id = objectId;
    proposal.mutate(input);
  }

  return (
    <section
      className="workspace-notes__section"
      aria-label="Actions de la note humaine"
    >
      <div className="badge-row">
        {note.is_evidence ? (
          <span className="badge">Preuve canonique</span>
        ) : (
          <span className="badge">Note de travail — non probante</span>
        )}
        {note.unverified_hypothesis ? (
          <span className="badge">Hypothèse humaine — non vérifiée</span>
        ) : null}
        {note.observation_imported ? (
          <span className="badge">Observation canonique importée</span>
        ) : null}
        {note.useful ? <span className="badge">Marquée utile</span> : null}
        {note.dismissed ? <span className="badge">Écartée</span> : null}
      </div>
      <p className="workspace-notes__meta">
        Un fichier local n’est pas une preuve canonique. Cette note reste une
        hypothèse de travail tant qu’aucune observation vérifiable n’a été
        importée par le circuit canonique.
      </p>
      <p className="workspace-notes__task-summary">
        <strong>Tâche :</strong>{" "}
        {note.linked_task_ids.length === 0
          ? "aucune tâche associée"
          : note.linked_task_ids.map(taskLabel).join(", ")}
      </p>
      <div className="workspace-notes__actions" aria-label="Actions de la note">
        <button
          className="button button--secondary"
          type="button"
          disabled={!canWrite}
          onClick={onEdit}
        >
          Éditer
        </button>
        <button
          className="button button--secondary"
          type="button"
          onClick={() =>
            setActiveAction((current) => (current === "task" ? null : "task"))
          }
        >
          Associer à une tâche
        </button>
        <button
          className="button button--secondary"
          type="button"
          onClick={() =>
            setActiveAction((current) => (current === "agent" ? null : "agent"))
          }
        >
          Envoyer à l’agent
        </button>
        <button
          className="button button--secondary"
          type="button"
          onClick={() =>
            setActiveAction((current) =>
              current === "bridge" ? null : "bridge",
            )
          }
        >
          Demander à Bridge
        </button>
        <button
          className="button button--secondary"
          type="button"
          onClick={() =>
            setActiveAction((current) =>
              current === "observation" ? null : "observation",
            )
          }
        >
          Créer une observation
        </button>
      </div>

      <details className="workspace-notes__provenance">
        <summary>Versions &amp; provenance</summary>
        <dl className="workspace-notes__counts">
          <div>
            <dt>Révision</dt>
            <dd>
              <code>{revisionId}</code>
            </dd>
          </div>
          <div>
            <dt>SHA-256</dt>
            <dd>
              <code>{note.latest.sha256}</code>
            </dd>
          </div>
          <div>
            <dt>Taille</dt>
            <dd>{formatBytes(file.size)}</dd>
          </div>
          <div>
            <dt>Mode</dt>
            <dd>
              <code>{file.mode}</code>
            </dd>
          </div>
          <div>
            <dt>Observé le</dt>
            <dd>
              <time dateTime={note.latest.observed_at}>
                {formatTimestamp(note.latest.observed_at)}
              </time>
            </dd>
          </div>
          <div>
            <dt>Origine</dt>
            <dd>{ORIGIN_LABELS[note.latest.origin]}</dd>
          </div>
        </dl>

        <h4>Révisions</h4>
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Révision</th>
                <th scope="col">SHA-256</th>
                <th scope="col">Observé le</th>
                <th scope="col">Origine</th>
                <th scope="col">Remplace</th>
              </tr>
            </thead>
            <tbody>
              {note.versions.map((version) => (
                <tr key={version.revision_id}>
                  <td>
                    <code>{version.revision_id}</code>
                  </td>
                  <td>
                    <code>{version.sha256}</code>
                  </td>
                  <td>
                    <time dateTime={version.observed_at}>
                      {formatTimestamp(version.observed_at)}
                    </time>
                  </td>
                  <td>{ORIGIN_LABELS[version.origin]}</td>
                  <td>
                    {version.supersedes_revision_id === null ? (
                      "—"
                    ) : (
                      <code>{version.supersedes_revision_id}</code>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <h4>Liens de la note</h4>
        <ul className="workspace-notes__list">
          <li>
            Tâches :{" "}
            {note.linked_task_ids.length === 0
              ? "aucune"
              : note.linked_task_ids.map(taskLabel).join(", ")}
          </li>
          <li>
            IOC :{" "}
            {note.linked_iocs.length === 0
              ? "aucun"
              : note.linked_iocs
                  .map((ioc) => `${IOC_TYPE_LABELS[ioc.ioc_type]} ${ioc.value}`)
                  .join(", ")}
          </li>
          <li>
            Échantillons :{" "}
            {note.linked_sample_ids.length === 0
              ? "aucun"
              : note.linked_sample_ids.map(sampleLabel).join(", ")}
          </li>
          <li>
            Auteurs attribués :{" "}
            {note.attributed_authors.length === 0
              ? "aucun (jamais déduit du nom de dossier)"
              : note.attributed_authors.join(", ")}
          </li>
        </ul>
      </details>

      {activeAction === "task" ? (
        <section
          className="workspace-notes__action-panel"
          aria-label="Associer à une tâche"
        >
          <h3>Associer la note à une tâche, un IOC ou un échantillon</h3>
          <h4>Annoter la note</h4>
          <div className="workspace-notes__actions">
            <button
              className="button button--secondary"
              type="button"
              disabled={annotation.isPending}
              onClick={() =>
                annotation.mutate({
                  kind: note.useful ? "unmark_useful" : "mark_useful",
                })
              }
            >
              {note.useful ? "Retirer « utile »" : "Marquer utile"}
            </button>
          </div>
          <div className="workspace-notes__forms">
            <form className="workspace-notes__form" onSubmit={submitTask}>
              <label htmlFor={`${baseId}-task`}>Lier à une tâche</label>
              <select
                id={`${baseId}-task`}
                value={taskId}
                onChange={(event) => setTaskId(event.target.value)}
                disabled={tasksQuery.isPending || tasks.length === 0}
              >
                <option value="">
                  {tasksQuery.isPending
                    ? "Chargement des tâches…"
                    : tasks.length === 0
                      ? "Aucune tâche dans cette enquête"
                      : "Sélectionner une tâche"}
                </option>
                {tasks.map((task) => (
                  <option key={task.id} value={task.id}>
                    {task.task_key} · {task.title} ·{" "}
                    {TASK_STATUS_LABELS[task.status]}
                  </option>
                ))}
              </select>
              {tasksQuery.error !== null ? (
                <p className="workspace-notes__meta">
                  {workshopErrorText(
                    tasksQuery.error,
                    "La liste des tâches est indisponible.",
                  )}
                </p>
              ) : null}
              <button
                className="button button--secondary"
                type="submit"
                disabled={annotation.isPending || taskId.trim() === ""}
              >
                Lier la tâche
              </button>
            </form>
            <form className="workspace-notes__form" onSubmit={submitIoc}>
              <label htmlFor={`${baseId}-ioc-type`}>Type d’IOC</label>
              <select
                id={`${baseId}-ioc-type`}
                value={iocType}
                onChange={(event) => {
                  const value = event.target.value;
                  if (isIocType(value)) setIocType(value);
                }}
              >
                {NOTE_IOC_TYPES.map((value) => (
                  <option key={value} value={value}>
                    {IOC_TYPE_LABELS[value]}
                  </option>
                ))}
              </select>
              <label htmlFor={`${baseId}-ioc-value`}>Valeur de l’IOC</label>
              <input
                id={`${baseId}-ioc-value`}
                value={iocValue}
                onChange={(event) => setIocValue(event.target.value)}
              />
              <button
                className="button button--secondary"
                type="submit"
                disabled={annotation.isPending || iocValue.trim() === ""}
              >
                Lier l’IOC
              </button>
            </form>
            <form className="workspace-notes__form" onSubmit={submitSample}>
              <label htmlFor={`${baseId}-sample`}>Lier un échantillon</label>
              <select
                id={`${baseId}-sample`}
                value={sampleId}
                onChange={(event) => setSampleId(event.target.value)}
                disabled={samplesQuery.isPending || samples.length === 0}
              >
                <option value="">
                  {samplesQuery.isPending
                    ? "Chargement des échantillons…"
                    : samples.length === 0
                      ? "Aucun échantillon associé"
                      : "Sélectionner un échantillon"}
                </option>
                {samples.map((sample) => (
                  <option
                    key={sample.id}
                    value={sample.id}
                    aria-label={sampleLabelOf(sample)}
                  >
                    {sampleLabelOf(sample)}
                  </option>
                ))}
              </select>
              {samplesQuery.error !== null ? (
                <p className="workspace-notes__meta">
                  {workshopErrorText(
                    samplesQuery.error,
                    "La liste des échantillons est indisponible.",
                  )}
                </p>
              ) : null}
              <button
                className="button button--secondary"
                type="submit"
                disabled={annotation.isPending || sampleId.trim() === ""}
              >
                Lier l’échantillon
              </button>
            </form>
          </div>
          {annotation.isPending ? (
            <p role="status">Annotation en cours…</p>
          ) : null}
          {annotation.error !== null ? (
            <p className="error-message" role="alert">
              {workshopErrorText(
                annotation.error,
                "L’annotation a été refusée.",
              )}
            </p>
          ) : null}
          {annotation.isSuccess ? (
            <p role="status">Annotation enregistrée.</p>
          ) : null}

          <h4>Annotations</h4>
          {note.annotations.length === 0 ? (
            <p>Aucune annotation.</p>
          ) : (
            <ul className="workspace-notes__list">
              {note.annotations.map((entry) => (
                <li key={entry.id}>
                  {labelOf(ANNOTATION_KIND_LABELS, entry.kind)} ·{" "}
                  <time dateTime={entry.created_at}>
                    {formatTimestamp(entry.created_at)}
                  </time>
                  {entry.target_task_id === null
                    ? ""
                    : ` · tâche ${taskLabel(entry.target_task_id)}`}
                  {entry.ioc_value === null
                    ? ""
                    : ` · IOC ${entry.ioc_type ?? ""} ${entry.ioc_value}`}
                  {entry.target_sample_id === null
                    ? ""
                    : ` · échantillon ${sampleLabel(entry.target_sample_id)}`}
                  {entry.detail === null ? "" : ` · ${entry.detail}`}
                </li>
              ))}
            </ul>
          )}
        </section>
      ) : null}

      {activeAction === "agent" ? (
        <section
          className="workspace-notes__action-panel"
          aria-label="Transmettre à Codex ou Claude"
        >
          <h3>Transmettre une instruction à la session active</h3>
          {note.linked_task_ids.length === 0 ? (
            <p className="workspace-notes__hint">
              Action indisponible : liez d’abord la note à une tâche ; une
              instruction de session doit citer une tâche de cette enquête.
            </p>
          ) : (
            <form className="workspace-notes__form" onSubmit={submitAgent}>
              <label htmlFor={`${baseId}-agent-task`}>Tâche liée</label>
              <select
                id={`${baseId}-agent-task`}
                value={selectedAgentTask}
                onChange={(event) => setAgentTaskId(event.target.value)}
              >
                {note.linked_task_ids.map((id) => (
                  <option key={id} value={id}>
                    {taskLabel(id)}
                  </option>
                ))}
              </select>
              <label htmlFor={`${baseId}-agent-question`}>
                Question à l’agent
              </label>
              <textarea
                id={`${baseId}-agent-question`}
                value={agentQuestion}
                onChange={(event) => setAgentQuestion(event.target.value)}
                disabled={!agentSessionActive}
              />
              {sessionsQuery.isPending ? (
                <p role="status" className="workspace-notes__meta">
                  Vérification de la session active…
                </p>
              ) : !agentSessionActive ? (
                <p className="workspace-notes__hint" role="note">
                  Action indisponible : aucune session active pour cette tâche.
                  Une instruction exige une session agent active ; l’attribution
                  crée une passation, pas une session.
                </p>
              ) : (
                <p className="workspace-notes__meta">
                  Session active <code>{agentSession.id.slice(0, 8)}…</code> (
                  {agentSession.state}) — l’instruction sera mise en file
                  persistante.
                </p>
              )}
              <button
                className="button"
                type="submit"
                disabled={
                  !agentSessionActive ||
                  askAgent.isPending ||
                  agentQuestion.trim() === ""
                }
              >
                {askAgent.isPending
                  ? "Instruction en cours d’envoi…"
                  : "Transmettre l’instruction"}
              </button>
            </form>
          )}
          {askAgent.error !== null ? (
            <p className="error-message" role="alert">
              {workshopErrorText(
                askAgent.error,
                "L’instruction à l’agent a été refusée.",
              )}
            </p>
          ) : null}
          {askAgent.data === undefined ? null : (
            <p role="status">
              Instruction transmise —{" "}
              {labelOf(
                INSTRUCTION_STATE_LABELS,
                askAgent.data.instruction_state,
              )}
              .
            </p>
          )}
        </section>
      ) : null}

      {activeAction === "bridge" ? (
        <section
          className="workspace-notes__action-panel"
          aria-label="Demander une lecture Bridge"
        >
          <h3>Demander une lecture Bridge</h3>
          <p className="workspace-notes__meta">
            Relecture consultative Bridge (avis non probant) soumise à G2/TLP et
            à la version CAS de l’état de travail. Aucune provenance n’est
            inventée ni promue en observation canonique.
          </p>
          {activityQuery.isPending ? (
            <p role="status">Chargement de la version de l’état de travail…</p>
          ) : activityQuery.error !== null ? (
            <p className="workspace-notes__blocked" role="status">
              {workshopErrorText(
                activityQuery.error,
                "La version de l’état de travail est indisponible.",
              )}{" "}
              La demande Bridge reste désactivée.
            </p>
          ) : workingStateVersion === null ? (
            <p className="workspace-notes__blocked" role="status">
              L’enquête n’expose pas encore de version d’état de travail (
              <code>expected_working_state_version</code>) : la demande Bridge
              reste désactivée.
            </p>
          ) : (
            <form className="workspace-notes__form" onSubmit={submitBridge}>
              <label htmlFor={`${baseId}-bridge-type`}>
                Type de consultation Bridge
              </label>
              <select
                id={`${baseId}-bridge-type`}
                value={bridgeConsultationType}
                onChange={(event) => {
                  const value = event.currentTarget.value;
                  if (value === "interpretation" || value === "critique") {
                    setBridgeConsultationType(value);
                  }
                }}
              >
                <option value="interpretation">Interprétation</option>
                <option value="critique">Critique</option>
              </select>
              <label htmlFor={`${baseId}-bridge-question`}>
                Question à Bridge sur cette note
              </label>
              <textarea
                id={`${baseId}-bridge-question`}
                value={bridgeQuestion}
                onChange={(event) => setBridgeQuestion(event.target.value)}
              />
              {revisionNoteText === null ? (
                <p className="workspace-notes__hint" role="note">
                  Le texte de la révision affichée n’est pas chargé dans
                  l’interface : il ne peut pas être joint à la demande.
                </p>
              ) : (
                <>
                  <label htmlFor={`${baseId}-bridge-attach`}>
                    <input
                      id={`${baseId}-bridge-attach`}
                      type="checkbox"
                      checked={attachNoteTextChecked}
                      disabled={revisionNoteTextTooLong}
                      onChange={(event) =>
                        setAttachNoteTextChoice(event.target.checked)
                      }
                    />{" "}
                    Joindre le texte de la note à la demande
                  </label>
                  {revisionNoteTextTooLong ? (
                    <>
                      <label htmlFor={`${baseId}-bridge-excerpt`}>
                        Extrait de la note à joindre (facultatif)
                      </label>
                      <textarea
                        id={`${baseId}-bridge-excerpt`}
                        value={bridgeExcerpt}
                        onChange={(event) =>
                          setBridgeExcerpt(event.target.value)
                        }
                      />
                      <p className="workspace-notes__meta">
                        {bridgeExcerptCount} / 20 000 caractères
                      </p>
                      <p className="workspace-notes__hint" role="note">
                        La note dépasse 20 000 caractères : son texte complet
                        n’est pas joint. Collez ou sélectionnez un extrait de 20
                        000 caractères maximum pour l’envoyer à Bridge.
                      </p>
                      {bridgeExcerptTooLong ? (
                        <p className="error-message" role="alert">
                          L’extrait dépasse 20 000 caractères ; raccourcissez-le
                          avant l’envoi.
                        </p>
                      ) : null}
                    </>
                  ) : (
                    <p className="workspace-notes__meta">
                      Le texte courant de la révision affichée (
                      {revisionNoteTextCount} caractères) sera joint à la
                      demande.
                    </p>
                  )}
                </>
              )}
              {attachedNoteText === null ? null : (
                <p className="workspace-notes__meta" role="note">
                  Le texte joint ({attachedNoteTextCount} caractères) sera
                  transmis à Bridge sous la politique de divulgation de
                  l’enquête (TLP / G2 / modèle externe autorisé). La note reste
                  un contexte de travail, pas une preuve.
                </p>
              )}
              <p className="workspace-notes__meta">
                Version CAS envoyée : <code>{workingStateVersion}</code> · la
                réponse reste consultative et non probante.
              </p>
              <button
                className="button"
                type="submit"
                disabled={
                  askBridge.isPending ||
                  bridgeQuestion.trim() === "" ||
                  bridgeExcerptTooLong
                }
              >
                {askBridge.isPending
                  ? "Demande Bridge en cours…"
                  : "Demander à Bridge de relire"}
              </button>
            </form>
          )}
          {askBridge.error !== null ? (
            <p className="error-message" role="alert">
              {noteBridgeErrorText(askBridge.error)}
            </p>
          ) : null}
          {askBridge.data === undefined ? null : (
            <p role="status">
              Relecture Bridge demandée · statut{" "}
              {labelOf(
                INVOCATION_STATUS_LABELS,
                askBridge.data.invocation_status,
              )}
              {askBridge.data.pending ? " · réponse en attente" : ""} ·{" "}
              {askBridge.data.advisory_only
                ? "avis consultatif — non probant"
                : "nature consultative à vérifier"}
              .
            </p>
          )}
          {askBridge.data === undefined || askBridge.data.pending ? null : (
            <BridgeResponseDetails
              investigationId={investigationId}
              invocationId={askBridge.data.invocation_id}
              label="Lire la réponse de Bridge"
            />
          )}
        </section>
      ) : null}

      {activeAction === "observation" ? (
        <section
          className="workspace-notes__action-panel"
          aria-label="Proposer une observation"
        >
          <h3>Proposer une observation vérifiable</h3>
          <form className="workspace-notes__form" onSubmit={submitProposal}>
            <label htmlFor={`${baseId}-proposal-type`}>Type d’objet</label>
            <select
              id={`${baseId}-proposal-type`}
              value={proposalObjectType}
              onChange={(event) => {
                const value = event.target.value;
                if (isObjectType(value)) setProposalObjectType(value);
              }}
            >
              {CONTRIBUTION_OBJECT_TYPES.map((value) => (
                <option key={value} value={value}>
                  {CONTRIBUTION_OBJECT_LABELS[value]}
                </option>
              ))}
            </select>
            <label htmlFor={`${baseId}-proposal-method`}>Méthode</label>
            <select
              id={`${baseId}-proposal-method`}
              value={proposalMethod}
              onChange={(event) => {
                const value = event.target.value;
                if (isMethod(value)) setProposalMethod(value);
              }}
            >
              {CONTRIBUTION_METHODS.map((value) => (
                <option key={value} value={value}>
                  {CONTRIBUTION_METHOD_LABELS[value]}
                </option>
              ))}
            </select>
            <label htmlFor={`${baseId}-proposal-tool`}>Outil</label>
            <input
              id={`${baseId}-proposal-tool`}
              value={proposalTool}
              onChange={(event) => setProposalTool(event.target.value)}
            />
            <label htmlFor={`${baseId}-proposal-object`}>
              Identifiant d’objet (facultatif)
            </label>
            <input
              id={`${baseId}-proposal-object`}
              value={proposalObjectId}
              onChange={(event) => setProposalObjectId(event.target.value)}
            />
            <button
              className="button"
              type="submit"
              disabled={proposal.isPending || proposalTool.trim() === ""}
            >
              {proposal.isPending
                ? "Déclaration en cours…"
                : "Proposer une observation"}
            </button>
          </form>
          <p className="workspace-notes__meta">
            Cette action est une déclaration : elle n’écrit aucune observation
            et ne crée aucune preuve. L’import reste une décision humaine via le
            circuit des contributions.
          </p>
          {proposal.error !== null ? (
            <p className="error-message" role="alert">
              {workshopErrorText(
                proposal.error,
                "La proposition de conversion a été refusée.",
              )}
            </p>
          ) : null}
          {proposal.data === undefined ? null : (
            <div className="workspace-notes__note" role="status">
              <p>
                Proposition déclarée (
                <code>{proposal.data.import_service}</code>) — catégorie
                d’import{" "}
                {CONTRIBUTION_CATEGORY_LABELS[proposal.data.import_category]} ·{" "}
                {proposal.data.requires_human_decision
                  ? "décision humaine requise"
                  : "décision humaine non requise"}
                .
              </p>
              <p>
                Aucune écriture canonique :{" "}
                {proposal.data.canonical_writes.length} écriture(s). Preuve
                canonique : {proposal.data.is_evidence ? "oui" : "non"}.
              </p>
            </div>
          )}
        </section>
      ) : null}

      <details className="workspace-notes__provenance">
        <summary>Provenance des actions liées</summary>
        <h4>Contributions liées à la note</h4>
        {note.contributions.length === 0 ? (
          <p>Aucune contribution liée.</p>
        ) : (
          <ul className="workspace-notes__list">
            {note.contributions.map((contribution) => (
              <li key={contribution.id}>
                {CONTRIBUTION_CATEGORY_LABELS[contribution.category]} ·{" "}
                {CONTRIBUTION_IMPORT_LABELS[contribution.import_status]}
                {contribution.observation_id === null
                  ? ""
                  : ` · observation ${contribution.observation_id}`}
                {contribution.finding_id === null
                  ? ""
                  : ` · finding ${contribution.finding_id}`}
              </li>
            ))}
          </ul>
        )}

        <h4>Instructions et transferts liés</h4>
        <ul className="workspace-notes__list">
          <li>
            Instructions :{" "}
            {note.instructions.length === 0
              ? "aucune"
              : note.instructions
                  .map(
                    (instruction) =>
                      `${instruction.instruction_id} (${labelOf(
                        INSTRUCTION_STATE_LABELS,
                        instruction.state,
                      )}, session ${instruction.session_id})`,
                  )
                  .join(" · ")}
          </li>
          <li>
            Passations :{" "}
            {note.handoffs.length === 0
              ? "aucune"
              : note.handoffs
                  .map(
                    (handoff) =>
                      `${handoff.handoff_id} (tâche ${handoff.task_id}, v${handoff.version})`,
                  )
                  .join(" · ")}
          </li>
          <li>
            Consultations Bridge :{" "}
            {note.consultations.length === 0
              ? "aucune"
              : note.consultations
                  .map(
                    (consultation) =>
                      `${consultation.consultation_type} (${labelOf(
                        INVOCATION_STATUS_LABELS,
                        consultation.status,
                      )}, invocation ${consultation.invocation_id})`,
                  )
                  .join(" · ")}
          </li>
        </ul>
        <p className="workspace-notes__meta">
          Un transfert de tâche reste une décision de la vue « Plan et tâches »
          ; cette vue se limite aux usages rattachés à la note.
        </p>
      </details>
    </section>
  );
}
