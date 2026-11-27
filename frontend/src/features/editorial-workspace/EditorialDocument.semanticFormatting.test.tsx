import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type {
  EditorialSemanticSpan,
  EditorialWorkspaceBlock,
  EditorialWorkspaceSnapshot,
} from "../../api/editorialWorkspace";
import { EditorialDocument } from "./EditorialDocument";

function paragraphBlock(
  text: string,
  semanticSpans?: EditorialSemanticSpan[] | null,
): EditorialWorkspaceBlock {
  return {
    block_id: "semantic-paragraph",
    kind: "paragraph",
    parent_block_id: null,
    position: 0,
    text,
    ...(semanticSpans === undefined ? {} : { semantic_spans: semanticSpans }),
    evidence_refs: [],
    chart: null,
    revision_target: {
      block_id: "semantic-paragraph",
      legacy_target_id: null,
    },
    before_hash: "a".repeat(64),
    allowed_operations: [],
    revision_status: "ready",
  };
}

function snapshot(block: EditorialWorkspaceBlock): EditorialWorkspaceSnapshot {
  return {
    subject_id: "subject-semantic",
    production_run_id: "run-semantic",
    publication_kind: "article",
    synthesis_artifact_id: "synthesis-semantic",
    synthesis_version: 1,
    synthesis_canonical_sha256: "a".repeat(64),
    enrichment_artifact_id: null,
    enrichment_version: null,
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
    snapshot_id: "snapshot-semantic",
  };
}

function renderDocument(documentSnapshot: EditorialWorkspaceSnapshot) {
  return render(
    <EditorialDocument
      snapshot={documentSnapshot}
      selectedBlockId={null}
      drafts={{}}
      staleDraftIds={new Set()}
      editingBlockId={null}
      onSelectBlock={() => undefined}
      onDraftChange={() => undefined}
      onResumeDraft={() => undefined}
      onCancelDraft={() => undefined}
    />,
  );
}

describe("EditorialDocument semantic formatting", () => {
  it("renders validated spans and the switch returns to the exact plain text", () => {
    const text = "Emotet used Cobalt Strike at /tmp/sample.bin.";
    const { container } = renderDocument(
      snapshot(
        paragraphBlock(text, [
          { role: "malware", text: "Emotet" },
          { role: "text", text: " used " },
          { role: "tool", text: "Cobalt Strike" },
          { role: "text", text: " at " },
          { role: "path", text: "/tmp/sample.bin" },
          { role: "text", text: "." },
        ]),
      ),
    );

    const paragraph = container.querySelector(".editorial-document__text");
    const formattingSwitch = screen.getByRole("switch", {
      name: "Mise en forme",
    });
    expect(formattingSwitch).toBeChecked();
    expect(paragraph?.textContent).toBe(text);
    expect(container.querySelector(".semantic-malware")).toHaveTextContent(
      "Emotet",
    );

    fireEvent.click(formattingSwitch);

    expect(paragraph?.textContent).toBe(text);
    expect(container.querySelector(".semantic-malware")).toBeNull();
    expect(container.querySelector(".semantic-path")).toBeNull();
  });

  it("shows plain text when a block has no semantic spans", () => {
    const text = "Aucune marque sémantique.";
    const { container } = renderDocument(snapshot(paragraphBlock(text)));

    expect(
      container.querySelector(".editorial-document__text")?.textContent,
    ).toBe(text);
    expect(container.querySelector(".semantic-malware")).toBeNull();
  });
});
