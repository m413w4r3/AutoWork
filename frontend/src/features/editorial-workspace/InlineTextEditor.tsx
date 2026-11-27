import { Fragment, useEffect, useRef, useState } from "react";
import type { ChangeEvent, KeyboardEvent, ReactNode } from "react";

import { ApiError } from "../../api/editions";
import {
  EditorialManualEditApiError,
  isEditorialManualOverrideErrorCode,
  type EditorialEvidenceReference,
  type EditorialManualEditSaveOptions,
  type EditorialManualEditOperation,
  type EditorialManualUnsupportedOverride,
  type EditorialUnsupportedLiteral,
} from "../../api/editorialWorkspace";
import { AdmittedEvidencePicker } from "./AdmittedEvidencePicker";
import type { AdmittedEvidence } from "./insertionEvidence";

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
  onSave?: (
    blockId: string,
    value: string,
    saveOptions?: EditorialEvidenceReference[] | EditorialManualEditSaveOptions,
  ) => void | Promise<number | void>;
  onAskBridge?: (message: string) => void;
  onShowSources?: () => void;
  editOperation?: EditorialManualEditOperation | null;
  admittedEvidence?: AdmittedEvidence[];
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
  editOperation,
  admittedEvidence = [],
}: InlineTextEditorProps) {
  const editorRef = useRef<HTMLTextAreaElement>(null);
  const [saving, setSaving] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  const [announcementIsError, setAnnouncementIsError] = useState(false);
  const [unsupportedRefusal, setUnsupportedRefusal] =
    useState<UnsupportedLiteralRefusal | null>(null);
  const [overrideFormOpen, setOverrideFormOpen] = useState(false);
  const [overrideReason, setOverrideReason] = useState("");
  const [confirmedOverrideLiterals, setConfirmedOverrideLiterals] = useState<
    string[]
  >([]);
  const [evidencePickerOpen, setEvidencePickerOpen] = useState(false);
  const [selectedEvidenceIdentities, setSelectedEvidenceIdentities] = useState<
    string[]
  >([]);
  const selectedEvidence = admittedEvidence.filter((item) =>
    selectedEvidenceIdentities.includes(item.identity),
  );

  useEffect(() => {
    const editor = editorRef.current;
    if (!editor) return;
    editor.focus();
    editor.setSelectionRange(editor.value.length, editor.value.length);
  }, []);

  const save = async (
    evidenceRefs?: EditorialEvidenceReference[],
    unsupportedOverride?: EditorialManualUnsupportedOverride,
  ) => {
    if (staleDraft) return;
    if (!onSave) {
      setAnnouncement(
        "L’enregistrement serveur sera disponible dans une prochaine étape. Le brouillon reste en mémoire.",
      );
      return;
    }
    if (saving) return;

    const previousRefusal = unsupportedRefusal;
    const submittedText = editorRef.current?.value ?? value;
    const block = editorRef.current?.closest<HTMLElement>(
      ".editorial-document__block",
    );
    setSaving(true);
    setAnnouncement("");
    setAnnouncementIsError(false);
    if (!unsupportedOverride) setUnsupportedRefusal(null);
    try {
      if (unsupportedOverride !== undefined) {
        await onSave(blockId, submittedText, { unsupportedOverride });
      } else if (evidenceRefs === undefined) {
        await onSave(blockId, submittedText);
      } else {
        await onSave(blockId, submittedText, evidenceRefs);
      }
      window.requestAnimationFrame(() => block?.focus({ preventScroll: true }));
    } catch (error) {
      if (
        error instanceof ApiError &&
        error.code === "manual_edit_evidence_not_admitted" &&
        previousRefusal
      ) {
        setSelectedEvidenceIdentities([]);
        setEvidencePickerOpen(true);
        setUnsupportedRefusal(previousRefusal);
        setAnnouncement(error.message);
        setAnnouncementIsError(true);
        return;
      }
      if (
        error instanceof EditorialManualEditApiError &&
        error.code === "manual_edit_new_fact_unadmitted" &&
        error.unsupported_literals.length > 0 &&
        editorRef.current?.value === submittedText
      ) {
        setUnsupportedRefusal({
          text: submittedText,
          literals: error.unsupported_literals,
        });
        setAnnouncement("");
        setAnnouncementIsError(false);
        return;
      }
      if (
        error instanceof EditorialManualEditApiError &&
        isEditorialManualOverrideErrorCode(error.code)
      ) {
        if (error.code === "manual_edit_override_mismatch") {
          if (error.unsupported_literals.length > 0) {
            setUnsupportedRefusal({
              text: submittedText,
              literals: error.unsupported_literals,
            });
          }
          setConfirmedOverrideLiterals([]);
          setAnnouncement(
            error.unsupported_literals.length > 0
              ? `${error.message} Vérifiez les valeurs actualisées et confirmez-les à nouveau. Le brouillon local est conservé.`
              : `${error.message} La liste actualisée est indisponible ; le brouillon local est conservé.`,
          );
          setAnnouncementIsError(true);
          return;
        }
        if (error.code === "manual_edit_override_unneeded") {
          setUnsupportedRefusal(null);
          setOverrideFormOpen(false);
          setConfirmedOverrideLiterals([]);
          setAnnouncement(
            `${error.message} Le brouillon est conservé. Réessayez avec « Enregistrer » sans dérogation.`,
          );
          setAnnouncementIsError(false);
          return;
        }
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
    setOverrideFormOpen(false);
    setConfirmedOverrideLiterals([]);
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
    setSelectedEvidenceIdentities([]);
    setEvidencePickerOpen(false);
    setUnsupportedRefusal(null);
    setOverrideFormOpen(false);
    setOverrideReason("");
    setConfirmedOverrideLiterals([]);
    setAnnouncement("");
    setAnnouncementIsError(false);
    window.requestAnimationFrame(() => editorRef.current?.focus());
  };

  const toggleEvidence = (identity: string, checked: boolean) => {
    setSelectedEvidenceIdentities((current) =>
      checked
        ? [...new Set([...current, identity])]
        : current.filter((item) => item !== identity),
    );
  };

  const removeEvidence = (identity: string) => {
    setSelectedEvidenceIdentities((current) =>
      current.filter((item) => item !== identity),
    );
  };

  const confirmUnsupportedOverride = (literal: EditorialUnsupportedLiteral) => {
    const identity = JSON.stringify([literal.kind, literal.value]);
    setConfirmedOverrideLiterals((current) =>
      current.includes(identity)
        ? current.filter((item) => item !== identity)
        : [...current, identity],
    );
  };

  const overrideLiterals = unsupportedRefusal?.literals ?? [];
  const allOverrideLiteralsConfirmed =
    overrideLiterals.length > 0 &&
    overrideLiterals.every((literal) =>
      confirmedOverrideLiterals.includes(
        JSON.stringify([literal.kind, literal.value]),
      ),
    );
  const overrideReasonValid =
    overrideReason.trim().length >= 20 && overrideReason.length <= 1000;

  const saveWithUnsupportedOverride = () => {
    if (
      !unsupportedRefusal ||
      !allOverrideLiteralsConfirmed ||
      !overrideReasonValid ||
      saving
    ) {
      return;
    }
    void save(undefined, {
      reason: overrideReason,
      literals: unsupportedRefusal.literals.map(({ kind, value }) => ({
        kind,
        value,
      })),
    });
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
            {editOperation === "rewrite_paragraph" ? (
              <button
                className="button button--secondary"
                type="button"
                aria-expanded={evidencePickerOpen}
                onClick={() => setEvidencePickerOpen((open) => !open)}
              >
                Joindre une preuve admise
              </button>
            ) : null}
            <button
              className="button button--secondary editorial-inline-editor__override-action"
              type="button"
              aria-expanded={overrideFormOpen}
              disabled={saving || staleDraft}
              onClick={() => {
                setOverrideFormOpen((open) => !open);
                setConfirmedOverrideLiterals([]);
                setOverrideReason("");
                setAnnouncement("");
                setAnnouncementIsError(false);
              }}
            >
              Enregistrer avec une dérogation tracée…
            </button>
          </div>
          {overrideFormOpen ? (
            <div className="editorial-inline-editor__override-form">
              <p>
                Vous allez publier ces valeurs sans preuve admise. AutoWork ne
                les ajoutera PAS aux preuves : la dérogation est enregistrée
                (auteur, motif, valeurs exactes) dans l’historique du document.
              </p>
              <fieldset disabled={saving}>
                <legend>Confirmer chaque valeur non étayée</legend>
                <ul>
                  {overrideLiterals.map((literal, index) => {
                    const identity = JSON.stringify([
                      literal.kind,
                      literal.value,
                    ]);
                    return (
                      <li key={`${literal.kind}:${literal.value}:${index}`}>
                        <strong>
                          {UNSUPPORTED_LITERAL_LABELS[literal.kind]} :
                        </strong>{" "}
                        <code>{literal.value}</code>
                        <label>
                          <input
                            type="checkbox"
                            required
                            checked={confirmedOverrideLiterals.includes(
                              identity,
                            )}
                            onChange={() => confirmUnsupportedOverride(literal)}
                          />
                          Je confirme cette valeur
                        </label>
                      </li>
                    );
                  })}
                </ul>
              </fieldset>
              <label>
                Motif de la dérogation
                <textarea
                  aria-label="Motif de la dérogation"
                  required
                  minLength={20}
                  maxLength={1000}
                  rows={4}
                  value={overrideReason}
                  onChange={(event) =>
                    setOverrideReason(event.currentTarget.value)
                  }
                />
              </label>
              <p
                className="editorial-inline-editor__override-counter"
                aria-live="polite"
              >
                {overrideReason.length} / 1000 caractères (20 minimum)
              </p>
              <div className="editorial-inline-editor__override-actions">
                <button
                  className="button button--danger"
                  type="button"
                  disabled={
                    saving ||
                    staleDraft ||
                    !allOverrideLiteralsConfirmed ||
                    !overrideReasonValid
                  }
                  onClick={saveWithUnsupportedOverride}
                >
                  {saving
                    ? "Enregistrement avec dérogation…"
                    : "Enregistrer avec dérogation"}
                </button>
                <button
                  className="button button--secondary"
                  type="button"
                  disabled={saving}
                  onClick={() => {
                    setOverrideFormOpen(false);
                    setConfirmedOverrideLiterals([]);
                    setOverrideReason("");
                  }}
                >
                  Annuler
                </button>
              </div>
            </div>
          ) : null}
          {editOperation === "rewrite_paragraph" && evidencePickerOpen ? (
            <div className="editorial-inline-editor__evidence-picker">
              <p>
                La preuve jointe sera rattachée au paragraphe ; la valeur n’est
                acceptée que si elle figure dans la preuve choisie.
              </p>
              <AdmittedEvidencePicker
                className="editorial-inline-editor__evidence"
                aria-label="Preuves admises pour le paragraphe"
                legend="Choisir une ou plusieurs preuves admises"
                admitted={admittedEvidence}
                selectedIdentities={selectedEvidenceIdentities}
                onToggle={toggleEvidence}
              />
              {selectedEvidence.length > 0 ? (
                <ul
                  className="editorial-inline-editor__evidence-chips"
                  aria-label="Preuves jointes"
                >
                  {selectedEvidence.map((item) => (
                    <li key={item.identity}>
                      <span>{item.label}</span>
                      <button
                        className="button button--secondary"
                        type="button"
                        disabled={saving}
                        aria-label={`Retirer la preuve ${item.label}`}
                        onClick={() => removeEvidence(item.identity)}
                      >
                        Retirer
                      </button>
                    </li>
                  ))}
                </ul>
              ) : null}
              <button
                className="button"
                type="button"
                disabled={saving || selectedEvidence.length === 0}
                onClick={() =>
                  void save(selectedEvidence.map((item) => item.reference))
                }
              >
                Réessayer avec ces preuves
              </button>
            </div>
          ) : null}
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
