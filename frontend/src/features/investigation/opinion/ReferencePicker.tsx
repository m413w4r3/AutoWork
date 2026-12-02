import { useId, useMemo, useState } from "react";

import { useInvestigationObservationPages } from "../../../api/investigation";
import type {
  InvestigationFinding,
  InvestigationObservation,
} from "../../../api/investigation";
import { CopyableTechnicalValue } from "./CopyableTechnicalValue";
import { EVIDENCE_KIND_LABELS, FINDING_KIND_LABELS, truncate } from "./labels";
import {
  analystNoteObservationReferenceEntries,
  type ReferencePickerEntry,
  type ReferenceTechnicalValue,
} from "./references";

interface Group {
  key: string;
  section: string;
  label: string;
  entries: ReferencePickerEntry[];
  count: number;
}

interface SectionGroup {
  key: string;
  label: string;
  groups: Group[];
}

const REFERENCE_PICKER_PAGE_SIZE = 50;

function findingEntries(
  findings: InvestigationFinding[],
): ReferencePickerEntry[] {
  return findings.map((finding) => {
    const kind = FINDING_KIND_LABELS[finding.kind] ?? finding.kind;
    return {
      id: finding.id,
      section: kind,
      groupKey: JSON.stringify([finding.kind, finding.statement]),
      label: truncate(finding.statement, 110),
      searchText: [
        kind,
        finding.statement,
        finding.id,
        finding.logical_id,
        finding.current_version_id,
      ].join(" "),
      values: [
        { label: "ID du finding", value: finding.id },
        { label: "ID logique", value: finding.logical_id },
        { label: "ID de version", value: finding.current_version_id },
      ],
    };
  });
}

function groupEntries(entries: ReferencePickerEntry[]): Group[] {
  const groups = new Map<string, Group>();
  for (const entry of entries) {
    const key = JSON.stringify([entry.section, entry.groupKey]);
    const existing = groups.get(key);
    if (existing === undefined) {
      groups.set(key, {
        key,
        section: entry.section,
        label: entry.label,
        entries: [entry],
        count: 1,
      });
    } else {
      existing.entries.push(entry);
      existing.count += 1;
    }
  }
  return [...groups.values()].sort((left, right) =>
    (left.section + " " + left.label).localeCompare(
      right.section + " " + right.label,
      "fr",
    ),
  );
}

function toggleGroup(selectedIds: string[], groupIds: string[]): string[] {
  const allSelected = groupIds.every((id) => selectedIds.includes(id));
  if (allSelected) {
    const removing = new Set(groupIds);
    return selectedIds.filter((id) => !removing.has(id));
  }
  return [...new Set([...selectedIds, ...groupIds])];
}

export type ReferenceSelection =
  | {
      mode: "multiple";
      selectedIds: string[];
      onChange: (next: string[]) => void;
    }
  | {
      mode: "single";
      selectedId: string;
      onSelect: (id: string) => void;
    };

type RowReferenceSelection =
  | Extract<ReferenceSelection, { mode: "multiple" }>
  | (Extract<ReferenceSelection, { mode: "single" }> & {
      radioName: string;
    });

function TechnicalProvenance({
  values,
}: {
  values: ReferenceTechnicalValue[];
}) {
  return (
    <details className="opinion-reference-picker__technical">
      <summary>Provenance technique</summary>
      <ol>
        {values.map((value) => (
          <li
            className="opinion-reference-picker__technical-value"
            key={value.label}
          >
            <span>{value.label}</span>
            <CopyableTechnicalValue label={value.label} value={value.value} />
          </li>
        ))}
      </ol>
    </details>
  );
}

