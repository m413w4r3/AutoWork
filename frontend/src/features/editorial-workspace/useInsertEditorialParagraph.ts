import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";

import {
  insertEditorialParagraph,
  type EditorialEvidenceReference,
  type EditorialManualInsertParagraphPosition,
  type EditorialManualInsertParagraphResult,
} from "../../api/editorialWorkspace";
import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";

export interface InsertEditorialParagraphInput {
  occurrenceId: string;
  snapshotId: string;
  position: EditorialManualInsertParagraphPosition;
  text: string;
  evidenceRefs: EditorialEvidenceReference[];
}

function sortedEvidenceRefs(
  references: readonly EditorialEvidenceReference[],
): EditorialEvidenceReference[] {
  return [...references].sort((left, right) => {
    const leftIdentity = `${left.source_document_id}:${left.kind}:${left.evidence_key}`;
    const rightIdentity = `${right.source_document_id}:${right.kind}:${right.evidence_key}`;
    if (leftIdentity < rightIdentity) return -1;
    if (leftIdentity > rightIdentity) return 1;
    return 0;
  });
}

export function insertEditorialParagraphRequestIdentity(
  input: InsertEditorialParagraphInput,
): string {
  return JSON.stringify([
    input.snapshotId,
    input.occurrenceId,
    input.position,
    input.text,
    sortedEvidenceRefs(input.evidenceRefs).map((reference) => [
      reference.source_document_id,
      reference.kind,
      reference.evidence_key,
    ]),
  ]);
}

export function useInsertEditorialParagraph(subjectId: string) {
  const queryClient = useQueryClient();
  const idempotencyKeys = useRef(new Map<string, string>());

  return useMutation<
    EditorialManualInsertParagraphResult,
    Error,
    InsertEditorialParagraphInput
  >({
    mutationFn: (input) => {
      const identity = insertEditorialParagraphRequestIdentity(input);
      let idempotencyKey = idempotencyKeys.current.get(identity);
      if (!idempotencyKey) {
        idempotencyKey = crypto.randomUUID();
        idempotencyKeys.current.set(identity, idempotencyKey);
      }
      return insertEditorialParagraph(
        subjectId,
        input.occurrenceId,
        idempotencyKey,
        {
          snapshot_id: input.snapshotId,
          position: input.position,
          text: input.text,
          evidence_refs: sortedEvidenceRefs(input.evidenceRefs),
        },
      );
    },
    onSuccess: async (_result, input) => {
      idempotencyKeys.current.delete(
        insertEditorialParagraphRequestIdentity(input),
      );
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: editorialWorkspaceQueryKeys.snapshot(subjectId),
        }),
        queryClient.invalidateQueries({
          queryKey: editorialWorkspaceQueryKeys.history(subjectId),
        }),
        queryClient.invalidateQueries({
          queryKey: ["editorial-pdf-status", subjectId],
        }),
        queryClient.invalidateQueries({
          queryKey: ["editorial-composition-status", subjectId],
        }),
        queryClient.invalidateQueries({
          queryKey: editorialWorkspaceQueryKeys.threadsForOccurrence(
            subjectId,
            input.occurrenceId,
          ),
        }),
        queryClient.invalidateQueries({
          queryKey: editorialWorkspaceQueryKeys.proposalsForOccurrence(
            subjectId,
            input.occurrenceId,
          ),
        }),
        queryClient.invalidateQueries({
          queryKey: editorialWorkspaceQueryKeys.serverDraft(
            subjectId,
            input.occurrenceId,
          ),
        }),
      ]);
    },
  });
}
