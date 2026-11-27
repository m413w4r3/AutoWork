import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";

import {
  saveManualEditorialEdit,
  type EditorialEvidenceReference,
  type EditorialManualEditOperation,
  type EditorialManualUnsupportedOverride,
} from "../../api/editorialWorkspace";
import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";

export interface ManualEditorialEditInput {
  occurrenceId: string;
  snapshotId: string;
  operation: EditorialManualEditOperation;
  text: string;
  evidenceRefs?: EditorialEvidenceReference[];
  unsupportedOverride?: EditorialManualUnsupportedOverride;
}

function sortedEvidenceRefs(
  references: readonly EditorialEvidenceReference[] | undefined,
): EditorialEvidenceReference[] {
  return [...(references ?? [])].sort((left, right) => {
    const leftIdentity = `${left.source_document_id}:${left.kind}:${left.evidence_key}`;
    const rightIdentity = `${right.source_document_id}:${right.kind}:${right.evidence_key}`;
    if (leftIdentity < rightIdentity) return -1;
    if (leftIdentity > rightIdentity) return 1;
    return 0;
  });
}

export function useManualEditorialEdit(subjectId: string) {
  const queryClient = useQueryClient();
  const idempotencyKeys = useRef(new Map<string, string>());
  const requestIdentity = (input: ManualEditorialEditInput) =>
    JSON.stringify([
      input.occurrenceId,
      input.snapshotId,
      input.operation,
      input.text,
      sortedEvidenceRefs(input.evidenceRefs).map((reference) => [
        reference.source_document_id,
        reference.kind,
        reference.evidence_key,
      ]),
      input.unsupportedOverride
        ? [
            input.unsupportedOverride.reason,
            input.unsupportedOverride.literals.map((literal) => [
              literal.kind,
              literal.value,
            ]),
          ]
        : null,
    ]);

  const idempotencyKeyFor = (input: ManualEditorialEditInput) => {
    const identity = requestIdentity(input);
    let key = idempotencyKeys.current.get(identity);
    if (!key) {
      key = crypto.randomUUID();
      idempotencyKeys.current.set(identity, key);
    }
    return key;
  };

  return useMutation({
    mutationFn: (input: ManualEditorialEditInput) =>
      saveManualEditorialEdit(
        subjectId,
        input.occurrenceId,
        idempotencyKeyFor(input),
        {
          snapshot_id: input.snapshotId,
          operation: input.operation,
          text: input.text,
          ...(input.evidenceRefs === undefined
            ? {}
            : { evidence_refs: sortedEvidenceRefs(input.evidenceRefs) }),
          ...(input.unsupportedOverride === undefined
            ? {}
            : { unsupported_override: input.unsupportedOverride }),
        },
      ),
    onSuccess: async (_result, input) => {
      idempotencyKeys.current.delete(requestIdentity(input));
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: editorialWorkspaceQueryKeys.snapshot(subjectId),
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
