import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";
import {
  deleteEditorialParagraphRequestIdentity,
  useDeleteEditorialParagraph,
} from "./useDeleteEditorialParagraph";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useDeleteEditorialParagraph", () => {
  it("reuses the key for a snapshot and occurrence retry and invalidates affected views", async () => {
    const input = {
      occurrenceId: "block-1",
      snapshotId: "snapshot-1",
    };
    expect(deleteEditorialParagraphRequestIdentity(input)).toBe(
      deleteEditorialParagraphRequestIdentity({ ...input }),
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
                    message: "Le document a changé. Rechargez l’atelier.",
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
    ];
    for (const queryKey of queryKeys) {
      queryClient.setQueryData(queryKey, { cached: true });
    }
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => useDeleteEditorialParagraph("subject-1"),
      { wrapper },
    );

    await act(async () => {
      await expect(result.current.mutateAsync(input)).rejects.toMatchObject({
        code: "manual_edit_stale",
      });
      await result.current.mutateAsync(input);
    });

    expect(requestKeys).toHaveLength(2);
    expect(requestKeys[0]).toBe(requestKeys[1]);
    expect(requestBodies).toEqual([
      { snapshot_id: "snapshot-1" },
      { snapshot_id: "snapshot-1" },
    ]);
    for (const queryKey of queryKeys) {
      expect(queryClient.getQueryState(queryKey)?.isInvalidated).toBe(true);
    }
    queryClient.clear();
  });
});
