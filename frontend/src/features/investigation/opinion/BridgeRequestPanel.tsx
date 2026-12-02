import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";

import type {
  InvestigationFinding,
  InvestigationObservation,
} from "../../../api/investigation";
import { articleAnchorsKeys, useArticleAnchors } from "../api/articleAnchors";
import {
  useRequestNoteProposal,
  useReconcileAmbiguousNoteInvocation,
  type AnalystObservationRelation,
  type AnalystObservationState,
  type NoteContentBlockV1,
  type NoteProposalRequestV1,
  type ProseOpinionBlockType,
} from "../api/opinionProposals";
import type { TaskView } from "../api/tasks";
import { AnchorPicker } from "./AnchorPicker";
import { ANCHOR_EXAMPLES, classifyAnchor } from "./anchor";
import {
  ambiguousInvocationRecovery,
  describeApiError,
  isAnchorReloadError,
} from "./errors";
import {
  BLOCK_LABELS,
  BLOCK_ORDER,
  NOTE_RELATION_LABELS,
  NOTE_STATE_LABELS,
} from "./labels";
import {
  FindingReferencePicker,
  ObservationReferencePicker,
  ObservationSelectionSummary,
} from "./ReferencePicker";
import {
  buildDraftingQuestion,
  getDraftingIntent,
  type DraftingIntent,
} from "./intents";
import type { AnalystNoteV1, OpinionVersionV1 } from "./types";
import { createIdempotencyKey } from "../api/client";

export interface BridgeCorrectionSeed {
  proposalId: string;
  anchor: string;
  blockType: ProseOpinionBlockType;
  contentBlocks: NoteContentBlockV1[];
  findingRefs: string[];
  observationRefs: string[];
  noteState: AnalystObservationState;
  noteRelation: AnalystObservationRelation;
  taskId: string | null;
}

/**
 * F1 task-card links open this view as
 * `?vue=opinion&task_id=<id>&bridge_intent=draft_text|review_text`.
 * Only these two values are canonical; anything else falls back to drafting.
 */
function bridgeIntentFromParam(value: string | null): DraftingIntent {
  return value === "review_text" ? "verifier" : "rediger";
}

function searchParam(name: string): string | null {
  return new URL(window.location.href).searchParams.get(name);
}

const REQUEST_MODES: Array<{ id: DraftingIntent; label: string }> = [
  { id: "rediger", label: "Rédiger" },
  { id: "corriger", label: "Réviser / corriger" },
  { id: "verifier", label: "Critiquer" },
];
const DEFAULT_DRAFTING_INSTRUCTION =
  "Ne pas commenter le dossier ni la numérotation des références";

function locationLabel(
  anchor: string,
  catalog: ReturnType<typeof useArticleAnchors>["data"],
): string {
  const item = catalog?.anchors.find(
    (candidate) => candidate.anchor === anchor,
  );
  if (item === undefined) return "Emplacement de l’article non disponible";
  const paragraph = (item.paragraph_index ?? 0) + 1;
  if (item.section_index === null) return `Chapô, paragraphe ${paragraph}`;
  const section = item.section_index + 1;
  const heading = catalog?.sections?.find(
    (candidate) => candidate.section_index === item.section_index,
  )?.heading;
  return `Section ${section}${heading ? ` · ${heading}` : ""}, paragraphe ${paragraph}`;
}

