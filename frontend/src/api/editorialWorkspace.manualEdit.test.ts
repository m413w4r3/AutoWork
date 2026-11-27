import { afterEach, describe, expect, it, vi } from "vitest";

import {
  EditorialManualEditApiError,
  isEditorialManualOverrideErrorCode,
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
  it("sends selected evidence references with the manual edit request", async () => {
    const fetchStub = vi.fn<typeof fetch>(() =>
      Promise.resolve(Response.json({ accepted: true }, { status: 200 })),
    );
    vi.stubGlobal("fetch", fetchStub);
    const evidenceReference = {
      source_document_id: "source-1",
      kind: "fact" as const,
      evidence_key: "a".repeat(64),
    };

    await saveManualEditorialEdit("subject-1", "block-1", "key-1", {
      ...request,
      evidence_refs: [evidenceReference],
    });

    const init = fetchStub.mock.calls[0]?.[1];
    const body = init?.body;
    expect(typeof body).toBe("string");
    if (typeof body !== "string") throw new Error("Expected JSON request body");
    expect(JSON.parse(body)).toEqual({
      ...request,
      evidence_refs: [evidenceReference],
    });
  });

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

  it("parses latest override-mismatch literals without refusal offsets", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_override_mismatch",
                message: "Les valeurs non étayées ont changé.",
                details: {
                  unsupported_literals: [
                    { kind: "domain", value: "new.example.invalid" },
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
    expect(isEditorialManualOverrideErrorCode(caught.code)).toBe(true);
    expect(caught.code).toBe("manual_edit_override_mismatch");
    expect(caught.unsupported_literals).toEqual([
      {
        kind: "domain",
        value: "new.example.invalid",
        start: null,
        end: null,
      },
    ]);
  });

  it("validates bounded unsupported terms and structure details", async () => {
    const validTerms = ["Cobalt Strike", "Cobalt Strike"];
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_terms_not_evidenced",
                message: "server copy",
                details: {
                  unsupported_terms: [
                    ...validTerms,
                    "x".repeat(121),
                    "PRIVATE excerpt\nignored",
                    { value: "malformed" },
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
    expect(caught.code).toBe("manual_edit_terms_not_evidenced");
    expect(caught.unsupported_terms).toEqual(["Cobalt Strike"]);
    expect(caught.message).toContain("éléments (noms, entités ou relations)");

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_structure_forbidden",
                message: "server copy",
                details: {
                  structure_reason: "overview_field_count_invalid",
                  structure_label: "Nombre de champs invalide",
                },
              },
            },
            { status: 422 },
          ),
        ),
      ),
    );

    let structureCaught: unknown;
    try {
      await saveManualEditorialEdit("subject-1", "block-1", "key-1", request);
    } catch (error) {
      structureCaught = error;
    }
    expect(structureCaught).toBeInstanceOf(EditorialManualEditApiError);
    if (!(structureCaught instanceof EditorialManualEditApiError)) {
      throw new Error("Expected a manual-edit API error");
    }
    expect(structureCaught.structure_details).toEqual({
      structure_reason: "overview_field_count_invalid",
      structure_label: "Nombre de champs invalide",
    });
  });

  it("ignores malformed structure refusal details", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "manual_edit_structure_forbidden",
                details: {
                  structure_reason: "bad\nreason",
                  structure_label: "untrusted label",
                },
              },
            },
            { status: 422 },
          ),
        ),
      ),
    );

    await expect(
      saveManualEditorialEdit("subject-1", "block-1", "key-1", request),
    ).rejects.toMatchObject({ structure_details: null });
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
      {
        code: "manual_edit_evidence_not_admitted",
        message:
          "La preuve sélectionnée n’est pas admise pour ce sujet. Choisissez une preuve admise, puis réessayez.",
      },
    ];

    for (const item of cases) {
      vi.stubGlobal(
        "fetch",
        vi.fn<typeof fetch>(() =>
          Promise.resolve(
            Response.json(
              {
                detail: {
                  code: item.code,
                  message:
                    item.code === "manual_edit_evidence_not_admitted"
                      ? item.message
                      : "ignored",
                },
              },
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
