import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";

import {
  editorialFigureThumbnailUrl,
  getEditorialFigureCatalog,
  getEditorialFigurePreview,
  type EditorialFigureCatalogItem,
  type EditorialFigureStatus,
} from "../../api/editorialWorkspace";
import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";
import {
  figureExclusionReason,
  figureSelectionLabel,
  figureSourceLabel,
} from "./replaceFigureContract";
import { DetailedImageViewer } from "./DetailedImageViewer";

const STATUS_LABELS: Record<EditorialFigureStatus, string> = {
  available: "Disponible",
  already_integrated: "Déjà intégrée",
  not_selected: "Non retenue",
  ineligible: "Non éligible",
  file_unavailable: "Fichier indisponible",
  unverified: "Figure non vérifiée",
};

/** One status label: « Déjà intégrée » already carries the reused-figure fact. */
function figureStatusLabel(item: EditorialFigureCatalogItem): string {
  const label = STATUS_LABELS[item.status];
  if (!item.already_used || item.status === "already_integrated") return label;
  return `${label} · Déjà utilisée`;
}

function UnavailableFigureThumbnail({
  altText,
  className,
}: {
  altText: string;
  className: string;
}) {
  return (
    <span
      className={className}
      role="img"
      aria-label={`Aperçu indisponible : ${altText}`}
    >
      <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <circle cx="8.5" cy="9.5" r="1.5" />
        <path d="m21 15-5-5L5 20" />
      </svg>
      <span>Aperçu indisponible</span>
    </span>
  );
}

export interface SourceFigureGalleryProps {
  subjectId: string;
  onClose?: () => void;
  /** `multi` (default) keeps checkboxes; `single` uses one radio selection. */
  mode?: "multi" | "single";
  /** `dialog` (default) is modal; `embedded` renders inside another surface. */
  variant?: "dialog" | "embedded";
  heading?: string;
  selectedFigures?: EditorialFigureCatalogItem[];
  onSelectionChange?: (items: EditorialFigureCatalogItem[]) => void;
  /** Remaining capacity; 0 blocks every new selection with an explanation. */
  selectionLimit?: number;
  /** BRIEF context: already integrated figures and remaining capacity. */
  capacityNote?: string;
  initialFocusRef?: RefObject<HTMLElement | null>;
}

