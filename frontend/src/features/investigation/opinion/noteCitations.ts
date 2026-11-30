import type {
  InvestigationFinding,
  InvestigationObservation,
} from "../../../api/investigation";
import type { NoteProposalCitationMappingV1 } from "../api/opinionProposals";
import type { AnalystObservationState } from "../api/opinionProposals";
import type { NoteCitationAliasV1 } from "./types";
import { EVIDENCE_KIND_LABELS, FINDING_KIND_LABELS } from "./labels";

export interface ReaderCitationReference {
  number: number;
  description: string;
  referenceKind: "finding" | "observation";
  referenceIdShort: string;
}

export function analystNoteHeading(state: AnalystObservationState): string {
  return {
    observed: "Observation de l’analyste",
    inferred: "Inférence de l’analyste",
    unresolved: "Piste de l’analyste",
  }[state];
}

function normalizeHeading(value: string): string {
  return value
    .replace(/^\s{0,3}#{1,6}\s*/, "")
    .trim()
    .replace(/^[_*`#]+|[_*`#]+$/g, "")
    .normalize("NFKD")
    .replace(/\p{Diacritic}/gu, "")
    .toLocaleLowerCase("en-US")
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

const GENERIC_NOTE_HEADINGS = new Set([
  "note de l analyste",
  "note d analyste",
  "note analyste",
  "analyst note",
  "analyst s note",
  "faits cles",
  "key facts",
  "observation de l analyste",
  "inference de l analyste",
  "piste de l analyste",
]);

export function stripRedundantNoteHeading(
  text: string,
  displayedHeading: string,
): string {
  const [firstLine = "", ...remainingLines] = text.split(/\r?\n/);
  const normalizedFirstLine = normalizeHeading(firstLine);
  if (
    normalizedFirstLine === normalizeHeading(displayedHeading) ||
    GENERIC_NOTE_HEADINGS.has(normalizedFirstLine)
  ) {
    return remainingLines.join("\n").replace(/^\s+/, "");
  }
  return text;
}

export function projectNoteCitationText(
  text: string,
  mappings: readonly NoteProposalCitationMappingV1[] | readonly NoteCitationAliasV1[],
): string {
  const numberByAlias = new Map<string, number>();
  for (const mapping of mappings) {
    if ("resolved" in mapping) {
      if (mapping.resolved && mapping.citation_number !== null) {
        numberByAlias.set(mapping.alias, mapping.citation_number);
      }
    } else {
      numberByAlias.set(mapping.alias, mapping.citation_number);
    }
  }
  return text.replace(/\[E(\d{1,8})\]/g, (aliasToken, digits: string) => {
    const number = numberByAlias.get(`E${digits}`);
    return number === undefined ? aliasToken : `[${number}]`;
  });
}

function formattedDate(value: string): string {
  return value.slice(0, 10);
}

function canonicalObservationHash(observation: InvestigationObservation): string {
  return /^[0-9a-f]{64}$/i.test(observation.object_id)
    ? observation.object_id
    : observation.sha256;
}

type ResolvedProposalCitation = Extract<
  NoteProposalCitationMappingV1,
  { resolved: true }
>;
type RenderableCitation = ResolvedProposalCitation | NoteCitationAliasV1;

function referenceDescription(
  mapping: RenderableCitation,
  findings: readonly InvestigationFinding[],
  observations: readonly InvestigationObservation[],
): ReaderCitationReference {
  const kind = mapping.reference_kind;
  const referenceId = mapping.reference_id;
  if (kind === "observation") {
    const observation = observations.find((item) => item.id === referenceId);
    const hashMatches =
      mapping.reference_sha256 === null ||
      mapping.reference_sha256 === undefined ||
      observation?.sha256 === mapping.reference_sha256;
    const description =
      observation === undefined || !hashMatches
        ? "Observation canonique indisponible"
        : `${EVIDENCE_KIND_LABELS[observation.kind] ?? observation.kind} · objet SHA-256 ${canonicalObservationHash(observation).slice(0, 12)} · ${formattedDate(observation.observed_at)}`;
    return {
      number: mapping.citation_number,
      description,
      referenceKind: "observation",
      referenceIdShort: referenceId.slice(0, 8),
    };
  }
  const finding = findings.find((item) => item.id === referenceId);
  return {
    number: mapping.citation_number,
    description:
      finding === undefined
        ? "Constat canonique indisponible"
        : `${FINDING_KIND_LABELS[finding.kind] ?? finding.kind} · ${formattedDate(finding.created_at)}`,
    referenceKind: "finding",
    referenceIdShort: referenceId.slice(0, 8),
  };
}

export function noteCitationReferences(
  mappings:
    | readonly NoteProposalCitationMappingV1[]
    | readonly NoteCitationAliasV1[]
    | null
    | undefined,
  findings: readonly InvestigationFinding[],
  observations: readonly InvestigationObservation[],
): ReaderCitationReference[] {
  if (mappings === null || mappings === undefined) return [];
  const byNumber = new Map<number, ReaderCitationReference>();
  for (const mapping of mappings) {
    if ("resolved" in mapping && !mapping.resolved) continue;
    const reference = referenceDescription(mapping, findings, observations);
    byNumber.set(reference.number, reference);
  }
  return [...byNumber.values()].sort((left, right) => left.number - right.number);
}
