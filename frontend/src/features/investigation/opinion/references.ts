import type {
  InvestigationFinding,
  InvestigationObservation,
} from "../../../api/investigation";
import {
  EVIDENCE_KIND_LABELS,
  FINDING_KIND_LABELS,
  shortHash,
  truncate,
} from "./labels";

export interface ReferenceTechnicalValue {
  label: string;
  value: string;
}

export interface ReferencePickerEntry {
  id: string;
  section: string;
  groupKey: string;
  label: string;
  searchText: string;
  type?: string;
  source?: string;
  values: ReferenceTechnicalValue[];
  observedAt?: string;
  disabledReason?: string;
}

function shortObjectId(value: string): string {
  return value.length > 12 ? value.slice(0, 10) + "…" : value;
}

function shortBusinessObjectId(value: string): string {
  return value.length > 12 ? value.slice(0, 12) + "…" : value;
}

const OBSERVATION_CAPABILITY_LABELS: Partial<Record<string, string>> = {
  vt_file_report: "Rapport VirusTotal",
  vt_relationship: "Relation VirusTotal",
  vt_behaviour: "Comportement VirusTotal",
};

const OBJECT_TYPE_LABELS: Record<string, string> = {
  binary: "binaire",
  domain: "domaine",
  file: "fichier",
  ip: "adresse IP",
  sample: "échantillon",
  url: "URL",
};

function humanizeMetadata(value: string): string {
  return value
    .replace(/[._-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function observationDateLabels(value: string): {
  display: string;
  search: string;
} {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return { display: value, search: value };

  return {
    display: date.toLocaleString("fr-FR", {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    }),
    search: [
      date.toISOString(),
      date.toLocaleString("fr-FR", {
        day: "2-digit",
        month: "2-digit",
        year: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }),
      date.toLocaleDateString("fr-FR"),
    ].join(" "),
  };
}

function observationObjectLabel(observation: InvestigationObservation): string {
  const type =
    OBJECT_TYPE_LABELS[observation.object_type] ??
    humanizeMetadata(observation.object_type);
  const prefix = observation.object_type + "/";
  const objectId = observation.object_id.startsWith(prefix)
    ? observation.object_id.slice(prefix.length)
    : observation.object_id;
  return `${type} · ${shortBusinessObjectId(objectId)}`;
}

function normalizedObjectId(observation: InvestigationObservation): string {
  const prefix = observation.object_type + "/";
  return observation.object_id.startsWith(prefix)
    ? observation.object_id.slice(prefix.length)
    : observation.object_id;
}

export function analystNoteObservationReferenceEntries(
  observations: InvestigationObservation[],
): ReferencePickerEntry[] {
  return observations.map((observation) => {
    const source = humanizeMetadata(observation.source);
    const kind =
      OBSERVATION_CAPABILITY_LABELS[observation.kind] ??
      (observation.kind === "other" && source !== "" ? source : undefined) ??
      EVIDENCE_KIND_LABELS[observation.kind] ??
      observation.kind;
    const includeSource =
      source !== "" &&
      !kind.toLocaleLowerCase().includes(source.toLocaleLowerCase());
    const object = observationObjectLabel(observation);
    const date = observationDateLabels(observation.observed_at);
    const objectId = normalizedObjectId(observation);
    const label = [
      kind,
      ...(includeSource ? [source] : []),
      object,
      date.display,
    ].join(" · ");
    const searchObject = [
      `${observation.object_type}/${observation.object_id}`,
      `${observation.object_type}/${objectId}`,
    ].join(" ");
    const objectAliases =
      observation.object_type === "file" || observation.object_type === "binary"
        ? "sample échantillon"
        : "";
    return {
      id: observation.id,
      section: object,
      groupKey: JSON.stringify([observation.object_type, objectId]),
      label,
      type: observation.kind,
      source: observation.source,
      searchText: [
        kind,
        source,
        observation.kind,
        observation.source,
        observation.source_version,
        observation.object_type,
        observation.object_id,
        searchObject,
        objectAliases,
        observation.id,
        observation.sha256,
        object,
        label,
        date.search,
      ].join(" "),
      values: [
        { label: "ID de l’observation", value: observation.id },
        { label: "Identifiant exact de l’objet", value: observation.object_id },
        { label: "SHA-256 de l’observation", value: observation.sha256 },
      ],
      observedAt: observation.observed_at,
    };
  });
}

export function observationReferenceEntries(
  observations: InvestigationObservation[],
): ReferencePickerEntry[] {
  return observations.map((observation) => {
    const kind = EVIDENCE_KIND_LABELS[observation.kind] ?? observation.kind;
    const object =
      observation.object_type + "/" + shortObjectId(observation.object_id);
    return {
      id: observation.id,
      section: observation.source,
      groupKey: JSON.stringify([
        observation.source,
        observation.kind,
        observation.object_type,
        observation.object_id,
      ]),
      label: kind + " · " + object,
      searchText: [
        kind,
        observation.source,
        observation.object_type,
        observation.object_id,
        observation.id,
        observation.sha256,
      ].join(" "),
      values: [
        { label: "ID de l’observation", value: observation.id },
        { label: "Identifiant exact de l’objet", value: observation.object_id },
        { label: "SHA-256 de l’observation", value: observation.sha256 },
      ],
      observedAt: observation.observed_at,
    };
  });
}

export function findingLabel(
  findings: InvestigationFinding[],
  id: string,
): string {
  const finding = findings.find((item) => item.id === id);
  if (finding === undefined) return `${id} (introuvable dans cette enquête)`;
  const kind = FINDING_KIND_LABELS[finding.kind] ?? finding.kind;
  return `${kind} · ${truncate(finding.statement)}`;
}

export function observationLabel(
  observations: InvestigationObservation[],
  id: string,
): string {
  const observation = observations.find((item) => item.id === id);
  if (observation === undefined) {
    return `${id} (introuvable dans cette enquête)`;
  }
  const kind = EVIDENCE_KIND_LABELS[observation.kind] ?? observation.kind;
  return `${kind} · SHA-256 ${shortHash(observation.sha256)} · ${
    observation.source
  }`;
}