export function SourceFigureGallery({
  subjectId,
  onClose,
  mode = "multi",
  variant = "dialog",
  heading = "Galerie d’images sources",
  selectedFigures,
  onSelectionChange,
  selectionLimit,
  capacityNote,
  initialFocusRef,
}: SourceFigureGalleryProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const previewHeadingRef = useRef<HTMLHeadingElement>(null);
  const headingId = useId();
  const radioGroupName = useId();
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState<EditorialFigureStatus | "">("");
  const [source, setSource] = useState("");
  const [localSelectedFigures, setLocalSelectedFigures] = useState<
    EditorialFigureCatalogItem[]
  >([]);
  const [previewFigureId, setPreviewFigureId] = useState<string | null>(null);
  const [confirmClose, setConfirmClose] = useState(false);
  const [failedThumbnails, setFailedThumbnails] = useState<Set<string>>(
    () => new Set(),
  );
  const [previewImageFailed, setPreviewImageFailed] = useState(false);
  const [imageViewerOpen, setImageViewerOpen] = useState(false);
  const keepSelectionRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (previewFigureId) previewHeadingRef.current?.focus();
  }, [previewFigureId]);

  useEffect(() => {
    if (confirmClose) keepSelectionRef.current?.focus();
  }, [confirmClose]);

  useEffect(() => {
    if (variant !== "dialog") return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    openerRef.current =
      initialFocusRef?.current ??
      (document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null);
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    closeButtonRef.current?.focus();
    return () => {
      if (dialog.open && typeof dialog.close === "function") dialog.close();
      openerRef.current?.focus();
    };
  }, [initialFocusRef, variant]);

  const catalogQuery = useInfiniteQuery({
    queryKey: editorialWorkspaceQueryKeys.figureCatalog(
      subjectId,
      status,
      source,
      search.trim(),
    ),
    queryFn: ({ pageParam }) =>
      getEditorialFigureCatalog(
        subjectId,
        {
          ...(status ? { status } : {}),
          ...(source ? { source } : {}),
          ...(search.trim() ? { q: search.trim() } : {}),
        },
        pageParam,
      ),
    initialPageParam: 0,
    getNextPageParam: (lastPage) =>
      lastPage.offset + lastPage.items.length < lastPage.total
        ? lastPage.offset + lastPage.limit
        : undefined,
  });
  const items = useMemo(
    () => catalogQuery.data?.pages.flatMap((page) => page.items) ?? [],
    [catalogQuery.data],
  );
  const orderedItems = useMemo(() => {
    const available: EditorialFigureCatalogItem[] = [];
    const unavailable: EditorialFigureCatalogItem[] = [];
    for (const item of items) {
      if (item.selectable && !failedThumbnails.has(item.figure_id)) {
        available.push(item);
      } else {
        unavailable.push(item);
      }
    }
    return [...available, ...unavailable];
  }, [failedThumbnails, items]);
  const controlledSelection =
    selectedFigures !== undefined && onSelectionChange !== undefined;
  const currentSelection = controlledSelection
    ? selectedFigures
    : localSelectedFigures;
  const selectedIds = useMemo(
    () => new Set(currentSelection.map((item) => item.figure_id)),
    [currentSelection],
  );
  const firstPage = catalogQuery.data?.pages[0];
  const previewQuery = useQuery({
    queryKey: editorialWorkspaceQueryKeys.figurePreview(
      subjectId,
      previewFigureId ?? "",
    ),
    queryFn: () => getEditorialFigurePreview(subjectId, previewFigureId ?? ""),
    enabled: previewFigureId !== null,
  });

  useEffect(() => {
    const newlyIneligible = new Set(
      items.filter((item) => !item.selectable).map((item) => item.figure_id),
    );
    if (newlyIneligible.size === 0) return;
    const next = currentSelection.filter(
      (item) => !newlyIneligible.has(item.figure_id),
    );
    if (next.length === currentSelection.length) return;
    if (controlledSelection) onSelectionChange(next);
    else setLocalSelectedFigures(next);
  }, [controlledSelection, currentSelection, items, onSelectionChange]);

  useEffect(() => {
    setPreviewImageFailed(false);
  }, [previewFigureId]);

  const commitSelection = (next: EditorialFigureCatalogItem[]) => {
    if (controlledSelection) onSelectionChange(next);
    else setLocalSelectedFigures(next);
  };

  const toggleSelected = (item: EditorialFigureCatalogItem) => {
    if (!item.selectable) return;
    const isSelected = selectedIds.has(item.figure_id);
    if (mode === "single") {
      if (isSelected) return;
      commitSelection([item]);
      return;
    }
    if (
      !isSelected &&
      selectionLimit !== undefined &&
      selectedIds.size >= selectionLimit
    ) {
      return;
    }
    commitSelection(
      isSelected
        ? currentSelection.filter(
            (selectedItem) => selectedItem.figure_id !== item.figure_id,
          )
        : [...currentSelection, item],
    );
  };

  const selectedCount = currentSelection.length;
  const limitReached =
    mode === "multi" &&
    selectionLimit !== undefined &&
    selectedCount >= selectionLimit;
  const limitExplanation =
    mode === "single" || selectionLimit === undefined
      ? null
      : limitReached
        ? `Sélection : ${selectedCount}/${selectionLimit} — le plafond de sélection est atteint. Désélectionnez une image pour en choisir une autre.`
        : `Sélection : ${selectedCount}/${selectionLimit} · cette insertion peut encore ajouter ${selectionLimit - selectedCount} figure${selectionLimit - selectedCount > 1 ? "s" : ""}.`;

  // A dialog-owned implicit selection is lost when the dialog closes without
  // integrating it; controlled galleries keep the parent's selection.
  const discardableSelection =
    variant === "dialog" && !controlledSelection && currentSelection.length > 0;
  const closeNow = () => onClose?.();
  const requestClose = () => {
    if (discardableSelection && !confirmClose) {
      setConfirmClose(true);
      return;
    }
    closeNow();
  };
  const dismissCloseConfirmation = () => setConfirmClose(false);
  const preview = previewQuery.data;

  const content = (
    <div className="editorial-figure-gallery__layout">
      <header className="editorial-figure-gallery__header">
        <div>
          <p className="editorial-figure-gallery__eyebrow">Sources archivées</p>
          <h2 id={headingId}>{heading}</h2>
        </div>
        {onClose ? (
          <button
            ref={closeButtonRef}
            className="button button--secondary"
            type="button"
            onClick={requestClose}
            aria-label="Fermer la galerie d’images sources"
          >
            Fermer
          </button>
        ) : null}
      </header>

      {confirmClose ? (
        <div
          className="editorial-close-confirmation"
          role="alert"
          aria-label="Confirmer la fermeture de la galerie"
        >
          <p>
            Fermer la galerie sans intégrer la sélection ?{" "}
            {figureSelectionLabel(selectedCount)} ser
            {selectedCount > 1 ? "ont" : "a"} perdue
            {selectedCount > 1 ? "s" : ""}.
          </p>
          <button
            ref={keepSelectionRef}
            className="button"
            type="button"
            onClick={dismissCloseConfirmation}
          >
            Continuer la sélection
          </button>
          <button
            className="button button--secondary"
            type="button"
            onClick={closeNow}
          >
            Fermer sans enregistrer
          </button>
        </div>
      ) : null}

      <div className="editorial-figure-gallery__toolbar">
        <label>
          <span>Rechercher dans les figures</span>
          <input
            type="search"
            value={search}
            onChange={(event) => setSearch(event.currentTarget.value)}
            placeholder="Nom, légende, contexte…"
          />
        </label>
        <label>
          <span>Article/source</span>
          <select
            value={source}
            onChange={(event) => setSource(event.currentTarget.value)}
          >
            <option value="">Toutes les sources</option>
            {firstPage?.sources.map((item) => (
              <option key={item.source_id} value={item.source_id}>
                {item.title ?? "Source archivée"}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span>Statut</span>
          <select
            value={status}
            onChange={(event) =>
              setStatus(event.currentTarget.value as EditorialFigureStatus | "")
            }
          >
            <option value="">Tous les statuts</option>
            {Object.entries(STATUS_LABELS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <p className="editorial-figure-gallery__counts" aria-live="polite">
          <span>Disponibles : {firstPage?.available_count ?? 0}</span>
          <span>{figureSelectionLabel(selectedCount)}</span>
        </p>
      </div>

      {limitExplanation ? (
        <p
          id={`${headingId}-limit`}
          className="editorial-figure-gallery__limit"
          role="note"
        >
          {capacityNote ? <span>{capacityNote} </span> : null}
          {limitExplanation}
        </p>
      ) : null}

      {catalogQuery.isPending ? (
        <p className="editorial-figure-gallery__state" role="status">
          Chargement de la galerie…
        </p>
      ) : catalogQuery.isError ? (
        <div className="editorial-figure-gallery__state" role="alert">
          <p>
            {catalogQuery.error.message ||
              "La galerie n’a pas pu être chargée."}
          </p>
          <button
            className="button button--secondary"
            type="button"
            onClick={() => void catalogQuery.refetch()}
          >
            Réessayer la lecture
          </button>
        </div>
      ) : items.length === 0 ? (
        <p className="editorial-figure-gallery__state" role="status">
          {search || status || source
            ? "Aucune figure ne correspond à ces filtres."
            : "Aucune figure disponible dans les sources archivées."}
        </p>
      ) : (
        <>
          <div
            className={`editorial-figure-gallery__content${previewFigureId ? " editorial-figure-gallery__content--with-preview" : ""}`}
          >
            <ul
              className="editorial-figure-gallery__grid"
              aria-label="Figures candidates"
            >
              {orderedItems.map((item) => {
                const isSelected = selectedIds.has(item.figure_id);
                const disabledByLimit = limitReached && !isSelected;
                const exclusionReason = figureExclusionReason(item);
                const descriptions = [
                  exclusionReason ? `figure-exclusion-${item.figure_id}` : null,
                  disabledByLimit ? `${headingId}-limit` : null,
                ].filter((value): value is string => value !== null);
                return (
                  <li key={item.figure_id}>
                    <article
                      className={`editorial-figure-card${isSelected ? " editorial-figure-card--selected" : ""}`}
                    >
                      <div className="editorial-figure-card__image">
                        {failedThumbnails.has(item.figure_id) ? (
                          <UnavailableFigureThumbnail
                            className="editorial-figure-thumbnail-placeholder editorial-figure-card__image-placeholder"
                            altText={item.alt_text ?? item.original_name}
                          />
                        ) : (
                          <img
                            src={editorialFigureThumbnailUrl(
                              subjectId,
                              item.figure_id,
                            )}
                            alt={item.alt_text ?? item.original_name}
                            loading="lazy"
                            onError={() =>
                              setFailedThumbnails((current) =>
                                new Set(current).add(item.figure_id),
                              )
                            }
                          />
                        )}
                      </div>
                      <div className="editorial-figure-card__body">
                        <h3>{item.original_name}</h3>
                        {item.original_caption ? (
                          <p>{item.original_caption}</p>
                        ) : null}
                        <p className="editorial-figure-card__source">
                          {figureSourceLabel(item)}
                        </p>
                        <p
                          className={`editorial-figure-status editorial-figure-status--${item.status}`}
                        >
                          {figureStatusLabel(item)}
                        </p>
                        {exclusionReason ? (
                          <p
                            id={`figure-exclusion-${item.figure_id}`}
                            className="editorial-figure-card__reason"
                          >
                            {exclusionReason}
                          </p>
                        ) : null}
                        <div className="editorial-figure-card__actions">
                          <label className="editorial-figure-card__checkbox">
                            <input
                              type={mode === "single" ? "radio" : "checkbox"}
                              name={
                                mode === "single" ? radioGroupName : undefined
                              }
                              checked={isSelected}
                              disabled={!item.selectable || disabledByLimit}
                              onChange={() => toggleSelected(item)}
                              aria-label={
                                mode === "single"
                                  ? `Choisir ${item.original_name}`
                                  : `Sélectionner ${item.original_name}`
                              }
                              aria-describedby={
                                descriptions.length > 0
                                  ? descriptions.join(" ")
                                  : undefined
                              }
                            />
                            <span>
                              {isSelected
                                ? "Sélectionnée"
                                : mode === "single"
                                  ? "Choisir"
                                  : "Sélectionner"}
                            </span>
                          </label>
                          <button
                            className="button button--secondary"
                            type="button"
                            onClick={() => setPreviewFigureId(item.figure_id)}
                          >
                            Aperçu détaillé
                          </button>
                        </div>
                      </div>
                    </article>
                  </li>
                );
              })}
            </ul>
            {previewFigureId ? (
              <aside
                className="editorial-figure-gallery__preview"
                aria-labelledby="editorial-figure-preview-heading"
                aria-live="polite"
              >
                <div className="editorial-figure-gallery__preview-heading">
                  <h3
                    id="editorial-figure-preview-heading"
                    ref={previewHeadingRef}
                    tabIndex={-1}
                  >
                    Aperçu détaillé
                  </h3>
                  <button
                    className="button button--secondary"
                    type="button"
                    onClick={() => setPreviewFigureId(null)}
                  >
                    Fermer l’aperçu
                  </button>
                </div>
                {previewQuery.isPending ? (
                  <p role="status">Chargement de l’aperçu…</p>
                ) : previewQuery.isError || !preview ? (
                  <p role="alert">L’aperçu détaillé n’est pas disponible.</p>
                ) : (
                  <>
                    {previewImageFailed ? (
                      <UnavailableFigureThumbnail
                        className="editorial-figure-thumbnail-placeholder editorial-figure-gallery__preview-placeholder"
                        altText={preview.alt_text ?? preview.original_name}
                      />
                    ) : (
                      <button
                        className="button button--secondary editorial-figure-gallery__preview-enlarge"
                        type="button"
                        aria-label={`Agrandir l’image : ${preview.original_name}`}
                        onClick={() => setImageViewerOpen(true)}
                      >
                        <img
                          className="editorial-figure-gallery__preview-image"
                          src={preview.preview_image_url}
                          alt={preview.alt_text ?? preview.original_name}
                          onError={() => setPreviewImageFailed(true)}
                        />
                        <span>Agrandir</span>
                      </button>
                    )}
                    {imageViewerOpen && !previewImageFailed ? (
                      <DetailedImageViewer
                        src={preview.preview_image_url}
                        alt={preview.alt_text ?? preview.original_name}
                        title={preview.original_name}
                        onClose={() => setImageViewerOpen(false)}
                      />
                    ) : null}
                    <h4>{preview.original_name}</h4>
                    {preview.original_caption ? (
                      <p>{preview.original_caption}</p>
                    ) : null}
                    <p>{figureSourceLabel(preview)}</p>
                    <p>
                      {preview.page ? `Page ${preview.page}` : null}
                      {preview.page && preview.section ? " · " : ""}
                      {preview.section ?? ""}
                    </p>
                    {preview.width && preview.height ? (
                      <p>
                        {preview.width} × {preview.height} px
                        {preview.mime_type ? ` · ${preview.mime_type}` : ""}
                      </p>
                    ) : null}
                    <p
                      className={`editorial-figure-status editorial-figure-status--${preview.status}`}
                    >
                      {figureStatusLabel(preview)}
                    </p>
                    {figureExclusionReason(preview) ? (
                      <p>{figureExclusionReason(preview)}</p>
                    ) : null}
                    {preview.context_before ? (
                      <blockquote>{preview.context_before}</blockquote>
                    ) : null}
                    {preview.context_after ? (
                      <blockquote>{preview.context_after}</blockquote>
                    ) : null}
                  </>
                )}
              </aside>
            ) : null}
          </div>
          {catalogQuery.hasNextPage ? (
            <button
              className="button button--secondary editorial-figure-gallery__more"
              type="button"
              disabled={catalogQuery.isFetchingNextPage}
              onClick={() => void catalogQuery.fetchNextPage()}
            >
              {catalogQuery.isFetchingNextPage
                ? "Chargement…"
                : "Afficher plus"}
            </button>
          ) : null}
        </>
      )}
    </div>
  );

  if (variant === "embedded") {
    return (
      <section
        className="editorial-figure-gallery editorial-gallery-embedded"
        role="region"
        aria-labelledby={headingId}
      >
        {content}
      </section>
    );
  }

  return (
    <dialog
      ref={dialogRef}
      className="editorial-figure-gallery"
      aria-labelledby={headingId}
      aria-modal="true"
      onCancel={(event) => {
        event.preventDefault();
        if (confirmClose) dismissCloseConfirmation();
        else requestClose();
      }}
      onKeyDown={(event) => {
        if (event.key !== "Escape") return;
        if (confirmClose) dismissCloseConfirmation();
        else requestClose();
      }}
      onClick={(event) => {
        if (event.target !== event.currentTarget) return;
        if (confirmClose) dismissCloseConfirmation();
        else requestClose();
      }}
    >
      {content}
    </dialog>
  );
}
