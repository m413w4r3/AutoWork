import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { JsonObject } from "../api/types";
import {
  createTestQueryClient,
  errorResponse,
  installFetch,
  jsonResponse,
  wrapperFor,
} from "../api/testSupport";
import { DeclaredResultContent } from "./DeclaredResultContent";
import { INVESTIGATION_ID } from "./testFixtures";

const REVISION_ID = "rev-0123456789abcdef0123456789abcdef";
const REVISION_SHA256 = "c".repeat(64);

afterEach(() => {
  vi.unstubAllGlobals();
});

function renderResultRefs(
  resultRefs: readonly JsonObject[],
  files: readonly object[],
  contentSha256 = REVISION_SHA256,
) {
  installFetch(({ url }) => {
    if (url.includes("/workspace/files/content"))
      return jsonResponse({
        investigation_id: INVESTIGATION_ID,
        workspace_id: "workspace-1",
        path: "results/result.md",
        revision_id: REVISION_ID,
        sha256: contentSha256,
        size: 15,
        metadata_only: false,
        text: "Contenu vérifiable",
        content_base64: null,
      });
    if (url.includes("/workspace/files"))
      return jsonResponse({
        investigation_id: INVESTIGATION_ID,
        workspace_id: "workspace-1",
        workspace_available: true,
        files,
        next_page_token: null,
      });
    if (url.endsWith("/workspace/sync")) return jsonResponse({});
    return errorResponse(500, "unexpected_request");
  });

  return render(
    <DeclaredResultContent
      investigationId={INVESTIGATION_ID}
      resultRefs={resultRefs}
    />,
    { wrapper: wrapperFor(createTestQueryClient()) },
  );
}

function workspaceFile(revisionId = REVISION_ID, sha256 = REVISION_SHA256) {
  return {
    path: "results/result.md",
    revision_id: revisionId,
    sha256,
    size: 15,
    mode: "100644",
    policy_class: "agent_owned",
    origin: "agent",
    import_status: "applied",
    task_id: "task-1",
    observed_at: "2026-11-22T11:00:00Z",
    conflict: false,
    history: [],
  };
}

describe("DeclaredResultContent", () => {
  it("renders a reference declared with revision_id", async () => {
    renderResultRefs(
      [
        {
          kind: "file",
          revision_id: REVISION_ID,
          path: "results/result.md",
          sha256: REVISION_SHA256,
        },
      ],
      [workspaceFile()],
    );

    expect(await screen.findByText("Contenu vérifiable")).toBeInTheDocument();
    expect(screen.getAllByText(REVISION_SHA256)).toHaveLength(2);
  });

  it("shows a visible warning when the declared SHA-256 differs", async () => {
    renderResultRefs(
      [
        {
          kind: "file",
          revision_id: REVISION_ID,
          sha256: "d".repeat(64),
        },
      ],
      [workspaceFile()],
    );

    expect(
      await screen.findByText(/empreinte différente/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("Contenu vérifiable")).toBeNull();
  });

  it("keeps the existing pending-sync message for an unknown revision", async () => {
    renderResultRefs([{ kind: "file", revision_id: REVISION_ID }], []);

    expect(
      await screen.findByText(/Résultat soumis mais pas encore synchronisé\./),
    ).toBeInTheDocument();
  });

  it("labels a file reference without a revision", () => {
    renderResultRefs([{ kind: "file", path: "results/result.md" }], []);

    expect(screen.getByText(/référence sans révision/i)).toBeInTheDocument();
  });

  it("shows non-file references as raw labels and marks them non rendered", () => {
    renderResultRefs([{ kind: "url", url: "https://example.test/report" }], []);

    expect(screen.getByText(/url.*non rendu/i)).toBeInTheDocument();
    expect(
      screen.getByText('{"kind":"url","url":"https://example.test/report"}'),
    ).toBeInTheDocument();
  });
});
