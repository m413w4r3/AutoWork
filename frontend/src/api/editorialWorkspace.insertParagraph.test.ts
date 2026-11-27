import { afterEach, describe, expect, it, vi } from "vitest";

import { insertEditorialParagraph } from "./editorialWorkspace";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("insertEditorialParagraph", () => {
  it("posts the snapshot, position, text, evidence, and idempotency key", async () => {
    const fetchStub = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ id: "proposal-1" })),
    );
    vi.stubGlobal("fetch", fetchStub);
    const evidenceReference = {
      source_document_id: "source-1",
      kind: "fact" as const,
      evidence_key: "a".repeat(64),
    };

    await insertEditorialParagraph("subject/1", "block 1", "key-1", {
      snapshot_id: "snapshot-1",
      position: "after",
      text: "Un paragraphe étayé.",
      evidence_refs: [evidenceReference],
    });

    const requestCall = fetchStub.mock.calls[0];
    expect(requestCall?.[0]).toBe(
      "/api/subjects/subject%2F1/editor/blocks/block%201/insert-paragraph",
    );
    const init = requestCall?.[1];
    expect(init?.method).toBe("POST");
    expect(new Headers(init?.headers).get("Content-Type")).toBe(
      "application/json",
    );
    expect(new Headers(init?.headers).get("Idempotency-Key")).toBe("key-1");
    expect(init?.body).toBe(
      JSON.stringify({
        snapshot_id: "snapshot-1",
        position: "after",
        text: "Un paragraphe étayé.",
        evidence_refs: [evidenceReference],
      }),
    );
    expect(init?.cache).toBe("no-store");
  });

  it("preserves the French server refusal and parses unsupported values", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_new_fact_unadmitted",
                message: "Valeur non admise : 203.0.113.8",
                details: {
                  unsupported_literals: [
                    {
                      kind: "ipv4",
                      value: "203.0.113.8",
                      start: 0,
                      end: 12,
                    },
                  ],
                },
              },
            },
            { status: 422 },
          ),
        ),
      ),
    );

    await expect(
      insertEditorialParagraph("subject-1", "block-1", "key-1", {
        snapshot_id: "snapshot-1",
        position: "after",
        text: "203.0.113.8",
        evidence_refs: [],
      }),
    ).rejects.toMatchObject({
      message: "Valeur non admise : 203.0.113.8",
      code: "manual_edit_new_fact_unadmitted",
      unsupported_literals: [
        {
          kind: "ipv4",
          value: "203.0.113.8",
          start: 0,
          end: 12,
        },
      ],
    });

    const fetchMock = vi.mocked(fetch);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("parses typed terms and structure details and ignores malformed values", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_terms_not_evidenced",
                message: "Éléments non étayés.",
                details: {
                  unsupported_terms: [
                    "Cobalt Strike",
                    "x".repeat(121),
                    "bad\nterm",
                  ],
                },
              },
            },
            { status: 422 },
          ),
        ),
      ),
    );

    await expect(
      insertEditorialParagraph("subject-1", "block-1", "key-1", {
        snapshot_id: "snapshot-1",
        position: "after",
        text: "Cobalt Strike.",
        evidence_refs: [],
      }),
    ).rejects.toMatchObject({
      code: "manual_edit_terms_not_evidenced",
      unsupported_terms: ["Cobalt Strike"],
    });

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_structure_forbidden",
                message: "Structure fixe.",
                details: {
                  structure_reason: "overview_field_count_invalid",
                  structure_label: "invalid label",
                },
              },
            },
            { status: 422 },
          ),
        ),
      ),
    );

    await expect(
      insertEditorialParagraph("subject-1", "block-1", "key-1", {
        snapshot_id: "snapshot-1",
        position: "after",
        text: "Une phrase.",
        evidence_refs: [],
      }),
    ).rejects.toMatchObject({ structure_details: null });
  });
});
