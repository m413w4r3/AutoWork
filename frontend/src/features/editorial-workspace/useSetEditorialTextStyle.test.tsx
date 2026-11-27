import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";
import {
  editorialTextStyleRequestIdentity,
  useSetEditorialTextStyle,
} from "./useSetEditorialTextStyle";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useSetEditorialTextStyle", () => {
  it("keeps retry keys stable, varies them by request tuple, and invalidates views", async () => {
    const input = {
      occurrenceId: "block-1",
      snapshotId: "snapshot-1",
      term: "ThreatFox",
      occurrenceIndex: 1,
      role: "tool" as const,
    };
    expect(editorialTextStyleRequestIdentity(input)).not.toBe(
      editorialTextStyleRequestIdentity({ ...input, role: null }),
    );
    expect(editorialTextStyleRequestIdentity(input)).not.toBe(
      editorialTextStyleRequestIdentity({ ...input, occurrenceIndex: 0 }),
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
        requestBodies.push(
          typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
        );
        attempt += 1;
        return Promise.resolve(
          attempt === 1
            ? Response.json(
                {
                  detail: {
                    code: "editorial_text_style_snapshot_stale",
                    message: "Le document a changé.",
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
    const { result } = renderHook(() => useSetEditorialTextStyle("subject-1"), {
      wrapper,
    });

    await act(async () => {
      await expect(result.current.mutateAsync(input)).rejects.toMatchObject({
        styleErrorCode: "editorial_text_style_snapshot_stale",
      });
      await result.current.mutateAsync(input);
      await result.current.mutateAsync(input);
    });

    expect(requestKeys).toHaveLength(3);
    expect(requestKeys[0]).toBe(requestKeys[1]);
    expect(requestKeys[2]).not.toBe(requestKeys[1]);
    expect(requestBodies[1]).toEqual({
      snapshot_id: "snapshot-1",
      term: "ThreatFox",
      occurrence_index: 1,
      role: "tool",
    });
    for (const queryKey of queryKeys) {
      expect(queryClient.getQueryState(queryKey)?.isInvalidated).toBe(true);
    }
    queryClient.clear();
  });
});
