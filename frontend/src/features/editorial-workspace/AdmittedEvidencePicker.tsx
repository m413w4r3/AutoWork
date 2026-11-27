import { useMemo, useState } from "react";

import type { AdmittedEvidence } from "./insertionEvidence";

interface AdmittedEvidencePickerProps {
  admitted: AdmittedEvidence[];
  selectedIdentities: readonly string[];
  onToggle: (identity: string, checked: boolean) => void;
  legend: string;
  "aria-label": string;
  className?: string;
}

export function AdmittedEvidencePicker({
  admitted,
  selectedIdentities,
  onToggle,
  legend,
  "aria-label": ariaLabel,
  className,
}: AdmittedEvidencePickerProps) {
  const [query, setQuery] = useState("");
  const filteredEvidence = useMemo(() => {
    const normalizedQuery = query.trim().toLocaleLowerCase();
    if (!normalizedQuery) return admitted;
    return admitted.filter((item) =>
      `${item.label} ${item.passage ?? ""}`
        .toLocaleLowerCase()
        .includes(normalizedQuery),
    );
  }, [admitted, query]);

  return (
    <fieldset className={className} aria-label={ariaLabel}>
      <legend>{legend}</legend>
      <label className="editorial-evidence-picker__search">
        <span>Rechercher une preuve admise</span>
        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.currentTarget.value)}
        />
      </label>
      {admitted.length === 0 ? (
        <p>Aucune preuve admise n’est disponible pour ce paragraphe.</p>
      ) : filteredEvidence.length > 0 ? (
        filteredEvidence.map((item) => (
          <label key={item.identity}>
            <input
              type="checkbox"
              checked={selectedIdentities.includes(item.identity)}
              onChange={(event) =>
                onToggle(item.identity, event.currentTarget.checked)
              }
            />
            <span>
              <strong>{item.label}</strong>
              {item.passage ? <small>: {item.passage}</small> : null}
            </span>
          </label>
        ))
      ) : (
        <p>Aucune preuve admise ne correspond à cette recherche.</p>
      )}
    </fieldset>
  );
}
