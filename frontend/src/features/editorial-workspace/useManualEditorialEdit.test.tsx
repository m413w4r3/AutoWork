import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useManualEditorialEdit } from "./useManualEditorialEdit";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("useManualEditorialEdit evidence identity", () => {
  it("uses a different idempotency key when the evidence selection changes", async () => {
    const idempotencyKeys: string[] = [];
    const requestBodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((_input, init) => {
        idempotencyKeys.push(
          new Headers(init?.headers).get("Idempotency-Key") ?? "",
        );
        const body = init?.body;
        if (typeof body !== "string") {
          throw new Error("Expected JSON request body");
        }
        requestBodies.push(JSON.parse(body));
        return Promise.resolve(
          Response.json({
            id: "proposal-1",
            state: "accepted",
            state_version: 1,
            artifact_id: "artifact-1",
            artifact_version: 2,
            snapshot_id: "snapshot-1",
            impact_id: "impact-1",
            impact_state: "pending",
          }),
        );
      }),
    );

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useManualEditorialEdit("subject-1"), {
      wrapper,
    });
    const commonInput = {
      occurrenceId: "block-1",
      snapshotId: "snapshot-1",
      operation: "rewrite_paragraph" as const,
      text: "Connexion à 203.0.113.8",
    };
    const firstReference = {
      source_document_id: "source-1",
      kind: "fact" as const,
      evidence_key: "a".repeat(64),
    };
    const secondReference = {
      source_document_id: "source-2",
      kind: "fact" as const,
      evidence_key: "b".repeat(64),
    };

    await act(async () => {
      await result.current.mutateAsync({
        ...commonInput,
        evidenceRefs: [firstReference],
      });
      await result.current.mutateAsync({
        ...commonInput,
        evidenceRefs: [secondReference],
      });
    });

    expect(idempotencyKeys).toHaveLength(2);
    expect(idempotencyKeys[0]).not.toBe(idempotencyKeys[1]);
    expect(requestBodies).toEqual([
      {
        snapshot_id: "snapshot-1",
        operation: "rewrite_paragraph",
        text: "Connexion à 203.0.113.8",
        evidence_refs: [firstReference],
      },
      {
        snapshot_id: "snapshot-1",
        operation: "rewrite_paragraph",
        text: "Connexion à 203.0.113.8",
        evidence_refs: [secondReference],
      },
    ]);
    queryClient.clear();
  });

  it("sends the audited override and includes its values and reason in idempotency identity", async () => {
    const idempotencyKeys: string[] = [];
    const requestBodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((_input, init) => {
        idempotencyKeys.push(
          new Headers(init?.headers).get("Idempotency-Key") ?? "",
        );
        if (typeof init?.body !== "string") {
          throw new Error("Expected JSON request body");
        }
        requestBodies.push(JSON.parse(init.body));
        return Promise.resolve(
          Response.json({
            id: "proposal-1",
            state: "accepted",
            state_version: 1,
            artifact_id: "artifact-1",
            artifact_version: 2,
            snapshot_id: "snapshot-1",
            impact_id: "impact-1",
            impact_state: "pending",
          }),
        );
      }),
    );

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useManualEditorialEdit("subject-1"), {
      wrapper,
    });
    const commonInput = {
      occurrenceId: "block-1",
      snapshotId: "snapshot-1",
      operation: "rewrite_paragraph" as const,
      text: "Connexion à 203.0.113.8",
    };
    const firstOverride = {
      reason: "Validation par contrôle indépendant documenté.",
      literals: [{ kind: "ipv4" as const, value: "203.0.113.8" }],
    };
    const secondOverride = {
      reason: "Validation avec un motif différent et vérifiable.",
      literals: [{ kind: "cve" as const, value: "CVE-2026-1234" }],
    };

    await act(async () => {
      await result.current.mutateAsync({
        ...commonInput,
        unsupportedOverride: firstOverride,
      });
      await result.current.mutateAsync({
        ...commonInput,
        unsupportedOverride: secondOverride,
      });
    });

    expect(idempotencyKeys).toHaveLength(2);
    expect(idempotencyKeys[0]).not.toBe(idempotencyKeys[1]);
    expect(requestBodies).toEqual([
      {
        snapshot_id: "snapshot-1",
        operation: "rewrite_paragraph",
        text: "Connexion à 203.0.113.8",
        unsupported_override: firstOverride,
      },
      {
        snapshot_id: "snapshot-1",
        operation: "rewrite_paragraph",
        text: "Connexion à 203.0.113.8",
        unsupported_override: secondOverride,
      },
    ]);
    queryClient.clear();
  });
});
