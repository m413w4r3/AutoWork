import { afterEach, describe, expect, it, vi } from "vitest";

import {
  EditorialManualEditApiError,
  saveManualEditorialEdit,
} from "./editorialWorkspace";

const request = {
  snapshot_id: "snapshot-1",
  operation: "rewrite_paragraph" as const,
  text: "Connexion à 203.0.113.8",
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("saveManualEditorialEdit refusal details", () => {
  it("exposes only validated unsupported literals on the thrown error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_new_fact_unadmitted",
                message: "Refus synthétique",
                details: {
                  unsupported_literals: [
                    {
                      kind: "ipv4",
                      value: "203.0.113.8",
                      start: 14,
                      end: 25,
                    },
                    {
                      kind: "domain",
                      value: "example.invalid",
                      start: null,
                      end: null,
                    },
                    { kind: "unknown", value: "bad", start: 0, end: 3 },
                    {
                      kind: "url",
                      value: "https://bad.invalid",
                      start: -1,
                      end: 8,
                    },
                    { kind: "cve", value: "CVE-2026-1234", start: 12, end: 8 },
                    { kind: "hash", value: "abc", start: 0 },
                    null,
                  ],
                },
              },
            },
            { status: 422 },
          ),
        ),
      ),
    );

    let caught: unknown;
    try {
      await saveManualEditorialEdit("subject-1", "block-1", "key-1", request);
    } catch (error) {
      caught = error;
    }

    expect(caught).toBeInstanceOf(EditorialManualEditApiError);
    if (!(caught instanceof EditorialManualEditApiError)) {
      throw new Error("Expected a manual-edit API error");
    }
    expect(caught.unsupported_literals).toEqual([
      {
        kind: "ipv4",
        value: "203.0.113.8",
        start: 14,
        end: 25,
      },
      {
        kind: "domain",
        value: "example.invalid",
        start: null,
        end: null,
      },
    ]);
    expect(caught.message).toBe(
      "Cette nouvelle valeur technique n'est pas étayée par les preuves disponibles. Modifiez le passage ou ajoutez une source autorisée.",
    );
  });

  it("uses neutral and text-specific copy for manual text edit errors", async () => {
    const cases = [
      {
        code: "manual_edit_request_too_large",
        message: "La requête de modification dépasse la taille autorisée.",
      },
      {
        code: "proposal_operation_unsupported",
        message:
          "Cette opération n’est pas prise en charge pour la modification de ce texte.",
      },
    ];

    for (const item of cases) {
      vi.stubGlobal(
        "fetch",
        vi.fn<typeof fetch>(() =>
          Promise.resolve(
            Response.json(
              { detail: { code: item.code, message: "ignored" } },
              { status: 422 },
            ),
          ),
        ),
      );
      await expect(
        saveManualEditorialEdit("subject-1", "block-1", "key-1", request),
      ).rejects.toMatchObject({ message: item.message });
    }
  });
});
