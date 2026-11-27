import type { RefusalTextEntry } from "./refusedTextPreviewUtils";
import { RefusedTextPreview } from "./RefusedTextPreview";

import type { ReactNode } from "react";

interface UnsupportedTermsRefusalPanelProps {
  text: string;
  terms: string[];
  className: string;
  onRemoveTerms?: () => void;
  onAttachEvidence?: () => void;
  onAskBridge?: () => void;
  onShowSources?: () => void;
  children?: ReactNode;
}

export function UnsupportedTermsRefusalPanel({
  text,
  terms,
  className,
  onRemoveTerms,
  onAttachEvidence,
  onAskBridge,
  onShowSources,
  children,
}: UnsupportedTermsRefusalPanelProps) {
  const entries: RefusalTextEntry[] = terms.map((value) => ({ value }));

  return (
    <section className={className} role="alert" aria-live="assertive">
      <h3>Modification refusée : éléments non étayés</h3>
      <p>Éléments concernés :</p>
      <ul>
        {terms.map((term, index) => (
          <li key={`${term}:${index}`}>
            <code>{term}</code>
          </li>
        ))}
      </ul>
      <h4>Texte refusé</h4>
      <RefusedTextPreview
        text={text}
        entries={entries}
        ariaLabel="Texte refusé avec les éléments non étayés mis en évidence"
      />
      <p>
        Ces éléments ne figurent pas dans les preuves choisies. Joignez une
        preuve qui les mentionne, ou reformulez le passage.
      </p>
      {onRemoveTerms || onAttachEvidence || onAskBridge || onShowSources ? (
        <div className="editorial-inline-editor__refusal-actions">
          {onAttachEvidence ? (
            <button
              className="button button--secondary"
              type="button"
              onClick={onAttachEvidence}
            >
              Joindre une preuve admise
            </button>
          ) : null}
          {onAskBridge ? (
            <button
              className="button button--secondary"
              type="button"
              onClick={onAskBridge}
            >
              Demander au Bridge une réécriture étayée
            </button>
          ) : null}
          {onShowSources ? (
            <button
              className="button button--secondary"
              type="button"
              onClick={onShowSources}
            >
              Voir les sources du bloc
            </button>
          ) : null}
          {onRemoveTerms ? (
            <button className="button" type="button" onClick={onRemoveTerms}>
              Retirer ces éléments du brouillon
            </button>
          ) : null}
        </div>
      ) : null}
      {children}
    </section>
  );
}
