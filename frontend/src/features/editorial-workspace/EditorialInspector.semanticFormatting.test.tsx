import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  EditorialSemanticSpan,
  EditorialWorkspaceBlock,
  EditorialWorkspaceSnapshot,
} from "../../api/editorialWorkspace";
import { EditorialInspector } from "./EditorialInspector";

afterEach(() => {
  vi.unstubAllGlobals();
  window.getSelection()?.removeAllRanges();
});

vi.mock("./EditorialConversation", () => ({
  EditorialConversation: () => <div>Discussion</div>,
}));

function block(
  text: string,
  semanticSpans: EditorialSemanticSpan[] | null,
): EditorialWorkspaceBlock {
  return {
    block_id: "semantic-inspector-block",
    kind: "paragraph",
    parent_block_id: null,
    position: 0,
    text,
    semantic_spans: semanticSpans,
    evidence_refs: [],
    chart: null,
    revision_target: {
      block_id: "semantic-inspector-block",
      legacy_target_id: null,
    },
    before_hash: "a".repeat(64),
    allowed_operations: [],
    revision_status: "ready",
  };
}

function snapshot(
  selectedBlock: EditorialWorkspaceBlock,
): EditorialWorkspaceSnapshot {
  return {
    subject_id: "subject-inspector-semantic",
    production_run_id: "run-inspector-semantic",
    publication_kind: "article",
    synthesis_artifact_id: "synthesis-inspector-semantic",
    synthesis_version: 1,
    synthesis_canonical_sha256: "a".repeat(64),
    enrichment_artifact_id: null,
    enrichment_version: null,
    publication_artifact_id: null,
    publication_version: null,
    pipeline_generation: 1,
    blocks: [selectedBlock],
    enrichments: [],
    document_outline: [],
    capabilities: {
      can_discuss: true,
      can_preview_revision: false,
      manual_edit: true,
      can_add_enrichment: false,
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
    snapshot_id: "snapshot-inspector-semantic",
  };
}

function renderInspector(selectedBlock: EditorialWorkspaceBlock) {
  const workspaceSnapshot = snapshot(selectedBlock);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <EditorialInspector
        subjectId={workspaceSnapshot.subject_id}
        snapshot={workspaceSnapshot}
        block={selectedBlock}
        sectionTitle="Document"
        readOnly={false}
        isEditing={false}
        localDraftText=""
        activeTab="discussion"
        onLocalDraftChange={() => undefined}
        onOpenFigureGallery={() => undefined}
        onStartEditing={() => undefined}
        onRefresh={() => undefined}
        onBackToDocument={() => undefined}
        onChangeTarget={() => undefined}
        onTabChange={() => undefined}
        onOpenHistoryThread={() => undefined}
      />
    </QueryClientProvider>,
  );
}

