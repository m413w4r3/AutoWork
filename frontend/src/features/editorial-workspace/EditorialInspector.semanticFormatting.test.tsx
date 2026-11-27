import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type {
  EditorialSemanticSpan,
  EditorialWorkspaceBlock,
  EditorialWorkspaceSnapshot,
} from "../../api/editorialWorkspace";
import { EditorialInspector } from "./EditorialInspector";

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
  return render(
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
    />,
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
    expect(terms).toHaveLength(3);
    expect(section).toHaveTextContent("ThreatFox");
    expect(section).toHaveTextContent("Acteur — italique");
    expect(section).toHaveTextContent("Outil — gras");
    expect(section).toHaveTextContent("Chemin — monospace surligné");
    expect(section).toHaveTextContent(
      "calculés automatiquement à partir de faits vérifiés",
    );
    expect(section).toHaveTextContent("pas de preuve");
    expect(section).toHaveTextContent(
      "monospace sur fond gris, sans soulignement",
    );
    expect(section).toHaveTextContent("jusqu’à sa régénération");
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
});
