import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  EditorialFigureCatalogItem,
  EditorialProposalRead,
  EditorialWorkspaceBlock,
  EditorialWorkspaceSnapshot,
} from "../../api/editorialWorkspace";
import { FigureInsertionDialog } from "./FigureInsertionDialog";

const SUBJECT_ID = "subject-figure-dialog";
const FIRST_ANCHOR_ID = "paragraph-first";
const SECOND_ANCHOR_ID = "paragraph-second";

function block(
  blockId: string,
  kind: EditorialWorkspaceBlock["kind"],
  text: string | null,
  overrides: Partial<EditorialWorkspaceBlock> = {},
): EditorialWorkspaceBlock {
  return {
    block_id: blockId,
    kind,
    parent_block_id: null,
    position: 0,
    text,
    evidence_refs: [],
    chart: null,
    revision_target: { block_id: blockId, legacy_target_id: null },
    before_hash: "a".repeat(64),
    allowed_operations: [],
    revision_status: "ready",
    ...overrides,
  };
}

function anchorBlock(
  blockId: string,
  position: number,
  text: string,
  overrides: Partial<EditorialWorkspaceBlock> = {},
): EditorialWorkspaceBlock {
  return block(blockId, "paragraph", text, {
    position,
    allowed_operations: ["insert_after", "create_source_figure"],
    ...overrides,
  });
}