describe("EditorialInspector semantic formatting context", () => {
  it("lists distinct styled terms with their French role labels", () => {
    const text = "ThreatFox uses AgentX at /tmp/x. ThreatFox";
    const selectedBlock = block(text, [
      { role: "actor", text: "ThreatFox" },
      { role: "text", text: " uses " },
      { role: "tool", text: "AgentX" },
      { role: "text", text: " at " },
      { role: "path", text: "/tmp/x" },
      { role: "text", text: ". " },
      { role: "actor", text: "ThreatFox" },
      { role: "future_role", text: "" },
    ]);
    renderInspector(selectedBlock);

    const section = screen.getByRole("region", {
      name: "Mise en forme de ce bloc",
    });
    const terms = within(section).getAllByRole("listitem");
    expect(terms).toHaveLength(4);
    expect(section).toHaveTextContent("ThreatFox");
    expect(section).toHaveTextContent("Occurrence 1 sur 2");
    expect(section).toHaveTextContent("Occurrence 2 sur 2");
    expect(section).toHaveTextContent("Acteur — italique");
    expect(section).toHaveTextContent("Outil — gras");
    expect(section).toHaveTextContent("Chemin — monospace surligné");
    expect(section).toHaveTextContent(
      "La mise en forme est une présentation, pas une preuve. Une correction est enregistrée dans l’historique et s’applique au PDF après régénération.",
    );
  });

  it("explains when semantic spans are unavailable", () => {
    renderInspector(block("Texte sans marques.", null));

    const section = screen.getByRole("region", {
      name: "Mise en forme de ce bloc",
    });
    expect(section).toHaveTextContent(
      "Mise en forme indisponible pour ce bloc.",
    );
    expect(within(section).queryByRole("list")).toBeNull();
  });

  it("shows forced terms and locks reserved roles", () => {
    renderInspector(
      block("ThreatFox source IOC proof literal", [
        { role: "actor", text: "ThreatFox", forced: true },
        { role: "text", text: " " },
        { role: "source", text: "source" },
        { role: "text", text: " " },
        { role: "ioc", text: "IOC" },
        { role: "text", text: " " },
        { role: "proof", text: "proof" },
        { role: "text", text: " " },
        { role: "technical_literal", text: "literal" },
      ]),
    );

    const section = screen.getByRole("region", {
      name: "Mise en forme de ce bloc",
    });
    expect(within(section).getByText("corrigé")).toBeInTheDocument();
    expect(
      within(section).getAllByText("Style réservé : calculé automatiquement"),
    ).toHaveLength(4);
    expect(
      within(section).queryByRole("combobox", { name: "Style pour IOC" }),
    ).toBeNull();
  });

  it("prefills the add-style form from a selection inside the selected block", async () => {
    const text = "ThreatFox menace ThreatFox";
    renderInspector(
      block(text, [
        { role: "actor", text: "ThreatFox" },
        { role: "text", text: " menace ThreatFox" },
      ]),
    );
    const paragraph = document.querySelector(
      ".editorial-inspector__selected-text",
    );
    const textNode = paragraph?.firstChild;
    expect(textNode).toBeInstanceOf(Text);
    if (!(textNode instanceof Text)) return;
    const range = document.createRange();
    const selectedStart = text.indexOf("menace");
    range.setStart(textNode, selectedStart);
    range.setEnd(textNode, selectedStart + "menace".length);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);

    await userEvent.setup().click(
      screen.getByRole("button", {
        name: "Ajouter un style à un autre terme",
      }),
    );

    expect(screen.getByRole("textbox", { name: "Terme exact" })).toHaveValue(
      "menace",
    );
  });

  it("validates exact block text and renders a server refusal", async () => {
    const user = userEvent.setup();
    renderInspector(
      block("ThreatFox is active", [
        { role: "actor", text: "ThreatFox" },
        { role: "text", text: " is active" },
      ]),
    );
    await user.click(
      screen.getByRole("button", {
        name: "Ajouter un style à un autre terme",
      }),
    );
    await user.type(
      screen.getByRole("textbox", { name: "Terme exact" }),
      "Absent",
    );
    await user.click(screen.getAllByRole("button", { name: "Appliquer" })[1]!);
    expect(
      screen.getByText("Ce texte n’apparaît pas dans le bloc"),
    ).toBeInTheDocument();

    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          Response.json(
            {
              detail: {
                code: "editorial_text_style_snapshot_stale",
                message: "Le document a changé depuis cette correction.",
              },
            },
            { status: 409 },
          ),
        ),
      ),
    );
    const roleSelect = screen.getByRole("combobox", {
      name: "Style pour ThreatFox",
    });
    await user.selectOptions(roleSelect, "tool");
    await user.click(screen.getAllByRole("button", { name: "Appliquer" })[0]!);
    expect(
      await screen.findByText("Le document a changé depuis cette correction."),
    ).toBeInTheDocument();
  });

  it("applies only the selected duplicate occurrence and shows success", async () => {
    const user = userEvent.setup();
    let postedBody: unknown;
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((_url, init) => {
        postedBody =
          typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
        return Promise.resolve(
          Response.json({
            id: "proposal-1",
            state: "accepted",
            state_version: 1,
            artifact_id: "artifact-1",
            artifact_version: 2,
            snapshot_id: "snapshot-2",
            impact_id: "impact-1",
            impact_state: "pending",
          }),
        );
      }),
    );
    renderInspector(
      block("ThreatFox and ThreatFox", [
        { role: "actor", text: "ThreatFox" },
        { role: "text", text: " and " },
        { role: "actor", text: "ThreatFox" },
      ]),
    );

    const occurrence = screen.getAllByRole("combobox", {
      name: "Occurrence du terme ThreatFox",
    })[1];
    expect(occurrence).toBeDefined();
    await user.selectOptions(occurrence!, "1");
    const roleSelect = screen.getAllByRole("combobox", {
      name: "Style pour ThreatFox",
    })[1];
    await user.selectOptions(roleSelect!, "tool");
    await user.click(screen.getAllByRole("button", { name: "Appliquer" })[1]!);

    expect(postedBody).toEqual({
      snapshot_id: "snapshot-inspector-semantic",
      term: "ThreatFox",
      occurrence_index: 1,
      role: "tool",
    });
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Style appliqué. Le PDF doit être régénéré pour refléter ce changement.",
    );
  });
});
