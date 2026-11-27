import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { EditorialEvidenceReference } from "../../api/editorialWorkspace";
import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";
import {
  insertEditorialParagraphRequestIdentity,
  useInsertEditorialParagraph,
} from "./useInsertEditorialParagraph";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useInsertEditorialParagraph", () => {
  it("keeps the key stable for a sorted request identity and invalidates related views", async () => {
    const firstReference: EditorialEvidenceReference = {
      source_document_id: "source-1",
      kind: "fact",
      evidence_key: "a".repeat(64),
    };
    const secondReference: EditorialEvidenceReference = {
      source_document_id: "source-2",
      kind: "event",
      evidence_key: "b".repeat(64),
    };
    const input = {
      occurrenceId: "block-1",
      snapshotId: "snapshot-1",
      position: "after" as const,
      text: "Paragraphe étayé.",
      evidenceRefs: [firstReference, secondReference],
    };
    expect(insertEditorialParagraphRequestIdentity(input)).toBe(
      insertEditorialParagraphRequestIdentity({
        ...input,
        evidenceRefs: [secondReference, firstReference],
      }),
    );

    const requestKeys: string[] = [];
    const requestBodies: unknown[] = [];
    let attempt = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((_url, init) => {
        requestKeys.push(
          new Headers(init?.headers).get("Idempotency-Key") ?? "",
        );
        if (typeof init?.body !== "string") {
          throw new Error("Expected JSON request body");
        }
        requestBodies.push(JSON.parse(init.body));
        attempt += 1;
        return Promise.resolve(
          attempt === 1
            ? Response.json(
                {
                  detail: {
                    code: "manual_edit_stale",
                    message: "Le document a changé. Actualisez l’atelier.",
                  },
                },
                { status: 409 },
              )
            : Response.json({
                id: "proposal-1",
                state: "accepted",
                state_version: 1,
                artifact_id: "artifact-1",
                artifact_version: 2,
                snapshot_id: "snapshot-2",
                impact_id: "impact-1",
                impact_state: "pending",
              }),
        );
      }),
    );

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const queryKeys = [
      editorialWorkspaceQueryKeys.snapshot("subject-1"),
      editorialWorkspaceQueryKeys.history("subject-1"),
      editorialWorkspaceQueryKeys.pdfStatus("subject-1", "snapshot-1"),
      editorialWorkspaceQueryKeys.compositionStatus("subject-1", "snapshot-1"),
      editorialWorkspaceQueryKeys.threadsForOccurrence("subject-1", "block-1"),
      editorialWorkspaceQueryKeys.proposalsForOccurrence(
        "subject-1",
        "block-1",
      ),
      editorialWorkspaceQueryKeys.serverDraft("subject-1", "block-1"),
    ];
    for (const queryKey of queryKeys) {
      queryClient.setQueryData(queryKey, { cached: true });
    }
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useInsertEditorialParagraph("subject-1"),
      { wrapper },
    );

    await act(async () => {
      await expect(result.current.mutateAsync(input)).rejects.toMatchObject({
        code: "manual_edit_stale",
      });
      await result.current.mutateAsync({
        ...input,
        evidenceRefs: [secondReference, firstReference],
      });
    });

    expect(requestKeys).toHaveLength(2);
    expect(requestKeys[0]).toBe(requestKeys[1]);
    expect(requestBodies[1]).toEqual({
      snapshot_id: "snapshot-1",
      position: "after",
      text: "Paragraphe étayé.",
      evidence_refs: [firstReference, secondReference],
    });
    for (const queryKey of queryKeys) {
      expect(queryClient.getQueryState(queryKey)?.isInvalidated).toBe(true);
    }
    queryClient.clear();
  });
});
