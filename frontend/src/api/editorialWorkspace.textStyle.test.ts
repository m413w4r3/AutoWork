import { afterEach, describe, expect, it, vi } from "vitest";

import {
  EditorialTextStyleApiError,
  setEditorialTextStyle,
} from "./editorialWorkspace";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("setEditorialTextStyle", () => {
  it.each([
    ["apply", "tool"],
    ["change", "actor"],
    ["remove", null],
  ] as const)("posts the %s style request", async (_action, role) => {
    const fetchStub = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ id: "proposal-1" })),
    );
    vi.stubGlobal("fetch", fetchStub);

    await setEditorialTextStyle("subject/1", "block 1", "key-1", {
      snapshot_id: "snapshot-1",
      term: "ThreatFox",
      occurrence_index: 1,
      role,
    });

    const requestCall = fetchStub.mock.calls[0];
    expect(requestCall?.[0]).toBe(
      "/api/subjects/subject%2F1/editor/blocks/block%201/text-style",
    );
    const init = requestCall?.[1];
    expect(init?.method).toBe("POST");
    expect(new Headers(init?.headers).get("Idempotency-Key")).toBe("key-1");
    expect(init?.body).toBe(
      JSON.stringify({
        snapshot_id: "snapshot-1",
        term: "ThreatFox",
        occurrence_index: 1,
        role,
      }),
    );
    expect(init?.cache).toBe("no-store");
  });

  it("returns a typed error and preserves the server's French message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "editorial_text_style_snapshot_stale",
                message: "Le snapshot a changé.",
              },
            },
            { status: 409 },
          ),
        ),
      ),
    );

    const request = setEditorialTextStyle("subject-1", "block-1", "key-1", {
      snapshot_id: "snapshot-1",
      term: "ThreatFox",
      occurrence_index: 0,
      role: "actor",
    });
    await expect(request).rejects.toMatchObject({
      message: "Le snapshot a changé.",
      code: "editorial_text_style_snapshot_stale",
      styleErrorCode: "editorial_text_style_snapshot_stale",
      status: 409,
    });
    await expect(request).rejects.toBeInstanceOf(EditorialTextStyleApiError);
  });

  it("uses a French fallback when the server omits its message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            { detail: { code: "editorial_text_style_term_missing" } },
            { status: 422 },
          ),
        ),
      ),
    );

    await expect(
      setEditorialTextStyle("subject-1", "block-1", "key-1", {
        snapshot_id: "snapshot-1",
        term: "Absent",
        occurrence_index: 0,
        role: "actor",
      }),
    ).rejects.toMatchObject({
      message: "Saisissez un terme présent dans le texte du bloc.",
      styleErrorCode: "editorial_text_style_term_missing",
    });
  });
});
