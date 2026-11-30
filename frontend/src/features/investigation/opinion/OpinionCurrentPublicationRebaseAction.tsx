import { useState } from "react";

import { useRebaseAnalystOpinionToCurrentPublication } from "../../../api/analystOpinion";
import type { OpinionVersionV1 } from "./types";

export function OpinionCurrentPublicationRebaseAction({
  opinion,
  stale,
}: {
  opinion: OpinionVersionV1;
  stale: boolean;
}) {
  const [confirming, setConfirming] = useState(false);
  const mutation = useRebaseAnalystOpinionToCurrentPublication(
    opinion.investigation_id,
  );
  const completedRebase =
    mutation.data !== undefined &&
    (mutation.variables?.expected_version === opinion.version ||
      mutation.data.draft.version === opinion.version) &&
    mutation.data.draft.id === opinion.id
      ? mutation.data
      : undefined;
  const persistedReviewNotes = (opinion.observations ?? []).filter(
    (note) => note.anchor_review_required === true,
  );

  if (
    !stale &&
    completedRebase === undefined &&
    persistedReviewNotes.length === 0
  ) {
    return null;
  }

  const notesById = new Map(
    (opinion.observations ?? []).map((note) => [note.id, note]),
  );
  const reviewIds =
    completedRebase?.rebase.analyst_observation_ids_requiring_review ??
    persistedReviewNotes.map((note) => note.id);

  return (
    <div className="opinion-current-publication-rebase" aria-live="polite">
      {stale ? (
        <button
          type="button"
          className="button button--secondary"
          disabled={mutation.isPending}
          onClick={() => {
            mutation.reset();
            setConfirming(true);
          }}
        >
          Actualiser l’Avis sur la publication courante
        </button>
      ) : null}

      {confirming ? (
        <div className="opinion-current-publication-rebase__confirmation">
          <p>
            Cette action crée une nouvelle version brouillon sur la publication
            vérifiée courante. Elle ne l’approuve ni ne la publie. Les Notes
            dont l’ancre a changé seront marquées à revoir.
          </p>
          <button
            type="button"
            className="button button--primary"
            disabled={mutation.isPending}
            onClick={() => {
              setConfirming(false);
              mutation.mutate({
                opinionId: opinion.id,
                expected_version: opinion.version,
                expected_sha256: opinion.content_sha256,
              });
            }}
          >
            {mutation.isPending
              ? "Actualisation…"
              : "Confirmer l’actualisation"}
          </button>
          <button
            type="button"
            className="button button--secondary"
            disabled={mutation.isPending}
            onClick={() => setConfirming(false)}
          >
            Annuler
          </button>
        </div>
      ) : null}

      {mutation.isError ? (
        <p role="alert" className="error-message">
          Échec de l’actualisation de l’Avis : {mutation.error.message}
        </p>
      ) : null}

      {completedRebase !== undefined ? (
        <div
          className="opinion-current-publication-rebase__result"
          role="status"
        >
          <p>
            Avis v{completedRebase.draft.version} créé en brouillon. Une
            approbation humaine reste requise.
          </p>
        </div>
      ) : null}

      {completedRebase !== undefined || persistedReviewNotes.length > 0 ? (
        <section aria-label="Notes à revoir">
          <h4>Notes à revoir</h4>
          {reviewIds.length > 0 ? (
            <ul>
              {reviewIds.map((id) => {
                const note = notesById.get(id);
                return (
                  <li key={id}>
                    <strong>{note?.anchor ?? `Note ${id}`} · À revoir</strong>
                    {note === undefined ? null : <p>{note.text}</p>}
                  </li>
                );
              })}
            </ul>
          ) : (
            <p>Aucune Note ne nécessite de revue d’ancre.</p>
          )}
        </section>
      ) : null}
    </div>
  );
}
