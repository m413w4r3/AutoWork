import { afterEach, describe, expect, it, vi } from "vitest";

import { deleteEditorialParagraph } from "./editorialWorkspace";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("deleteEditorialParagraph", () => {
  it("posts only the snapshot and includes the idempotency key", async () => {
    const fetchStub = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ id: "proposal-1" })),
    );
    vi.stubGlobal("fetch", fetchStub);

    await deleteEditorialParagraph("subject/1", "block 1", "key-1", {
      snapshot_id: "snapshot-1",
    });

    const requestCall = fetchStub.mock.calls[0];
    expect(requestCall?.[0]).toBe(
      "/api/subjects/subject%2F1/editor/blocks/block%201/delete-paragraph",
    );
    const init = requestCall?.[1];
    expect(init?.method).toBe("POST");
    expect(new Headers(init?.headers).get("Content-Type")).toBe(
      "application/json",
    );
    expect(new Headers(init?.headers).get("Idempotency-Key")).toBe("key-1");
    expect(init?.body).toBe(JSON.stringify({ snapshot_id: "snapshot-1" }));
    expect(init?.cache).toBe("no-store");
  });

  it("preserves the server's French article-structure refusal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_structure_forbidden",
                message:
                  "Cette section a une structure fixe : le champ obligatoire reste présent.",
                details: {
                  structure_reason: "overview_field_missing:victimologie",
                  structure_label: "Champ obligatoire absent : Victimologie",
                },
              },
            },
            { status: 422 },
          ),
        ),
      ),
    );

    await expect(
      deleteEditorialParagraph("subject-1", "block-1", "key-1", {
        snapshot_id: "snapshot-1",
      }),
    ).rejects.toMatchObject({
      message:
        "Cette section a une structure fixe : le champ obligatoire reste présent.",
      code: "manual_edit_structure_forbidden",
      status: 422,
    });
  });
});
