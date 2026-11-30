import { useState } from "react";
import type { FormEvent } from "react";

import { useEditAnalystNote } from "../../../api/analystOpinion";
import type {
  InvestigationFinding,
  InvestigationObservation,
} from "../../../api/investigation";
import type {
  ArticleAnchorViewV1,
  ArticleSectionViewV1,
} from "../api/articleAnchors";
import type { NoteAnchorGroup } from "./anchor";
import {
  BLOCK_LABELS,
  EVIDENCE_KIND_LABELS,
  FINDING_KIND_LABELS,
  NOTE_RELATION_LABELS,
  NOTE_STATE_LABELS,
  truncate,
} from "./labels";
import { describeApiError } from "./errors";
import type { AnalystNoteV1 } from "./types";

function domId(anchor: string): string {
  return anchor.replace(/[^a-zA-Z0-9_-]/g, "-");
}

function articleAnchorLocationLabel(
  anchor: string,
  anchors: ArticleAnchorViewV1[],
  sections: ArticleSectionViewV1[],
): string {
  const item = anchors.find((candidate) => candidate.anchor === anchor);
  if (item === undefined) return "Emplacement de l’article non disponible";
  const paragraph = (item.paragraph_index ?? 0) + 1;
  if (item.section_index === null) return `Chapô, paragraphe ${paragraph}`;
  const heading = sections.find(
    (section) => section.section_index === item.section_index,
  )?.heading;
  return `Section ${item.section_index + 1}${heading ? ` · ${heading}` : ""}, paragraphe ${paragraph}`;
}

