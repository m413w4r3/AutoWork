import { afterEach, describe, expect, it, vi } from "vitest";

import {
  getEditorialWorkspaceSnapshot,
  normalizeEditorialSemanticSpans,
  type EditorialWorkspaceBlock,
  type EditorialWorkspaceSnapshot,
} from "./editorialWorkspace";

function workspaceBlock(
  blockId: string,
  text: string,
  semanticSpans?: EditorialWorkspaceBlock["semantic_spans"],
): EditorialWorkspaceBlock {
  return {
    block_id: blockId,
    kind: "paragraph",
    parent_block_id: null,
    position: 0,
    text,
    ...(semanticSpans === undefined ? {} : { semantic_spans: semanticSpans }),
    evidence_refs: [],
    chart: null,
    revision_target: { block_id: blockId, legacy_target_id: null },
    before_hash: "a".repeat(64),
    allowed_operations: [],
    revision_status: "ready",
  };
}

function workspaceSnapshot(
  blocks: EditorialWorkspaceBlock[],
  enrichments: EditorialWorkspaceBlock[],
): EditorialWorkspaceSnapshot {
  return {
    subject_id: "subject-semantic-api",
    production_run_id: "run-semantic-api",
    publication_kind: "article",
    synthesis_artifact_id: "synthesis-semantic-api",
    synthesis_version: 1,
    synthesis_canonical_sha256: "a".repeat(64),
    enrichment_artifact_id: null,
    enrichment_version: null,
    publication_artifact_id: null,
    publication_version: null,
    pipeline_generation: 1,
    blocks,
    enrichments,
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
    snapshot_id: "snapshot-semantic-api",
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("editorial semantic span adaptation", () => {
  it("accepts unknown role strings and rejects malformed or mismatched spans", () => {
    expect(
      normalizeEditorialSemanticSpans("future", [
        { role: "future_role", text: "future" },
      ]),
    ).toEqual([{ role: "future_role", text: "future" }]);
    expect(
      normalizeEditorialSemanticSpans("expected", [
        { role: "malware", text: "different" },
      ]),
    ).toBeNull();
    expect(
      normalizeEditorialSemanticSpans("expected", [
        { role: "malware", text: 12 },
      ]),
    ).toBeNull();
    expect(normalizeEditorialSemanticSpans("expected", undefined)).toBe(
      undefined,
    );
  });

  it("normalizes spans on blocks and enrichments from the snapshot endpoint", async () => {
    const payload = workspaceSnapshot(
      [
        workspaceBlock("unknown-role", "Future", [
          { role: "future_role", text: "Future" },
        ]),
        workspaceBlock("mismatched", "Original", [
          { role: "malware", text: "Different" },
        ]),
        workspaceBlock("no-spans", "Plain"),
      ],
      [
        workspaceBlock("bad-enrichment", "Enriched", [
          { role: "tool", text: "Incorrect" },
        ]),
      ],
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Response(JSON.stringify(payload), { status: 200 })),
    );

    const result = await getEditorialWorkspaceSnapshot("subject semantic");

    expect(result.blocks[0]?.semantic_spans).toEqual([
      { role: "future_role", text: "Future" },
    ]);
    expect(result.blocks[1]?.semantic_spans).toBeNull();
    expect(result.blocks[2]?.semantic_spans).toBeUndefined();
    expect(result.enrichments[0]?.semantic_spans).toBeNull();
  });
});
