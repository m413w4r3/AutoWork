import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";

import {
  deleteEditorialParagraph,
  type EditorialManualDeleteParagraphResult,
} from "../../api/editorialWorkspace";
import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";

export interface DeleteEditorialParagraphInput {
  occurrenceId: string;
  snapshotId: string;
}

export function deleteEditorialParagraphRequestIdentity(
  input: DeleteEditorialParagraphInput,
): string {
  return JSON.stringify([input.snapshotId, input.occurrenceId]);
}

export function useDeleteEditorialParagraph(subjectId: string) {
  const queryClient = useQueryClient();
  const idempotencyKeys = useRef(new Map<string, string>());

  return useMutation<
    EditorialManualDeleteParagraphResult,
    Error,
    DeleteEditorialParagraphInput
  >({
    mutationFn: (input) => {
      const identity = deleteEditorialParagraphRequestIdentity(input);
      let idempotencyKey = idempotencyKeys.current.get(identity);
      if (!idempotencyKey) {
        idempotencyKey = crypto.randomUUID();
        idempotencyKeys.current.set(identity, idempotencyKey);
      }
      return deleteEditorialParagraph(
        subjectId,
        input.occurrenceId,
        idempotencyKey,
        { snapshot_id: input.snapshotId },
      );
    },
    onSuccess: async (_result, input) => {
      idempotencyKeys.current.delete(
        deleteEditorialParagraphRequestIdentity(input),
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
