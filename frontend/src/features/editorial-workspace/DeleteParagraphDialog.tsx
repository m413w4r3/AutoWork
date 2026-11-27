import { useEffect, useRef } from "react";
import type { KeyboardEvent } from "react";

interface DeleteParagraphDialogProps {
  text: string;
  saving: boolean;
  error: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}

function focusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      'button:not([disabled]), [href], input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((element) => !element.hidden);
}

export function DeleteParagraphDialog({
  text,
  saving,
  error,
  onConfirm,
  onCancel,
}: DeleteParagraphDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    openerRef.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    cancelRef.current?.focus({ preventScroll: true });
    return () => {
      if (dialog.open && typeof dialog.close === "function") dialog.close();
      openerRef.current?.focus?.({ preventScroll: true });
    };
  }, []);

  const handleKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (!saving) onCancel();
      return;
    }
    if (event.key !== "Tab") return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const focusable = focusableElements(dialog);
    const first = focusable[0];
    const last = focusable.at(-1);
    if (!first || !last) return;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  return (
    <div className="editorial-delete-paragraph-dialog-scrim">
      <dialog
        ref={dialogRef}
        className="editorial-delete-paragraph-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="editorial-delete-paragraph-title"
        aria-describedby="editorial-delete-paragraph-description"
        onKeyDown={handleKeyDown}
        onCancel={(event) => {
          event.preventDefault();
          if (!saving) onCancel();
        }}
      >
        <h3 id="editorial-delete-paragraph-title">Supprimer ce paragraphe ?</h3>
        <p id="editorial-delete-paragraph-description">
          Le paragraphe sera retiré du document. L’action est enregistrée dans
          l’historique.
        </p>
        <blockquote className="editorial-delete-paragraph-dialog__text">
          {text}
        </blockquote>
        {error ? (
          <p className="editorial-delete-paragraph-dialog__error" role="alert">
            {error}
          </p>
        ) : null}
        <div className="editorial-delete-paragraph-dialog__actions">
          <button
            className="button button--danger"
            type="button"
            disabled={saving}
            onClick={onConfirm}
          >
            {saving ? "Suppression en cours…" : "Supprimer"}
          </button>
          <button
            ref={cancelRef}
            className="button button--secondary"
            type="button"
            disabled={saving}
            onClick={onCancel}
          >
            Annuler
          </button>
        </div>
        <p
          className="editorial-delete-paragraph-dialog__status"
          role="status"
          aria-live="polite"
        >
          {saving ? "Suppression du paragraphe en cours." : ""}
        </p>
      </dialog>
    </div>
  );
}
