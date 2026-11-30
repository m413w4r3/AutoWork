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

  it("explains a compensated handoff failure and keeps the size bound", () => {
    const message = describeTaskError(
      apiError("transfer_handoff_failed", 409, {
        cause_code: "transfer_handoff_too_large",
        compensation: "applied",
        label: "observations",
        count: "513",
        limit: "512",
      }),
    );

    expect(message).toContain(
      "La passation est trop volumineuse (513 sur 512 références de preuves)",
    );
    expect(message).toContain(
      "l’attribution a été annulée et la tâche est revenue à son état précédent",
    );
  });

  it("tells the human to release a task whose compensation failed", () => {
    const message = describeTaskError(
      apiError("transfer_handoff_failed", 409, {
        cause_code: "transfer_conflict",
        compensation: "failed",
      }),
    );

    expect(message).toContain("Cause : transfer_conflict.");
    expect(message).toContain("Utilisez « Libérer la tâche »");
  });
});
