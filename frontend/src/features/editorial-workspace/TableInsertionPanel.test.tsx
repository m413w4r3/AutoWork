import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type {
  EditorialEvidenceReference,
  EditorialWorkspaceBlock,
  EditorialWorkspaceSnapshot,
} from "../../api/editorialWorkspace";
import { TableInsertionPanel } from "./TableInsertionPanel";

const evidence: EditorialEvidenceReference = {
  source_document_id: "11111111-1111-4111-8111-111111111111",
  kind: "fact",
  evidence_key: "a".repeat(64),
  source_title: "Source synthétique",
  passage: "Un fait vérifiable est rapporté.",
};

const block: EditorialWorkspaceBlock = {
  block_id: "22222222-2222-4222-8222-222222222222",
  kind: "paragraph",
  parent_block_id: null,
  position: 2,
  text: "Passage synthétique de référence.",
  evidence_refs: [evidence],
  table: null,
  chart: null,
  revision_target: {
    block_id: "22222222-2222-4222-8222-222222222222",
    legacy_target_id: null,
  },
  before_hash: "b".repeat(64),
  allowed_operations: ["create_table"],
  revision_status: "ready",
};

const snapshot: EditorialWorkspaceSnapshot = {
  subject_id: "subject-1",
  production_run_id: "run-1",
  publication_kind: "article",
  synthesis_artifact_id: "synthesis-1",
  synthesis_version: 1,
  synthesis_canonical_sha256: "c".repeat(64),
  enrichment_artifact_id: "enrichment-1",
  enrichment_version: 1,
  publication_artifact_id: null,
  publication_version: null,
  pipeline_generation: 1,
  blocks: [block],
  enrichments: [],
  document_outline: [],
  capabilities: {
    can_discuss: true,
    can_preview_revision: false,
    manual_edit: true,
    can_add_enrichment: true,
    can_preview_pdf: false,
    can_regenerate_pdf: false,
  },
  preview_status: "READY",
  impact_status: "none",
  pdf_status: "CURRENT",
  pdf_artifact_id: null,
  pdf_artifact_version: null,
  pdf_artifact_input_hash: null,
  pdf_artifact_canonical_sha256: null,
  pdf_render_id: null,
  pdf_render_identity: null,
  pdf_error_code: null,
  pdf_error_message: null,
  pdf_url: null,
  snapshot_id: "33333333-3333-4333-8333-333333333333",
};

function renderPanel() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TableInsertionPanel
        subjectId="subject-1"
        snapshot={snapshot}
        block={block}
        canCreateTable={true}
        open={true}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

describe("TableInsertionPanel", () => {
  it("requires two data rows before enabling a valid table proposal", () => {
    renderPanel();

    const propose = screen.getByRole("button", { name: "Proposer" });
    expect(screen.getByRole("note")).toHaveTextContent(
      "Un tableau doit contenir au moins 2 lignes de données.",
    );
    expect(propose).toBeDisabled();

    fireEvent.change(
      screen.getByRole("textbox", { name: "Titre du tableau" }),
      {
        target: { value: "Résumé synthétique" },
      },
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "Intitulé de colonne 1" }),
      { target: { value: "Élément" } },
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "Intitulé de colonne 2" }),
      { target: { value: "Valeur" } },
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "Cellule ligne 1, colonne 1" }),
      { target: { value: "Échantillon" } },
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "Cellule ligne 1, colonne 2" }),
      { target: { value: "Confirmé" } },
    );
    fireEvent.click(
      within(screen.getByRole("group", { name: "Preuves ligne 1" })).getByRole(
        "checkbox",
        { name: /Source synthétique/ },
      ),
    );

    expect(propose).toBeDisabled();
    expect(screen.getByRole("note")).toHaveTextContent(
      "Un tableau doit contenir au moins 2 lignes de données.",
    );

    fireEvent.click(screen.getByRole("button", { name: "Ajouter une ligne" }));
    fireEvent.change(
      screen.getByRole("textbox", { name: "Cellule ligne 2, colonne 1" }),
      { target: { value: "Deuxième élément" } },
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "Cellule ligne 2, colonne 2" }),
      { target: { value: "Documenté" } },
    );
    fireEvent.click(
      within(screen.getByRole("group", { name: "Preuves ligne 2" })).getByRole(
        "checkbox",
        { name: /Source synthétique/ },
      ),
    );

    expect(screen.queryByRole("note")).not.toBeInTheDocument();
    expect(propose).toBeEnabled();
  });
});
