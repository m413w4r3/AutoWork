import { describe, expect, it } from "vitest";

import { WorkshopApiError } from "../api/client";
import { describeTaskError } from "./errors";

function apiError(
  code: string,
  status = 409,
  details: Record<string, unknown> | null = null,
): WorkshopApiError {
  return new WorkshopApiError(code, status, code, details);
}

describe("describeTaskError", () => {
  it("explains an oversized handoff with the measured bound", () => {
    const message = describeTaskError(
      apiError("transfer_handoff_too_large", 409, {
        label: "observations",
        count: "900",
        limit: "512",
      }),
    );

    expect(message).toBe(
      "La passation est trop volumineuse (900 sur 512 références de preuves) : réduisez la sélection de preuves ou de fichiers de la tâche, puis réessayez.",
    );
  });

  it("keeps the oversized handoff message actionable without details", () => {
    const message = describeTaskError(
      apiError("transfer_handoff_too_large", 409),
    );

    expect(message).toBe(
      "La passation est trop volumineuse : réduisez la sélection de preuves ou de fichiers de la tâche, puis réessayez.",
    );
  });

  it("keeps an unknown server code verbatim", () => {
    expect(describeTaskError(apiError("unmapped_code", 418))).toBe(
      "unmapped_code (HTTP 418)",
    );
  });
});
