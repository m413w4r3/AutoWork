import { useState } from "react";
import type { FormEvent } from "react";

import { ApiError } from "../../api/editions";
import {
  EditorialManualInsertParagraphApiError,
  type EditorialManualInsertParagraphPosition,
  type EditorialWorkspaceBlock,
} from "../../api/editorialWorkspace";
import { AdmittedEvidencePicker } from "./AdmittedEvidencePicker";
import type { AdmittedEvidence } from "./insertionEvidence";
import { insertParagraphPositionsFor } from "./insertParagraphPositions";
import type { InsertEditorialParagraphInput } from "./useInsertEditorialParagraph";
import { unsupportedLiteralLabel } from "./unsupportedLiteralLabel";

interface InsertParagraphFormProps {
  block: EditorialWorkspaceBlock;
  snapshotId: string;
  admittedEvidence: AdmittedEvidence[];
  onInsert: (input: InsertEditorialParagraphInput) => Promise<unknown>;
}

export function InsertParagraphForm({
  block,
  snapshotId,
  admittedEvidence,
  onInsert,
}: InsertParagraphFormProps) {
  const positions = insertParagraphPositionsFor(block);
  const defaultPosition =
    positions.find((option) => option.value === "after") ?? positions[0];
  const [open, setOpen] = useState(false);
  const [position, setPosition] =
    useState<EditorialManualInsertParagraphPosition>(
      defaultPosition?.value ?? "after",
    );
  const [text, setText] = useState("");
  const [selectedIdentities, setSelectedIdentities] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null);
  const [unsupportedLiterals, setUnsupportedLiterals] = useState<
    EditorialManualInsertParagraphApiError["unsupported_literals"]
  >([]);
  const selectedEvidence = admittedEvidence.filter((item) =>
    selectedIdentities.includes(item.identity),
  );

  if (positions.length === 0) return null;

  const resetAndClose = () => {
    setOpen(false);
    setText("");
    setSelectedIdentities([]);
    setErrorMessage(null);
    setErrorCode(null);
    setUnsupportedLiterals([]);
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (
      saving ||
      !text.trim() ||
      selectedEvidence.length === 0 ||
      !positions.some((option) => option.value === position)
    ) {
      return;
    }

    setSaving(true);
    setErrorMessage(null);
    setErrorCode(null);
    setUnsupportedLiterals([]);
    try {
      await onInsert({
        occurrenceId: block.block_id,
        snapshotId,
        position,
        text,
        evidenceRefs: selectedEvidence.map((item) => item.reference),
      });
      resetAndClose();
    } catch (error) {
      setErrorMessage(
        error instanceof Error
          ? error.message
          : "L’ajout du paragraphe a échoué.",
      );
      setErrorCode(error instanceof ApiError ? error.code : null);
      if (error instanceof EditorialManualInsertParagraphApiError) {
        setUnsupportedLiterals(error.unsupported_literals);
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="editorial-insert-paragraph">
      <button
        className="button button--secondary"
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((current) => !current)}
      >
        {open ? "Masquer le formulaire" : "Ajouter un paragraphe"}
      </button>
      {open && (
        <section
          className="editorial-insert-paragraph__panel"
          aria-label="Ajouter un paragraphe"
        >
          <form onSubmit={(event) => void handleSubmit(event)}>
            <label>
              Emplacement
              <select
                aria-label="Emplacement du nouveau paragraphe"
                value={position}
                disabled={saving}
                onChange={(event) =>
                  setPosition(
                    event.currentTarget
                      .value as EditorialManualInsertParagraphPosition,
                  )
                }
              >
                {positions.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Texte du nouveau paragraphe
              <textarea
                aria-label="Texte du nouveau paragraphe"
                rows={5}
                autoFocus
                value={text}
                disabled={saving}
                onChange={(event) => {
                  setText(event.currentTarget.value);
                  setErrorMessage(null);
                  setErrorCode(null);
                  setUnsupportedLiterals([]);
                }}
              />
            </label>
            <p>
              Un nouveau paragraphe doit s’appuyer sur au moins une preuve
              admise ; toute valeur technique du texte doit figurer dans les
              preuves choisies.
            </p>
            <AdmittedEvidencePicker
              className="editorial-insert-paragraph__evidence"
              aria-label="Preuves admises pour le nouveau paragraphe"
              legend="Choisir au moins une preuve admise"
              admitted={admittedEvidence}
              selectedIdentities={selectedIdentities}
              onToggle={(identity, checked) => {
                setSelectedIdentities((current) =>
                  checked
                    ? [...new Set([...current, identity])]
                    : current.filter((item) => item !== identity),
                );
                setErrorMessage(null);
                setErrorCode(null);
                setUnsupportedLiterals([]);
              }}
            />
            {selectedEvidence.length > 0 ? (
              <ul
                className="editorial-inline-editor__evidence-chips"
                aria-label="Preuves jointes au nouveau paragraphe"
              >
                {selectedEvidence.map((item) => (
                  <li key={item.identity}>
                    <span>{item.label}</span>
                    <button
                      className="button button--secondary"
                      type="button"
                      disabled={saving}
                      aria-label={`Retirer la preuve ${item.label}`}
                      onClick={() =>
                        setSelectedIdentities((current) =>
                          current.filter(
                            (identity) => identity !== item.identity,
                          ),
                        )
                      }
                    >
                      Retirer
                    </button>
                  </li>
                ))}
              </ul>
            ) : null}
            {errorMessage ? (
              <div
                className="editorial-insert-paragraph__error"
                role="alert"
                aria-live="assertive"
              >
                <p>{errorMessage}</p>
                {errorCode === "manual_edit_stale" ? (
                  <p>Actualisez l’atelier avant de réessayer.</p>
                ) : null}
                {unsupportedLiterals.length > 0 ? (
                  <>
                    <p>Valeurs non étayées :</p>
                    <ul>
                      {unsupportedLiterals.map((literal, index) => (
                        <li key={`${literal.kind}:${literal.value}:${index}`}>
                          <strong>
                            {unsupportedLiteralLabel(literal.kind)} :
                          </strong>{" "}
                          <code>{literal.value}</code>
                        </li>
                      ))}
                    </ul>
                  </>
                ) : null}
              </div>
            ) : null}
            <div className="editorial-insert-paragraph__actions">
              <button
                className="button"
                type="submit"
                disabled={
                  saving || !text.trim() || selectedEvidence.length === 0
                }
              >
                {saving ? "Ajout en cours…" : "Ajouter le paragraphe"}
              </button>
              <button
                className="button button--secondary"
                type="button"
                disabled={saving}
                onClick={resetAndClose}
              >
                Annuler
              </button>
            </div>
          </form>
        </section>
      )}
    </div>
  );
}
