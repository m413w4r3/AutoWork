import { Fragment, useEffect, useRef, useState } from "react";
import type { ChangeEvent, KeyboardEvent, ReactNode } from "react";

import { ApiError } from "../../api/editions";
import {
  EditorialManualEditApiError,
  type EditorialUnsupportedLiteral,
} from "../../api/editorialWorkspace";

const UNSUPPORTED_LITERAL_LABELS: Record<
  EditorialUnsupportedLiteral["kind"],
  string
> = {
  ipv4: "adresse IPv4",
  ipv6: "adresse IPv6",
  url: "URL",
  domain: "domaine",
  hash: "hachage",
  cve: "CVE",
  attack: "technique ATT&CK",
  email: "courriel",
  technical: "valeur technique",
};

interface TextRange {
  start: number;
  end: number;
}

interface UnsupportedLiteralRefusal {
  text: string;
  literals: EditorialUnsupportedLiteral[];
}

function unsupportedLiteralRanges(
  text: string,
  literals: readonly EditorialUnsupportedLiteral[],
): TextRange[] {
  const ranges: TextRange[] = [];
  for (const literal of literals) {
    if (
      literal.start !== null &&
      literal.end !== null &&
      literal.start <= literal.end &&
      text.slice(literal.start, literal.end) === literal.value
    ) {
      ranges.push({ start: literal.start, end: literal.end });
      continue;
    }

    let nextIndex = 0;
    while (nextIndex <= text.length - literal.value.length) {
      const start = text.indexOf(literal.value, nextIndex);
      if (start < 0) break;
      ranges.push({ start, end: start + literal.value.length });
      nextIndex = start + literal.value.length;
    }
  }

  const uniqueRanges = new Map(
    ranges.map((range) => [`${range.start}:${range.end}`, range]),
  );
  const sortedRanges = [...uniqueRanges.values()].sort(
    (left, right) => left.start - right.start || left.end - right.end,
  );
  return sortedRanges.reduce<TextRange[]>((merged, range) => {
    const previous = merged[merged.length - 1];
    if (previous && range.start < previous.end) {
      previous.end = Math.max(previous.end, range.end);
    } else {
      merged.push({ ...range });
    }
    return merged;
  }, []);
}

function removeRanges(text: string, ranges: readonly TextRange[]): string {
  let cursor = 0;
  let result = "";
  for (const range of ranges) {
    result += text.slice(cursor, range.start);
    cursor = range.end;
  }
  return result + text.slice(cursor);
}

export interface InlineTextEditorProps {
  blockId: string;
  value: string;
  hasLocalDraft: boolean;
  staleDraft: boolean;
  onChange: (value: string) => void;
  onCancel: () => void;
  onSave?: (blockId: string, value: string) => void | Promise<number | void>;
  onAskBridge?: (message: string) => void;
  onShowSources?: () => void;
}

