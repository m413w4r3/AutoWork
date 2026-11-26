import type { EditorialEvidenceReference } from "../../api/editorialWorkspace";

export function uniqueEvidenceReferences(
  references: readonly EditorialEvidenceReference[],
): EditorialEvidenceReference[] {
  const seen = new Set<string>();
  return references.filter((reference) => {
    const identity = `${reference.source_document_id}:${reference.kind}:${reference.evidence_key}`;
    if (seen.has(identity)) return false;
    seen.add(identity);
    return true;
  });
}

export function evidenceReferenceLabel(
  reference: EditorialEvidenceReference,
): string {
  const source =
    reference.source_title?.trim() ||
    reference.canonical_url?.trim() ||
    reference.source_url?.trim() ||
    "Source indisponible";
  return `${source} — ${reference.kind}`;
}

export function evidenceReferencePassage(
  reference: EditorialEvidenceReference,
): string | null {
  return reference.passage?.trim() || null;
}