export function NoteAnchorList({
  groups,
  selectedAnchor,
  onSelectNote,
  anchors,
  sections,
  findings,
  observations,
  investigationId,
  opinionId,
  opinionVersion,
  opinionStatus,
}: {
  groups: NoteAnchorGroup[];
  selectedAnchor: string;
  onSelectNote: (note: AnalystNoteV1) => void;
  anchors: ArticleAnchorViewV1[];
  sections: ArticleSectionViewV1[];
  findings: InvestigationFinding[];
  observations: InvestigationObservation[];
  investigationId: string;
  opinionId: string | null;
  opinionVersion: number | null;
  opinionStatus: "draft" | "approved" | "rejected" | null;
}) {
  return (
    <section className="job-card" aria-labelledby="opinion-notes-list-heading">
      <h3 id="opinion-notes-list-heading">Notes par ancre</h3>
      <p>
        Plusieurs blocs « Note de l’analyste » peuvent viser des endroits
        différents de l’article. Chaque acceptation ne remplace que la note de
        son ancre.
      </p>
      {groups.length === 0 ? (
        <p>Aucune note n’est encore ancrée dans cet avis.</p>
      ) : (
        <div role="list">
          {groups.map((group) => (
            <section
              key={group.anchor}
              role="listitem"
              aria-labelledby={`opinion-note-anchor-${domId(group.anchor)}`}
            >
              <h4 id={`opinion-note-anchor-${domId(group.anchor)}`}>
                {articleAnchorLocationLabel(group.anchor, anchors, sections)} ·{" "}
                {group.notes.length === 1
                  ? "1 note"
                  : `${group.notes.length} notes`}
              </h4>
              <ul>
                {group.notes.map((note) => {
                  const bridgeAuthored = note.bridge_authored === true;
                  return (
                    <li key={note.id}>
                      <button
                        type="button"
                        className="button button--secondary"
                        aria-pressed={selectedAnchor === note.anchor}
                        onClick={() => onSelectNote(note)}
                      >
                        Examiner la note
                      </button>
                      {opinionId !== null &&
                      opinionVersion !== null &&
                      (opinionStatus === "draft" ||
                        opinionStatus === "approved") &&
                      note.bridge_authored === true &&
                      note.bridge_draft_ref != null ? (
                        <HumanNoteEditAction
                          investigationId={investigationId}
                          opinionId={opinionId}
                          opinionVersion={opinionVersion}
                          note={note}
                        />
                      ) : null}
                      <p>{note.text}</p>
                      <ul aria-label="Qualification et provenance de la note">
                        <li>
                          État : {NOTE_STATE_LABELS[note.state]} · relation :{" "}
                          {NOTE_RELATION_LABELS[note.relation]}
                        </li>
                        <li>
                          {bridgeAuthored
                            ? note.human_edit === undefined ||
                              note.human_edit === null
                              ? "Rédigée par Bridge"
                              : `Rédigée par Bridge · éditée par ${note.human_edit.actor_id}`
                            : "Sans provenance Bridge"}
                          {note.bridge_block_type
                            ? ` · bloc ${BLOCK_LABELS[note.bridge_block_type]}`
                            : ""}
                        </li>
                        {note.bridge_modified_by_operator === true ? (
                          <li className="verification-warning">
                            Prose Bridge modifiée par un opérateur : une
                            nouvelle proposition Bridge est requise.
                          </li>
                        ) : null}
                        <li>
                          Findings cités :{" "}
                          {note.finding_refs.length === 0
                            ? "aucun"
                            : note.finding_refs
                                .map((id) => {
                                  const finding = findings.find(
                                    (item) => item.id === id,
                                  );
                                  return finding === undefined
                                    ? "Finding indisponible"
                                    : `${FINDING_KIND_LABELS[finding.kind] ?? finding.kind} · ${truncate(finding.statement)}`;
                                })
                                .join(" ; ")}
                        </li>
                        <li>
                          Observations citées :{" "}
                          {note.evidence_refs.length === 0
                            ? "aucune"
                            : note.evidence_refs
                                .map((id) => {
                                  const observation = observations.find(
                                    (item) => item.id === id,
                                  );
                                  return observation === undefined
                                    ? "Observation indisponible"
                                    : `${EVIDENCE_KIND_LABELS[observation.kind] ?? observation.kind} · ${observation.source} · ${observation.object_type} ${observation.object_id}`;
                                })
                                .join(" ; ")}
                        </li>
                      </ul>
                      <details>
                        <summary>Provenance technique</summary>
                        <p>
                          Ancre <code>{note.anchor}</code> · note{" "}
                          <code>{note.id}</code>
                        </p>
                        <p>
                          Findings cités :{" "}
                          {note.finding_refs.length === 0
                            ? "aucun"
                            : note.finding_refs.map((id) => (
                                <code key={id}>{id} </code>
                              ))}
                        </p>
                        <p>
                          Observations citées :{" "}
                          {note.evidence_refs.length === 0
                            ? "aucune"
                            : note.evidence_refs.map((id) => (
                                <code key={id}>{id} </code>
                              ))}
                        </p>
                        {note.bridge_draft_ref ? (
                          <p>
                            Invocation Bridge{" "}
                            <code>{note.bridge_draft_ref.invocation_id}</code> ·
                            texte SHA-256{" "}
                            <code>{note.bridge_draft_ref.text_sha256}</code>
                          </p>
                        ) : null}
                        {note.human_edit ? (
                          <>
                            <p>
                              Édition humaine de la version Bridge v
                              {note.human_edit.bridge_origin_opinion_version} ·
                              acteur <code>{note.human_edit.actor_id}</code>
                            </p>
                            <p>Motif : {note.human_edit.reason}</p>
                            <p>
                              Texte édité SHA-256{" "}
                              <code>{note.human_edit.edited_text_sha256}</code>
                            </p>
                          </>
                        ) : null}
                      </details>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </div>
      )}
    </section>
  );
}

function HumanNoteEditAction({
  investigationId,
  opinionId,
  opinionVersion,
  note,
}: {
  investigationId: string;
  opinionId: string;
  opinionVersion: number;
  note: AnalystNoteV1;
}) {
  const edit = useEditAnalystNote(investigationId);
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(note.text);
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);

  function beginEdit() {
    edit.reset();
    setText(note.text);
    setReason("");
    setConfirmed(false);
    setEditing(true);
  }

  function submitEdit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!confirmed) return;
    edit.mutate(
      {
        opinionId,
        observationId: note.id,
        expected_version: opinionVersion,
        text,
        reason,
      },
      { onSuccess: () => setEditing(false) },
    );
  }

  return (
    <div className="human-note-edit">
      {editing ? null : (
        <button
          type="button"
          className="button button--secondary"
          onClick={beginEdit}
        >
          Éditer la Note
        </button>
      )}
      {editing ? (
        <form className="human-note-edit__form" onSubmit={submitEdit}>
          <label htmlFor={`human-note-text-${note.id}`}>
            Texte exact de la Note
          </label>
          <textarea
            id={`human-note-text-${note.id}`}
            value={text}
            maxLength={6000}
            required
            rows={8}
            onChange={(event) => setText(event.currentTarget.value)}
          />
          <label htmlFor={`human-note-reason-${note.id}`}>
            Motif obligatoire
          </label>
          <textarea
            id={`human-note-reason-${note.id}`}
            value={reason}
            maxLength={4000}
            required
            rows={3}
            onChange={(event) => setReason(event.currentTarget.value)}
          />
          <label>
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(event) => setConfirmed(event.currentTarget.checked)}
            />
            Je confirme la création d’une nouvelle version DRAFT de l’avis.
          </label>
          <p>
            Le texte Bridge d’origine reste conservé. Cette version devra être
            approuvée de nouveau avant toute publication.
          </p>
          <button type="submit" disabled={!confirmed || edit.isPending}>
            {edit.isPending ? "Enregistrement…" : "Confirmer l’édition"}
          </button>
          <button
            type="button"
            className="button button--secondary"
            disabled={edit.isPending}
            onClick={() => setEditing(false)}
          >
            Annuler
          </button>
          {edit.isError ? (
            <p className="error-message" role="alert">
              Édition refusée : {describeApiError(edit.error).message} · code :{" "}
              {describeApiError(edit.error).code}
            </p>
          ) : null}
        </form>
      ) : null}
      {edit.data ? (
        <p role="status">
          Nouvelle version DRAFT v{edit.data.draft.version} enregistrée. Elle
          doit être approuvée de nouveau avant publication.
        </p>
      ) : null}
    </div>
  );
}
