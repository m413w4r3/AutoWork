import {
  normalizeEditorialSemanticSpans,
  type EditorialSemanticSpan,
} from "../../api/editorialWorkspace";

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
};

export interface StyledSemanticTerm {
  role: string;
  text: string;
  label: string;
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

  const seen = new Set<string>();
  const terms: StyledSemanticTerm[] = [];
  for (const span of validSpans) {
    const label = SEMANTIC_ROLE_LABELS[span.role];
    const term = span.text.trim();
    if (!label || !term) continue;
    const identity = `${span.role}\u0000${term}`;
    if (seen.has(identity)) continue;
    seen.add(identity);
    terms.push({ role: span.role, text: term, label });
  }
  return terms;
}
