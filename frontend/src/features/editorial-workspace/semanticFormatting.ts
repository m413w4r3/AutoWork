import {
  normalizeEditorialSemanticSpans,
  type EditorialSemanticSpan,
} from "../../api/editorialWorkspace";
import { termOccurrenceSpans } from "./termOccurrences";

const SEMANTIC_ROLE_CLASSES: Readonly<Record<string, string>> = {
  malware: "semantic-malware",
  tool: "semantic-tool",
  product: "semantic-product",
  actor: "semantic-actor",
  campaign: "semantic-campaign",
  proper_name: "semantic-proper-name",
  english_term: "semantic-english-term",
  technical: "semantic-technical",
  technical_literal: "semantic-technical-literal",
  ioc: "semantic-ioc",
  path: "semantic-path",
  command: "semantic-command",
  protocol_field: "semantic-protocol-field",
};

const SEMANTIC_ROLE_LABELS: Readonly<Record<string, string>> = {
  malware: "Logiciel malveillant — gras",
  tool: "Outil — gras",
  product: "Produit — gras",
  actor: "Acteur — italique",
  campaign: "Campagne — italique",
  proper_name: "Nom propre — italique",
  english_term: "Terme anglais — italique",
  technical: "Élément technique — monospace surligné",
  technical_literal: "Élément technique — monospace surligné",
  ioc: "IOC — monospace surligné",
  path: "Chemin — monospace surligné",
  command: "Commande — monospace surligné",
  protocol_field: "Champ de protocole — monospace surligné",
  source: "Source — réservé",
  proof: "Preuve — réservé",
};

const RESERVED_SEMANTIC_ROLES = new Set([
  "source",
  "proof",
  "ioc",
  "technical_literal",
]);

export interface StyledSemanticTerm {
  role: string;
  text: string;
  label: string;
  occurrenceIndex: number;
  occurrenceCount: number;
  forced: boolean;
}

export function semanticRoleLabel(role: string): string | undefined {
  return SEMANTIC_ROLE_LABELS[role];
}

export function isReservedSemanticRole(role: string): boolean {
  return RESERVED_SEMANTIC_ROLES.has(role);
}

export function semanticRoleClass(role: string): string | undefined {
  return SEMANTIC_ROLE_CLASSES[role];
}

export function styledSemanticTerms(
  text: string | null,
  spans: readonly EditorialSemanticSpan[] | null | undefined,
): StyledSemanticTerm[] | null {
  const validSpans = normalizeEditorialSemanticSpans(text, spans);
  if (validSpans === undefined || validSpans === null) return null;

  const terms: StyledSemanticTerm[] = [];
  let spanStart = 0;
  for (const span of validSpans) {
    const spanOffset = spanStart;
    spanStart += span.text.length;
    const label = semanticRoleLabel(span.role);
    const term = span.text.trim();
    if (!label || !term) continue;
    const leadingWhitespace = span.text.length - span.text.trimStart().length;
    const occurrenceSpans = termOccurrenceSpans(text ?? "", term);
    const occurrenceIndex = occurrenceSpans.findIndex(
      (occurrence) => occurrence.start === spanOffset + leadingWhitespace,
    );
    if (occurrenceIndex < 0) continue;
    terms.push({
      role: span.role,
      text: term,
      label,
      occurrenceIndex,
      occurrenceCount: occurrenceSpans.length,
      forced: span.forced === true,
    });
  }
  return terms;
}