export function InlineTextEditor({
  blockId,
  value,
  hasLocalDraft,
  staleDraft,
  onChange,
  onCancel,
  onSave,
  onAskBridge,
  onShowSources,
}: InlineTextEditorProps) {
  const editorRef = useRef<HTMLTextAreaElement>(null);
  const [saving, setSaving] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const [announcementIsError, setAnnouncementIsError] = useState(false);
  const [unsupportedRefusal, setUnsupportedRefusal] =
    useState<UnsupportedLiteralRefusal | null>(null);

  useEffect(() => {
    const editor = editorRef.current;
    if (!editor) return;
    editor.focus();
    editor.setSelectionRange(editor.value.length, editor.value.length);
  }, []);

  const save = async () => {
    if (staleDraft) return;
    if (!onSave) {
      setAnnouncement(
        "L’enregistrement serveur sera disponible dans une prochaine étape. Le brouillon reste en mémoire.",
      );
      return;
    }
    if (saving) return;

    const block = editorRef.current?.closest<HTMLElement>(
      ".editorial-document__block",
    );
    setSaving(true);
    setAnnouncement("");
    setAnnouncementIsError(false);
    setUnsupportedRefusal(null);
    try {
      await onSave(blockId, value);
      window.requestAnimationFrame(() => block?.focus({ preventScroll: true }));
    } catch (error) {
      if (
        error instanceof EditorialManualEditApiError &&
        error.code === "manual_edit_new_fact_unadmitted" &&
        error.unsupported_literals.length > 0 &&
        editorRef.current?.value === value
      ) {
        setUnsupportedRefusal({
          text: value,
          literals: error.unsupported_literals,
        });
        setAnnouncement("");
        setAnnouncementIsError(false);
        return;
      }
      const message =
        error instanceof Error ? error.message : "L’enregistrement a échoué.";
      const recovery =
        error instanceof ApiError && error.status === 409
          ? "Actualisez l’atelier avant de réessayer."
          : error instanceof ApiError && error.status === 503
            ? "Réessayez plus tard."
            : "";
      setAnnouncement(
        `${message}${recovery ? ` ${recovery}` : ""} Le brouillon local est conservé.`,
      );
      setAnnouncementIsError(true);
    } finally {
      setSaving(false);
    }
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      void save();
      return;
    }

    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    if (saving) return;
    if (
      hasLocalDraft &&
      !window.confirm("Abandonner le brouillon local de ce bloc ?")
    ) {
      return;
    }
    cancel();
  };

  const cancel = () => {
    const block = editorRef.current?.closest<HTMLElement>(
      ".editorial-document__block",
    );
    onCancel();
    window.requestAnimationFrame(() => block?.focus({ preventScroll: true }));
  };

  const handleChange = (event: ChangeEvent<HTMLTextAreaElement>) => {
    setUnsupportedRefusal(null);
    setAnnouncement("");
    setAnnouncementIsError(false);
    onChange(event.currentTarget.value);
  };

  const removeUnsupportedValues = () => {
    if (!unsupportedRefusal) return;
    const currentText = editorRef.current?.value ?? value;
    const ranges = unsupportedLiteralRanges(
      currentText,
      unsupportedRefusal.literals,
    );
    onChange(removeRanges(currentText, ranges));
    setUnsupportedRefusal(null);
    setAnnouncement("");
    setAnnouncementIsError(false);
    window.requestAnimationFrame(() => editorRef.current?.focus());
  };

  const askBridgeToRewrite = () => {
    if (!unsupportedRefusal || !onAskBridge) return;
    const values = [
      ...new Set(unsupportedRefusal.literals.map((literal) => literal.value)),
    ];
    const listedValues = values.map((item) => `«${item}»`).join(", ");
    onAskBridge(
      `Réécris ce bloc en t’appuyant uniquement sur les preuves admises pour ce bloc. Retire les valeurs suivantes : ${listedValues}, sauf si chacune est explicitement étayée par une preuve admise. N’ajoute aucune valeur technique non étayée.`,
    );
  };

  const refusalRanges = unsupportedRefusal
    ? unsupportedLiteralRanges(
        unsupportedRefusal.text,
        unsupportedRefusal.literals,
      )
    : [];
  const refusedTextContent: ReactNode[] = [];
  if (unsupportedRefusal) {
    let cursor = 0;
    refusalRanges.forEach((range, index) => {
      if (range.start > cursor) {
        refusedTextContent.push(
          <Fragment key={`text-${index}`}>
            {unsupportedRefusal.text.slice(cursor, range.start)}
          </Fragment>,
        );
      }
      refusedTextContent.push(
        <mark key={`mark-${index}`} aria-label="non étayée">
          {unsupportedRefusal.text.slice(range.start, range.end)}
        </mark>,
      );
      cursor = range.end;
    });
    refusedTextContent.push(
      <Fragment key="text-end">
        {unsupportedRefusal.text.slice(cursor)}
      </Fragment>,
    );
  }

  return (
    <div className="editorial-inline-editor">
      <label className="editorial-inline-editor__label">
        Modifier le texte du bloc
        <textarea
          ref={editorRef}
          aria-label="Texte du bloc"
          value={value}
          rows={6}
          onChange={handleChange}
          onKeyDown={handleKeyDown}
        />
      </label>
      {staleDraft ? (
        <p
          className="editorial-local-draft-stale"
          role="status"
          aria-live="polite"
        >
          La version du document a changé depuis ce brouillon
        </p>
      ) : null}
      {unsupportedRefusal ? (
        <section
          className="editorial-inline-editor__refusal"
          role="alert"
          aria-live="assertive"
          aria-atomic="true"
        >
          <h3>Modification refusée : valeur technique non étayée</h3>
          <p>Valeurs concernées :</p>
          <ul>
            {unsupportedRefusal.literals.map((literal, index) => (
              <li key={`${literal.kind}:${literal.value}:${index}`}>
                <strong>{UNSUPPORTED_LITERAL_LABELS[literal.kind]} :</strong>{" "}
                <code>{literal.value}</code>
              </li>
            ))}
          </ul>
          <h4>Texte refusé</h4>
          <pre aria-label="Texte refusé avec les valeurs non étayées mises en évidence">
            {refusedTextContent}
          </pre>
          <p>
            AutoWork ne publie une valeur technique que si elle figure dans une
            preuve admise pour ce bloc. Ces valeurs ne figurent dans aucune
            preuve admise ; elles ne peuvent pas être ajoutées sans preuve.
          </p>
          <div className="editorial-inline-editor__refusal-actions">
            <button
              className="button"
              type="button"
              onClick={removeUnsupportedValues}
            >
              Retirer ces valeurs du brouillon
            </button>
            {onAskBridge ? (
              <button
                className="button button--secondary"
                type="button"
                onClick={askBridgeToRewrite}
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
          </div>
        </section>
      ) : null}
      <div className="editorial-inline-editor__actions">
        {onSave ? (
          <button
            className="button"
            type="button"
            disabled={saving || staleDraft}
            onClick={() => void save()}
          >
            {saving ? "Enregistrement…" : "Enregistrer"}
          </button>
        ) : null}
        <button
          className="button button--secondary"
          type="button"
          disabled={saving}
          onClick={cancel}
        >
          Annuler
        </button>
      </div>
      <p
        className="editorial-inline-editor__announcement"
        role={announcementIsError ? "alert" : "status"}
        aria-live={announcementIsError ? "assertive" : "polite"}
      >
        {saving ? "Enregistrement…" : announcement}
      </p>
    </div>
  );
}
