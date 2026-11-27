import type {
  EditorialEvidenceReference,
  EditorialWorkspaceBlock,
} from "../../api/editorialWorkspace";
import { evidenceReferenceLabel } from "./evidenceDisplay";

export interface AdmittedEvidence {
  reference: EditorialEvidenceReference;
  identity: string;
  label: string;
  passage: string | null;
}

const evidenceKinds = new Set<EditorialEvidenceReference["kind"]>([
  "fact",
  "event",
  "source_metadata",
  "indicator",
  "rule",
  "uncertainty",
]);

function textValue(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

export function admittedEvidence(
  block: EditorialWorkspaceBlock,
): AdmittedEvidence[] {
  const references: AdmittedEvidence[] = [];
  const seen = new Set<string>();
  for (const value of block.evidence_refs) {
    const sourceDocumentId = value.source_document_id;
    const kind = value.kind;
    const evidenceKey = value.evidence_key;
    if (
      !sourceDocumentId ||
      !evidenceKinds.has(kind) ||
      !evidenceKey ||
      !/^[0-9a-f]{64}$/.test(evidenceKey)
    ) {
      continue;
    }
    const reference: EditorialEvidenceReference = {
      source_document_id: sourceDocumentId,
      kind,
      evidence_key: evidenceKey,
    };
    const identity = `${sourceDocumentId}:${kind}:${evidenceKey}`;
    if (seen.has(identity)) continue;
    seen.add(identity);
    const title =
      textValue(value.source_title) ??
      textValue(value.canonical_url) ??
      textValue(value.source_url);
    references.push({
      reference,
      identity,
      label: evidenceReferenceLabel({
        ...reference,
        source_title: title ?? undefined,
      }),
      passage: textValue(value.passage),
    });
  }
  return references;
}
