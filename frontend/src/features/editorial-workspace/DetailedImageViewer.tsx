import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";

interface DetailedImageViewerProps {
  src: string;
  alt: string;
  title: string;
  onClose: () => void;
}

export function DetailedImageViewer({
  src,
  alt,
  title,
  onClose,
}: DetailedImageViewerProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const headingId = useId();
  const [fitToViewport, setFitToViewport] = useState(true);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    openerRef.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    closeButtonRef.current?.focus();

    return () => {
      if (dialog.open && typeof dialog.close === "function") dialog.close();
      else dialog.removeAttribute("open");
      openerRef.current?.focus();
    };
  }, []);

  const closeOnEscape = (event: KeyboardEvent<HTMLDialogElement>) => {
    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    onClose();
  };

  return (
    <dialog
      ref={dialogRef}
      className="editorial-image-viewer"
      role="dialog"
      aria-modal="true"
      aria-labelledby={headingId}
      onCancel={(event) => {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }}
      onKeyDown={closeOnEscape}
    >
      <div className="editorial-image-viewer__content">
        <header className="editorial-image-viewer__header">
          <h2 id={headingId}>Aperçu agrandi : {title}</h2>
          <button
            ref={closeButtonRef}
            className="button button--secondary"
            type="button"
            onClick={onClose}
          >
            Fermer
          </button>
        </header>
        <div className="editorial-image-viewer__controls">
          <button
            className="button button--secondary"
            type="button"
            aria-pressed={!fitToViewport}
            onClick={() => setFitToViewport((current) => !current)}
          >
            {fitToViewport ? "Taille réelle" : "Ajuster à la fenêtre"}
          </button>
        </div>
        <div className="editorial-image-viewer__viewport">
          <img
            className={`editorial-image-viewer__image${fitToViewport ? "" : " editorial-image-viewer__image--natural"}`}
            src={src}
            alt={alt}
          />
        </div>
      </div>
    </dialog>
  );
}