function snapshot(
  blocks: EditorialWorkspaceBlock[] = [
    anchorBlock(FIRST_ANCHOR_ID, 1, "Premier paragraphe alpha."),
    anchorBlock(SECOND_ANCHOR_ID, 2, "Deuxième paragraphe bêta."),
  ],
): EditorialWorkspaceSnapshot {
  return {
    subject_id: SUBJECT_ID,
    production_run_id: "run-figure-dialog",
    publication_kind: "article",
    synthesis_artifact_id: "synthesis-figure-dialog",
    synthesis_version: 1,
    synthesis_canonical_sha256: "b".repeat(64),
    enrichment_artifact_id: null,
    enrichment_version: null,
    publication_artifact_id: null,
    publication_version: null,
    pipeline_generation: 1,
    blocks,
    enrichments: [],
    document_outline: [],
    capabilities: {
      can_discuss: false,
      can_preview_revision: false,
      manual_edit: false,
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
    snapshot_id: "snapshot-figure-dialog",
  };
}

function figure(selectable = true): EditorialFigureCatalogItem {
  return {
    figure_id: "figure-catalog-one",
    original_name: "Carte des échanges",
    original_caption: "Légende source par défaut",
    alt_text: "Carte des échanges archivées",
    source: { source_id: "source-one", title: "Rapport source", url: null },
    page: 4,
    section: "Résultats",
    context_before: null,
    context_after: null,
    width: 1200,
    height: 800,
    mime_type: "image/png",
    status: selectable ? "available" : "ineligible",
    selectable,
    exclusion_reason: selectable
      ? null
      : "La licence de cette source interdit la réutilisation de l’image.",
    already_used: false,
  };
}

function jsonResponse(value: unknown): Response {
  return new Response(JSON.stringify(value), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderDialog({
  currentSnapshot = snapshot(),
  currentFigure = figure(),
  preferredBlockId,
  onClose = vi.fn(),
  onRefresh = vi.fn(),
}: {
  currentSnapshot?: EditorialWorkspaceSnapshot;
  currentFigure?: EditorialFigureCatalogItem;
  preferredBlockId?: string | null;
  onClose?: () => void;
  onRefresh?: () => void;
} = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const result = render(
    <QueryClientProvider client={queryClient}>
      <FigureInsertionDialog
        subjectId={SUBJECT_ID}
        snapshot={currentSnapshot}
        figure={currentFigure}
        preferredBlockId={preferredBlockId}
        onClose={onClose}
        onRefresh={onRefresh}
      />
    </QueryClientProvider>,
  );
  return { ...result, onClose, onRefresh };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("FigureInsertionDialog", () => {
  it("lists only ready figure anchors and filters them by paragraph text", async () => {
    const user = userEvent.setup();
    const heading = block("heading-results", "section_heading", "Résultats", {
      position: 0,
    });
    const first = anchorBlock(
      FIRST_ANCHOR_ID,
      1,
      "Le premier paragraphe décrit les échanges observés.",
      { parent_block_id: heading.block_id },
    );
    const missingOperation = block(
      "paragraph-without-figure-operation",
      "paragraph",
      "Paragraphe non autorisé.",
      { position: 2, allowed_operations: ["insert_after"] },
    );
    const notReady = anchorBlock(
      "paragraph-not-ready",
      3,
      "Paragraphe en attente.",
      { revision_status: "proposal_pending" },
    );
    const second = anchorBlock(
      SECOND_ANCHOR_ID,
      4,
      "Le second paragraphe décrit une évolution singulière.",
    );
    renderDialog({
      currentSnapshot: snapshot([
        heading,
        first,
        missingOperation,
        notReady,
        second,
      ]),
    });

    const firstRow = screen.getByRole("button", {
      name: /Résultats Le premier paragraphe décrit les échanges observés/,
    });
    const secondRow = screen.getByRole("button", {
      name: /Résultats Le second paragraphe décrit une évolution singulière/,
    });
    expect(firstRow).toBeVisible();
    expect(secondRow).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /Paragraphe non autorisé/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Paragraphe en attente/ }),
    ).not.toBeInTheDocument();

    await user.type(
      screen.getByRole("searchbox", { name: "Rechercher un paragraphe" }),
      "singulière",
    );
    expect(
      screen.queryByRole("button", { name: /premier paragraphe/ }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /second paragraphe/ }),
    ).toBeVisible();
  });

  it("preselects the preferred anchor and opens the existing panel without a request", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.reject(new Error("Unexpected request before proposal")),
    );
    vi.stubGlobal("fetch", fetchMock);
    const currentSnapshot = snapshot();
    renderDialog({
      currentSnapshot,
      preferredBlockId: SECOND_ANCHOR_ID,
    });

    const preferredRow = screen.getByRole("button", {
      name: /Deuxième paragraphe bêta/,
    });
    expect(preferredRow).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.getByText(
        "L’image sera insérée après le paragraphe choisi et pourra être déplacée plus tard.",
      ),
    ).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();

    await user.click(
      screen.getByRole("button", { name: "Choisir ce paragraphe" }),
    );
    expect(
      screen.getByRole("region", { name: "Intégrer des images sources" }),
    ).toBeVisible();
    expect(
      screen.getByRole("textbox", {
        name: "Légende éditoriale pour Carte des échanges",
      }),
    ).toHaveValue("Légende source par défaut");
    expect(
      screen.getByText("Emplacement · après « Deuxième paragraphe bêta. »"),
    ).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("shows the exact exclusion reason and no insertion action for an unavailable figure", () => {
    renderDialog({ currentFigure: figure(false) });

    expect(screen.getByRole("alert")).toHaveTextContent(
      "La licence de cette source interdit la réutilisation de l’image.",
    );
    expect(
      screen.queryByRole("button", { name: "Choisir ce paragraphe" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Intégrer les images sélectionnées",
      }),
    ).not.toBeInTheDocument();
  });

  it("manages initial focus, traps focus, and closes on Escape", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderDialog({ onClose, preferredBlockId: FIRST_ANCHOR_ID });

    const dialog = screen.getByRole("dialog", {
      name: "Insérer dans le document",
    });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(
      screen.getByRole("searchbox", { name: "Rechercher un paragraphe" }),
    ).toHaveFocus();

    const closeButton = screen.getByRole("button", { name: "Fermer" });
    closeButton.focus();
    await user.tab({ shift: true });
    expect(
      screen.getByRole("button", { name: "Choisir ce paragraphe" }),
    ).toHaveFocus();

    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("shows the empty-state message when there is no eligible anchor", () => {
    renderDialog({
      currentSnapshot: snapshot([
        block("heading-only", "section_heading", "Section seule"),
        block("paragraph-read-only", "paragraph", "Paragraphe verrouillé", {
          allowed_operations: ["insert_after"],
        }),
      ]),
    });

    expect(
      screen.getByText(
        "Aucun paragraphe de ce document n’accepte l’insertion d’image.",
      ),
    ).toBeVisible();
  });

  it("refreshes the workspace after the proposal is accepted", async () => {
    const user = userEvent.setup();
    const selectedFigure = figure();
    const anchor = anchorBlock(FIRST_ANCHOR_ID, 1, "Premier paragraphe alpha.");
    const proposal: EditorialProposalRead = {
      id: "proposal-figure-dialog",
      subject_id: SUBJECT_ID,
      production_run_id: "run-figure-dialog",
      occurrence_id: FIRST_ANCHOR_ID,
      thread_id: null,
      origin: "manual_patch",
      state: "proposed",
      state_version: 1,
      operation: "create_source_figure",
      base_artifact_id: "synthesis-figure-dialog",
      base_artifact_version: 1,
      base_canonical_sha256: "b".repeat(64),
      base_text: null,
      patch_sha256: "c".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "create_source_figure",
        target: { kind: "enrichment_element" },
        target_id: "target-figure-dialog",
        occurrence_id: FIRST_ANCHOR_ID,
        before_hash: "d".repeat(64),
        rationale: "Insertion manuelle de la figure sélectionnée.",
        enrichment_patch: {
          manual_source_figures: [
            {
              figure_id: selectedFigure.figure_id,
              caption: "Légende source par défaut",
              order: 0,
              sha256: "e".repeat(64),
              mime_type: "image/png",
              byte_size: 1024,
              width: 1200,
              height: 800,
              source_document_id: "source-one",
              source_url: "https://source.example/report",
              provenance: "Figure archivée dans le rapport source.",
            },
          ],
        },
      },
      diagnostics: {},
      created_at: "2026-11-27T09:00:00Z",
    };
    let currentState: EditorialProposalRead["state"] = "proposed";
    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request ? input.url : String(input);
      if (url.endsWith("/figure-proposals") && init?.method === "POST") {
        return Promise.resolve(jsonResponse(proposal));
      }
      if (
        url.endsWith("/proposals/proposal-figure-dialog/accept") &&
        init?.method === "POST"
      ) {
        currentState = "accepted";
        return Promise.resolve(
          jsonResponse({
            id: proposal.id,
            state: "accepted",
            state_version: 2,
            artifact_id: "artifact-accepted",
            artifact_version: 2,
            snapshot_id: "snapshot-accepted",
            impact_id: "impact-accepted",
            impact_state: "pending",
          }),
        );
      }
      if (url.endsWith("/proposals/proposal-figure-dialog")) {
        return Promise.resolve(
          jsonResponse({ ...proposal, state: currentState }),
        );
      }
      throw new Error(`Unexpected request ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    const onRefresh = vi.fn();
    renderDialog({
      currentSnapshot: snapshot([anchor]),
      currentFigure: selectedFigure,
      preferredBlockId: FIRST_ANCHOR_ID,
      onRefresh,
    });

    await user.click(
      screen.getByRole("button", { name: "Choisir ce paragraphe" }),
    );
    expect(fetchMock).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", {
        name: "Intégrer les images sélectionnées",
      }),
    );
    await user.click(await screen.findByRole("button", { name: "Accepter" }));

    expect(
      await screen.findByText("La figure a été ajoutée au document."),
    ).toBeVisible();
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Fermer" })).toBeVisible();
  });
});