export function BridgeRequestPanel({
  investigationId,
  opinion,
  notes,
  findings,
  observations,
  tasks,
  workingStateVersion,
  workingStateError,
  anchor,
  blockType,
  contentBlocks,
  onAnchorChange,
  onBlockTypeChange,
  onRequested,
  correctionSeed = null,
  children,
}: {
  investigationId: string;
  opinion: OpinionVersionV1 | null;
  notes: AnalystNoteV1[];
  findings: InvestigationFinding[];
  observations: InvestigationObservation[];
  tasks: TaskView[];
  workingStateVersion: number | null;
  workingStateError: boolean;
  anchor: string;
  blockType: ProseOpinionBlockType;
  contentBlocks: NoteContentBlockV1[];
  onAnchorChange: (anchor: string) => void;
  onBlockTypeChange: (blockType: ProseOpinionBlockType) => void;
  onRequested: (proposalId: string) => void;
  correctionSeed?: BridgeCorrectionSeed | null;
  children?: ReactNode;
}) {
  const queryClient = useQueryClient();
  const submitReasonId = useId();
  const request = useRequestNoteProposal(investigationId);
  const reconcile = useReconcileAmbiguousNoteInvocation(investigationId);
  const articleAnchorsQuery = useArticleAnchors(investigationId);
  const articleCatalog = articleAnchorsQuery.data;
  // A task-card link pre-fills the request; the URL is read once at mount so a
  // later manual change is never overwritten.
  const [requestedTaskId] = useState(() => searchParam("task_id") ?? "");
  const [intent, setIntent] = useState<DraftingIntent>(() =>
    correctionSeed === null
      ? bridgeIntentFromParam(searchParam("bridge_intent"))
      : "corriger",
  );
  const [correctionInstruction, setCorrectionInstruction] = useState("");
  const [draftingInstruction, setDraftingInstruction] = useState(
    DEFAULT_DRAFTING_INSTRUCTION,
  );
  const [reconciliationReason, setReconciliationReason] = useState("");
  const [reconciliationNotice, setReconciliationNotice] = useState<
    string | null
  >(null);
  const reconciliationIdempotency = useRef<{
    invocationId: string;
    expectedVersion: number;
    key: string;
  } | null>(null);
  const [findingRefs, setFindingRefs] = useState<string[]>(
    () => correctionSeed?.findingRefs ?? [],
  );
  const [observationRefs, setObservationRefs] = useState<string[]>(
    () => correctionSeed?.observationRefs ?? [],
  );
  const [taskId, setTaskId] = useState(() => correctionSeed?.taskId ?? "");
  const [noteState, setNoteState] = useState<AnalystObservationState>(
    () => correctionSeed?.noteState ?? "unresolved",
  );
  const [noteRelation, setNoteRelation] = useState<AnalystObservationRelation>(
    () => correctionSeed?.noteRelation ?? "unresolved",
  );

  const targetType = classifyAnchor(anchor);
  const currentNote = notes.find((note) => note.anchor === anchor) ?? null;
  const reviewAvailable = currentNote?.bridge_authored === true;
  const selectedIntent = getDraftingIntent(intent);
  const requestError = request.isError ? describeApiError(request.error) : null;
  const ambiguousRequestError =
    requestError?.code === "ambiguous_tool_invocation_requires_reconciliation";
  const ambiguousRecovery = request.isError
    ? ambiguousInvocationRecovery(request.error)
    : null;

  useEffect(() => {
    if (correctionSeed !== null || requestedTaskId === "" || taskId !== "") {
      return;
    }
    if (tasks.some((task) => task.id === requestedTaskId)) {
      setTaskId(requestedTaskId);
    }
  }, [correctionSeed, requestedTaskId, taskId, tasks]);

  useEffect(() => {
    // The anchor is selected asynchronously; until one is chosen the note
    // existence is unknown, so a requested review intent is not discarded.
    if (
      selectedIntent.requiresCurrentBridgeNote &&
      !reviewAvailable &&
      anchor !== ""
    ) {
      setIntent("rediger");
    }
  }, [anchor, reviewAvailable, selectedIntent.requiresCurrentBridgeNote]);

  const sourcesMissing =
    noteState !== "unresolved" &&
    findingRefs.length === 0 &&
    observationRefs.length === 0;
  const correctionInstructionMissing =
    intent === "corriger" && correctionInstruction.trim() === "";
  const correctionSourceMissing =
    intent === "corriger" && correctionSeed === null;

  const submitBlockedReason = ambiguousRequestError
    ? "Réconciliez l’invocation Bridge précédente avant de demander une nouvelle proposition."
    : targetType === null
      ? `Ancre invalide. Utilisez ${ANCHOR_EXAMPLES}.`
      : workingStateError
        ? "L’état de travail de l’enquête est indisponible : la demande est désactivée."
        : workingStateVersion === null
          ? "La version de l’état de travail n’est pas encore chargée."
          : selectedIntent.requiresCurrentBridgeNote && !reviewAvailable
            ? "La critique exige une note existante rédigée par Bridge à cette ancre."
            : sourcesMissing
              ? "Sélectionnez au moins un finding ou une observation pour une note observée ou inférée."
              : correctionInstructionMissing
                ? "Saisissez une consigne de correction pour Bridge."
                : correctionSourceMissing
                  ? "Ouvrez une proposition Bridge à corriger avant de demander une révision."
                  : null;

  function reconcileAmbiguousInvocation() {
    if (ambiguousRecovery === null || reconciliationReason.trim() === "") {
      return;
    }
    let idempotency = reconciliationIdempotency.current;
    if (
      idempotency === null ||
      idempotency.invocationId !== ambiguousRecovery.invocationId ||
      idempotency.expectedVersion !== ambiguousRecovery.expectedVersion
    ) {
      idempotency = {
        invocationId: ambiguousRecovery.invocationId,
        expectedVersion: ambiguousRecovery.expectedVersion,
        key: createIdempotencyKey(),
      };
      reconciliationIdempotency.current = idempotency;
    }
    setReconciliationNotice(null);
    reconcile.mutate(
      {
        invocationId: ambiguousRecovery.invocationId,
        expectedVersion: ambiguousRecovery.expectedVersion,
        reason: reconciliationReason.trim(),
        idempotencyKey: idempotency.key,
      },
      {
        onSuccess: () => {
          request.reset();
          setReconciliationReason("");
          setReconciliationNotice(
            "L’invocation est clôturée comme échouée. Aucune nouvelle demande Bridge n’a été envoyée ; vous pouvez en lancer une explicitement.",
          );
          reconciliationIdempotency.current = null;
        },
      },
    );
  }

  function submit() {
    if (targetType === null || workingStateVersion === null) return;
    const baseQuestion = buildDraftingQuestion(intent, {
      anchor,
      blockType,
      state: noteState,
      relation: noteRelation,
      findingRefs,
      observationRefs,
    });
    const question =
      intent === "corriger"
        ? `Consigne de correction de l’analyste (instruction uniquement, jamais texte publiable) :\n${correctionInstruction.trim()}`
        : draftingInstruction.trim() === ""
          ? baseQuestion
          : `Consigne pour Bridge (instruction uniquement, jamais texte publiable) :\n${draftingInstruction.trim()}\n\n${baseQuestion}`;
    const common = {
      anchor,
      target_block_type: targetType,
      bridge_block_type: blockType,
      consultation_type: selectedIntent.consultationType,
      note_state: noteState,
      note_relation: noteRelation,
      finding_refs: findingRefs,
      observation_refs: observationRefs,
      ...(contentBlocks.length === 0 ? {} : { content_blocks: contentBlocks }),
      ...(taskId === "" ? {} : { task_id: taskId }),
      question,
      ...(intent === "corriger" && correctionSeed !== null
        ? { revision_source_proposal_id: correctionSeed.proposalId }
        : {}),
      expected_working_state_version: workingStateVersion,
    };
    const payload: NoteProposalRequestV1 = opinion
      ? {
          ...common,
          base_opinion_version: opinion.version,
          base_opinion_sha256: opinion.content_sha256,
        }
      : common;
    request.mutate(payload, {
      onSuccess: (response) => onRequested(response.proposal.id),
    });
  }

  function reloadAnchors() {
    void queryClient.invalidateQueries({
      queryKey: articleAnchorsKeys.all(investigationId),
    });
  }

  const currentLocation = locationLabel(anchor, articleCatalog);

  return (
    <section
      className="job-card opinion-bridge-request"
      aria-labelledby="opinion-bridge-request"
    >
      <h3 id="opinion-bridge-request">
        {correctionSeed === null
          ? "Demander une proposition à Bridge"
          : "Demander une correction à Bridge"}
      </h3>

      <section
        className="opinion-bridge-request__context"
        aria-label="Contexte du paragraphe sélectionné"
      >
        <h4>Contexte du paragraphe</h4>
        <p>{currentLocation}</p>
        {articleAnchorsQuery.isPending ? (
          <p role="status">Chargement du paragraphe…</p>
        ) : articleAnchorsQuery.isError ? (
          <p className="verification-warning" role="note">
            Le texte du paragraphe sélectionné est indisponible.
          </p>
        ) : (
          <p>
            {articleCatalog?.anchors.find((item) => item.anchor === anchor)
              ?.text ?? "Aucun paragraphe correspondant dans le catalogue."}
          </p>
        )}
        {currentNote === null ? (
          <p>Aucune note existante à cet emplacement.</p>
        ) : (
          <section aria-label="Note existante">
            <h5>Note existante</h5>
            <p>{currentNote.text}</p>
          </section>
        )}
      </section>

      {correctionSeed === null ? (
        <AnchorPicker
          investigationId={investigationId}
          anchor={anchor}
          onAnchorChange={onAnchorChange}
          notes={notes}
          proposal={request.data?.proposal ?? null}
        />
      ) : null}

      <FindingReferencePicker
        findings={findings}
        totalCount={findings.length}
        selectedIds={findingRefs}
        onChange={setFindingRefs}
      />
      <ObservationReferencePicker
        observations={observations}
        totalCount={observations.length}
        investigationId={investigationId}
        selectedIds={observationRefs}
        onChange={setObservationRefs}
      />

      <fieldset>
        <legend>Action demandée à Bridge</legend>
        {REQUEST_MODES.map((mode) => {
          const option = getDraftingIntent(mode.id);
          const disabled =
            (option.requiresCurrentBridgeNote && !reviewAvailable) ||
            (mode.id === "corriger" && correctionSeed === null);
          return (
            <label key={mode.id}>
              <input
                type="radio"
                name="opinion-drafting-intent"
                value={mode.id}
                checked={intent === mode.id}
                disabled={disabled}
                onChange={() => setIntent(mode.id)}
              />{" "}
              {mode.label}
              {disabled ? " (note Bridge existante requise)" : ""}
            </label>
          );
        })}
      </fieldset>

      {correctionSeed === null ? (
        <p className="verification-warning" role="note">
          Ouvrez une proposition Bridge à corriger avant de demander une
          révision.
        </p>
      ) : null}

      {intent === "corriger" ? (
        <>
          <label htmlFor="opinion-correction-instruction">
            Consigne de correction pour Bridge (instruction, jamais texte
            publiable)
          </label>
          <textarea
            id="opinion-correction-instruction"
            value={correctionInstruction}
            onChange={(event) =>
              setCorrectionInstruction(event.currentTarget.value)
            }
          />
        </>
      ) : null}
      {intent === "rediger" ? (
        <>
          <label htmlFor="opinion-drafting-instruction">
            Consigne pour Bridge (facultatif)
          </label>
          <textarea
            id="opinion-drafting-instruction"
            value={draftingInstruction}
            onChange={(event) =>
              setDraftingInstruction(event.currentTarget.value)
            }
          />
        </>
      ) : null}

      <label htmlFor="opinion-note-block">Bloc de l’avis visé</label>
      <select
        id="opinion-note-block"
        value={blockType}
        onChange={(event) =>
          onBlockTypeChange(event.currentTarget.value as ProseOpinionBlockType)
        }
      >
        {BLOCK_ORDER.map((value) => (
          <option key={value} value={value}>
            {BLOCK_LABELS[value]}
          </option>
        ))}
      </select>

      <details>
        <summary>Qualification et contenu vérifiable</summary>
        <label htmlFor="opinion-note-state">État de la note</label>
        <select
          id="opinion-note-state"
          value={noteState}
          onChange={(event) =>
            setNoteState(event.currentTarget.value as AnalystObservationState)
          }
        >
          {Object.entries(NOTE_STATE_LABELS).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>

        <label htmlFor="opinion-note-relation">Relation aux références</label>
        <select
          id="opinion-note-relation"
          value={noteRelation}
          onChange={(event) =>
            setNoteRelation(
              event.currentTarget.value as AnalystObservationRelation,
            )
          }
        >
          {Object.entries(NOTE_RELATION_LABELS).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>

        <label htmlFor="opinion-note-task">Tâche liée (facultatif)</label>
        <select
          id="opinion-note-task"
          value={taskId}
          onChange={(event) => setTaskId(event.currentTarget.value)}
        >
          <option value="">Aucune tâche</option>
          {tasks.map((task) => (
            <option key={task.id} value={task.id}>
              {task.title} · {task.status}
            </option>
          ))}
        </select>

        {children}
      </details>

      {request.isError ? (
        <>
          <p className="error-message" role="alert">
            {intent === "corriger"
              ? "Impossible d’envoyer la demande de correction : "
              : "Impossible de demander la proposition : "}
            {describeApiError(request.error).message}
            {intent === "corriger"
              ? null
              : ambiguousRequestError
                ? null
                : ` · code : ${requestError?.code ?? "network_error"}`}
          </p>
          {ambiguousRequestError ? (
            <div className="verification-warning" role="alert">
              <p>
                La réponse de la demande précédente est incertaine. Vous pouvez
                clôturer l’invocation comme échouée avec un motif humain avant
                toute nouvelle demande.
              </p>
              {ambiguousRecovery === null ? (
                <p>
                  Les détails de l’invocation ne sont plus disponibles.
                  Rechargez l’enquête avant de poursuivre.
                </p>
              ) : (
                <>
                  <label htmlFor="opinion-invocation-reconciliation-reason">
                    Motif de la décision humaine
                  </label>
                  <textarea
                    id="opinion-invocation-reconciliation-reason"
                    maxLength={4000}
                    value={reconciliationReason}
                    onChange={(event) =>
                      setReconciliationReason(event.currentTarget.value)
                    }
                  />
                  <button
                    type="button"
                    className="button button--secondary"
                    disabled={
                      reconciliationReason.trim() === "" || reconcile.isPending
                    }
                    aria-busy={reconcile.isPending}
                    onClick={reconcileAmbiguousInvocation}
                  >
                    {reconcile.isPending
                      ? "Enregistrement de la décision…"
                      : "Marquer comme échouée"}
                  </button>
                </>
              )}
              {reconcile.isError ? (
                <p className="error-message" role="alert">
                  Impossible d’enregistrer la décision humaine :{" "}
                  {describeApiError(reconcile.error).message}
                </p>
              ) : null}
            </div>
          ) : null}
          {isAnchorReloadError(request.error) ? (
            <div className="verification-warning" role="alert">
              <p>
                L’ancre ou la base de publication a changé. Rechargez les ancres
                avant de redemander une proposition.
              </p>
              <button type="button" onClick={reloadAnchors}>
                Recharger les ancres
              </button>
            </div>
          ) : null}
        </>
      ) : null}
      {reconciliationNotice !== null ? (
        <p role="status">{reconciliationNotice}</p>
      ) : null}
      {request.isPending ? (
        <p role="status" aria-live="polite">
          Demande à Bridge en cours ; cette opération peut prendre plusieurs
          minutes.
        </p>
      ) : null}
      {request.data ? (
        <p role="status">
          Nouvelle proposition Bridge demandée · statut{" "}
          {request.data.invocation_status} ·{" "}
          {request.data.materialised
            ? "texte Bridge stocké disponible"
            : "réponse Bridge en attente"}
          .
        </p>
      ) : null}

      <ObservationSelectionSummary
        selectedIds={observationRefs}
        onClear={setObservationRefs}
      />
      <button
        type="button"
        className="button button--secondary"
        disabled={submitBlockedReason !== null || request.isPending}
        aria-describedby={
          submitBlockedReason === null ? undefined : submitReasonId
        }
        aria-busy={request.isPending}
        onClick={submit}
      >
        {request.isPending
          ? "Demande en cours…"
          : intent === "corriger"
            ? "Envoyer la demande de correction"
            : "Demander à Bridge"}
      </button>
      {submitBlockedReason ? (
        <p id={submitReasonId} className="verification-warning" role="note">
          {submitBlockedReason}
        </p>
      ) : null}
    </section>
  );
}