function GroupRow({
  group,
  selection,
  itemName,
  businessObservationLabels,
  showTechnicalProvenance,
}: {
  group: Group;
  selection: RowReferenceSelection;
  itemName: "finding" | "observation" | "element" | "figure";
  businessObservationLabels: boolean;
  showTechnicalProvenance: boolean;
}) {
  const selectedIds =
    selection.mode === "multiple" ? selection.selectedIds : [];

  if (selection.mode === "single") {
    return (
      <div className="opinion-reference-picker__group">
        {businessObservationLabels && itemName === "observation" ? (
          <p className="opinion-reference-picker__count">
            {group.count} observation{group.count > 1 ? "s" : ""} pour cet objet
          </p>
        ) : group.count > 1 ? (
          <p className="opinion-reference-picker__count">
            {group.count} références regroupées
          </p>
        ) : null}
        {group.entries.map((entry, index) => (
          <div
            className="opinion-reference-picker__single-entry"
            key={entry.id}
          >
            <label className="opinion-reference-picker__option">
              <input
                type="radio"
                name={selection.radioName}
                value={entry.id}
                checked={selection.selectedId === entry.id}
                disabled={entry.disabledReason !== undefined}
                onChange={() => selection.onSelect(entry.id)}
              />
              <span className="opinion-reference-picker__option-text">
                <span className="opinion-reference-picker__label">
                  {entry.label}
                </span>
                {!businessObservationLabels && group.count > 1 ? (
                  <span className="opinion-reference-picker__count">
                    {itemName === "observation"
                      ? `Observation ${index + 1}`
                      : `Référence ${index + 1}`}
                    {entry.observedAt === undefined
                      ? ""
                      : " · " + new Date(entry.observedAt).toLocaleString("fr")}
                  </span>
                ) : null}
                {entry.disabledReason === undefined ? null : (
                  <span className="opinion-reference-picker__disabled-reason">
                    Non proposable : {entry.disabledReason}
                  </span>
                )}
              </span>
            </label>
            {showTechnicalProvenance ? (
              <TechnicalProvenance values={entry.values} />
            ) : null}
          </div>
        ))}
      </div>
    );
  }

  const { onChange } = selection;

  return (
    <div className="opinion-reference-picker__group">
      {businessObservationLabels && itemName === "observation" ? (
        <p className="opinion-reference-picker__count">
          {group.count} observation
          {group.count > 1 ? "s" : ""} pour cet objet
        </p>
      ) : group.count > 1 ? (
        <p className="opinion-reference-picker__count">
          {group.count} références regroupées
        </p>
      ) : null}
      {group.entries.map((entry, index) => (
        <div className="opinion-reference-picker__single-entry" key={entry.id}>
          <label className="opinion-reference-picker__option">
            <input
              type="checkbox"
              checked={selectedIds.includes(entry.id)}
              disabled={entry.disabledReason !== undefined}
              onChange={() => onChange(toggleGroup(selectedIds, [entry.id]))}
            />
            <span className="opinion-reference-picker__option-text">
              <span className="opinion-reference-picker__label">
                {entry.label}
              </span>
              {!businessObservationLabels && group.count > 1 ? (
                <span className="opinion-reference-picker__count">
                  {itemName === "finding" ? "Finding" : "Observation"}{" "}
                  {index + 1}
                  {entry.observedAt === undefined
                    ? ""
                    : " · " + new Date(entry.observedAt).toLocaleString("fr")}
                </span>
              ) : null}
              {entry.disabledReason === undefined ? null : (
                <span className="opinion-reference-picker__disabled-reason">
                  Non proposable : {entry.disabledReason}
                </span>
              )}
            </span>
          </label>
          {showTechnicalProvenance ? (
            <TechnicalProvenance values={entry.values} />
          ) : null}
        </div>
      ))}
    </div>
  );
}

