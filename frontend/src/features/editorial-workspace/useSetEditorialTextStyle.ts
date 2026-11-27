import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";

import {
  setEditorialTextStyle,
  type EditorialSetTextStyleRequest,
  type EditorialSetTextStyleResult,
  type EditorialTextStyleApiError,
} from "../../api/editorialWorkspace";
import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";

export interface SetEditorialTextStyleInput {
  occurrenceId: string;
  snapshotId: string;
  term: string;
  occurrenceIndex: number;
  role: EditorialSetTextStyleRequest["role"];
}

export function editorialTextStyleRequestIdentity(
  input: SetEditorialTextStyleInput,
): string {
  return JSON.stringify([
    input.snapshotId,
    input.occurrenceId,
    input.term,
    input.occurrenceIndex,
    input.role,
  ]);
}

export function useSetEditorialTextStyle(subjectId: string) {
  const queryClient = useQueryClient();
  const idempotencyKeys = useRef(new Map<string, string>());

  return useMutation<
    EditorialSetTextStyleResult,
    EditorialTextStyleApiError,
    SetEditorialTextStyleInput
  >({
    mutationFn: (input) => {
      const identity = editorialTextStyleRequestIdentity(input);
      let idempotencyKey = idempotencyKeys.current.get(identity);
      if (!idempotencyKey) {
        idempotencyKey = crypto.randomUUID();
        idempotencyKeys.current.set(identity, idempotencyKey);
      }
      return setEditorialTextStyle(
        subjectId,
        input.occurrenceId,
        idempotencyKey,
        {
          snapshot_id: input.snapshotId,
          term: input.term,
          occurrence_index: input.occurrenceIndex,
          role: input.role,
        },
      );
    },
    onSuccess: async (_result, input) => {
      idempotencyKeys.current.delete(editorialTextStyleRequestIdentity(input));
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
      ]);
    },
  });
}