export function GroupedReferencePicker({
  entries,
  legend,
  itemName,
  selection,
  businessObservationLabels = false,
  showTechnicalProvenance = true,
  totalCount = entries.length,
  loadedCount = entries.length,
  hasMore = false,
  isLoading = false,
  loadError = null,
  onLoadMore,
  typeOptions = [],
  sourceOptions = [],
}: {
  entries: ReferencePickerEntry[];
  legend: string;
  itemName: "finding" | "observation" | "element" | "figure";
  selection: ReferenceSelection;
  businessObservationLabels?: boolean;
  showTechnicalProvenance?: boolean;
  totalCount?: number;
  loadedCount?: number;
  hasMore?: boolean;
  isLoading?: boolean;
  loadError?: string | null;
  onLoadMore?: () => void;
  typeOptions?: { value: string; label: string }[];
  sourceOptions?: string[];
}) {
  const selectionId = useId();
  const [search, setSearch] = useState("");
  const [visibleCount, setVisibleCount] = useState(REFERENCE_PICKER_PAGE_SIZE);
  const [typeFilter, setTypeFilter] = useState("");
  const [sourceFilter, setSourceFilter] = useState("");
  const filteredEntries = useMemo(() => {
    const term = search.trim().toLocaleLowerCase();
    return entries.filter((entry) =>
      (term === "" || entry.searchText.toLocaleLowerCase().includes(term)) &&
      (typeFilter === "" || entry.type === typeFilter) &&
      (sourceFilter === "" || entry.source === sourceFilter),
    );
  }, [entries, search, sourceFilter, typeFilter]);
  const visibleEntries = useMemo(
    () => filteredEntries.slice(0, visibleCount),
    [filteredEntries, visibleCount],
  );
  const groups = useMemo(() => {
    const allGroups = groupEntries(filteredEntries);
    const totalCounts = new Map(
      allGroups.map((group) => [group.key, group.count]),
    );
    return groupEntries(visibleEntries).map((group) => ({
      ...group,
      count: totalCounts.get(group.key) ?? group.count,
    }));
  }, [filteredEntries, visibleEntries]);
  const sections = useMemo(() => {
    const grouped = new Map<string, SectionGroup>();
    for (const group of groups) {
      const section = grouped.get(group.section);
      if (section === undefined) {
        grouped.set(group.section, {
          key: group.section,
          label: group.section,
          groups: [group],
        });
      } else {
        section.groups.push(group);
      }
    }
    return [...grouped.values()];
  }, [groups]);

  return (
    <fieldset className="opinion-reference-picker">
      <legend>{legend}</legend>
      {isLoading && loadedCount === 0 ? (
        <p role="status">Chargement des observations…</p>
      ) : loadError !== null && loadedCount === 0 ? (
        <div role="alert">
          <p>Impossible de charger les observations : {loadError}</p>
          <button
            type="button"
            className="button button--secondary"
            disabled={isLoading}
            onClick={onLoadMore}
          >
            Réessayer
          </button>
        </div>
      ) : entries.length === 0 ? (
        <p>
          {itemName === "finding"
            ? "Aucun finding disponible dans cette enquête."
            : itemName === "observation"
              ? "Aucune observation disponible dans cette enquête."
              : itemName === "figure"
                ? "Aucune figure disponible dans cet avis."
                : "Aucun élément disponible pour cet emplacement."}
        </p>
      ) : (
        <>
          <label className="opinion-reference-picker__search">
            <span>
              Rechercher{" "}
              {itemName === "finding"
                ? "un finding"
                : itemName === "observation"
                  ? "une observation"
                  : itemName === "figure"
                    ? "une figure"
                    : "un élément"}
            </span>
            <input
              type="search"
              aria-label={
                itemName === "observation"
                  ? "Rechercher une observation par texte"
                  : undefined
              }
              value={search}
              onChange={(event) => {
                setSearch(event.currentTarget.value);
                setVisibleCount(REFERENCE_PICKER_PAGE_SIZE);
              }}
            />
          </label>
          {itemName === "observation" ? (
            <div className="opinion-reference-picker__filters">
              <label>
                <span>Type</span>
                <select
                  value={typeFilter}
                  onChange={(event) => {
                    setTypeFilter(event.currentTarget.value);
                    setVisibleCount(REFERENCE_PICKER_PAGE_SIZE);
                  }}
                >
                  <option value="">Tous les types</option>
                  {typeOptions.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span>Source</span>
                <select
                  value={sourceFilter}
                  onChange={(event) => {
                    setSourceFilter(event.currentTarget.value);
                    setVisibleCount(REFERENCE_PICKER_PAGE_SIZE);
                  }}
                >
                  <option value="">Toutes les sources</option>
                  {sourceOptions.map((option) => (
                    <option key={option} value={option}>{option}</option>
                  ))}
                </select>
              </label>
            </div>
          ) : null}
          {groups.length === 0 ? (
            <>
              <p role="status">
                Aucun résultat parmi les {loadedCount} observations chargées.
                {hasMore ? " Chargez la suite pour poursuivre la recherche." : ""}
              </p>
              {hasMore ? (
                <button
                  type="button"
                  className="button button--secondary"
                  disabled={isLoading}
                  onClick={onLoadMore}
                >
                  {isLoading ? "Chargement…" : "Charger plus d’observations"}
                </button>
              ) : null}
              {loadError === null ? null : (
                <div role="alert">
                  <p>Impossible de charger la suite des observations : {loadError}</p>
                  <button
                    type="button"
                    className="button button--secondary"
                    disabled={isLoading}
                    onClick={onLoadMore}
                  >
                    Réessayer
                  </button>
                </div>
              )}
            </>
          ) : (
            <>
              <div className="opinion-reference-picker__groups">
                {sections.map((section) => (
                  <section
                    className="opinion-reference-picker__source"
                    key={section.key}
                    aria-label={
                      itemName === "observation" && businessObservationLabels
                        ? "Objet " + section.label
                        : itemName === "observation"
                          ? "Source " + section.label
                          : itemName === "finding"
                            ? "Type " + section.label
                            : section.label
                    }
                  >
                    <h4>
                      {itemName === "observation" && businessObservationLabels
                        ? "Objet " + section.label
                        : section.label}
                    </h4>
                    {section.groups.map((group) => (
                      <GroupRow
                        key={group.key}
                        group={group}
                        selection={
                          selection.mode === "single"
                            ? {
                                ...selection,
                                radioName: `${selectionId}-selection`,
                              }
                            : selection
                        }
                        itemName={itemName}
                        businessObservationLabels={businessObservationLabels}
                        showTechnicalProvenance={showTechnicalProvenance}
                      />
                    ))}
                  </section>
                ))}
              </div>
              {itemName === "observation" || entries.length > REFERENCE_PICKER_PAGE_SIZE ? (
                <p role="status">
                  {visibleEntries.length} affichées · {filteredEntries.length} résultat
                  {filteredEntries.length === 1 ? "" : "s"} parmi {loadedCount} chargées
                  {itemName === "observation" ? ` sur ${totalCount} observations au total.` : "."}
                </p>
              ) : null}
              {filteredEntries.length > visibleCount || hasMore ? (
                <button
                  type="button"
                  className="button button--secondary"
                  disabled={isLoading}
                  onClick={() => {
                    if (visibleCount < entries.length) {
                      setVisibleCount((count) => count + REFERENCE_PICKER_PAGE_SIZE);
                    } else {
                      onLoadMore?.();
                    }
                  }}
                >
                  {isLoading
                    ? "Chargement…"
                    : itemName === "observation"
                    ? "Afficher plus d’observations"
                    : itemName === "finding"
                      ? "Afficher plus de findings"
                      : itemName === "figure"
                        ? "Afficher plus de figures"
                        : "Afficher plus d’éléments"}
                </button>
              ) : null}
              {loadError === null ? null : (
                <div role="alert">
                  <p>Impossible de charger la suite des observations : {loadError}</p>
                  <button
                    type="button"
                    className="button button--secondary"
                    disabled={isLoading}
                    onClick={onLoadMore}
                  >
                    Réessayer
                  </button>
                </div>
              )}
            </>
          )}
        </>
      )}
    </fieldset>
  );
}

export function FindingReferencePicker({
  findings,
  totalCount = findings.length,
  selectedIds,
  onChange,
}: {
  findings: InvestigationFinding[];
  totalCount?: number;
  selectedIds: string[];
  onChange: (next: string[]) => void;
}) {
  const entries = useMemo(() => findingEntries(findings), [findings]);
  return (
    <GroupedReferencePicker
      entries={entries}
      legend={"Findings disponibles (" + totalCount + ")"}
      itemName="finding"
      selection={{ mode: "multiple", selectedIds, onChange }}
    />
  );
}

export function ObservationReferencePicker({
  observations,
  totalCount = observations.length,
  investigationId,
  selectedIds,
  onChange,
  showTechnicalProvenance = true,
}: {
  observations: InvestigationObservation[];
  totalCount?: number;
  investigationId?: string;
  selectedIds: string[];
  onChange: (next: string[]) => void;
  showTechnicalProvenance?: boolean;
}) {
  const observationPages = useInvestigationObservationPages(
    investigationId ?? null,
  );
  const loadedObservations = investigationId === undefined
    ? observations
    : observationPages.data?.pages.flatMap((page) => page.items) ?? observations;
  const pageTotal = investigationId === undefined
    ? totalCount
    : observationPages.data?.pages[0]?.total ?? totalCount;
  const lastPage = observationPages.data?.pages.at(-1);
  const entries = useMemo(
    () => analystNoteObservationReferenceEntries(loadedObservations),
    [loadedObservations],
  );
  const typeOptions = [...new Set(loadedObservations.map((item) => item.kind))]
    .sort()
    .map((value) => ({
      value,
      label:
        value === "other"
          ? "Autre"
          : EVIDENCE_KIND_LABELS[value] ?? value,
    }));
  const sourceOptions = [...new Set(loadedObservations.map((item) => item.source))].sort();
  return (
    <GroupedReferencePicker
      entries={entries}
      legend={"Observations disponibles (" + pageTotal + ")"}
      itemName="observation"
      selection={{
        mode: "multiple",
        selectedIds: [...new Set(selectedIds)],
        onChange: (next) => onChange([...new Set(next)]),
      }}
      businessObservationLabels
      showTechnicalProvenance={showTechnicalProvenance}
      totalCount={pageTotal}
      loadedCount={loadedObservations.length}
      hasMore={lastPage?.has_more ?? false}
      isLoading={investigationId !== undefined &&
        (observationPages.isPending || observationPages.isFetchingNextPage)}
      loadError={
        investigationId !== undefined && observationPages.isError
          ? observationPages.error instanceof Error
            ? observationPages.error.message
            : "Erreur inconnue"
          : null
      }
      onLoadMore={
        investigationId === undefined
          ? undefined
          : () => {
              if (observationPages.data === undefined) {
                void observationPages.refetch();
              } else {
                void observationPages.fetchNextPage();
              }
            }
      }
      typeOptions={typeOptions}
      sourceOptions={sourceOptions}
    />
  );
}

/**
 * Render beside the Bridge submit action so the analyst can review and clear
 * the exact observation selection before sending the request.
 */
export function ObservationSelectionSummary({
  selectedIds,
  onClear,
}: {
  selectedIds: string[];
  onClear: (next: string[]) => void;
}) {
  const selectedCount = new Set(selectedIds).size;
  const plural = selectedCount !== 1;

  return (
    <div
      className="opinion-reference-picker__selection-summary"
      role="group"
      aria-label="Observations sélectionnées"
    >
      <p role="status">
        {selectedCount} observation{plural ? "s" : ""} sélectionnée
        {plural ? "s" : ""}
      </p>
      <button
        type="button"
        className="button button--secondary"
        disabled={selectedCount === 0}
        onClick={() => onClear([])}
      >
        Tout retirer
      </button>
    </div>
  );
}
