import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import type { KeyboardEvent } from "react";

import {
  editorialFigureThumbnailUrl,
  type EditorialFigureCatalogItem,
  type EditorialProposalState,
  type EditorialWorkspaceBlock,
  type EditorialWorkspaceSnapshot,
} from "../../api/editorialWorkspace";
import { DetailedImageViewer } from "./DetailedImageViewer";
import { FigureInsertionPanel } from "./FigureInsertionPanel";
import {
  canInsertAfter,
  insertionUnavailableReason,
  isInsertionAnchor,
} from "./insertionOperations";
import { figureExclusionReason } from "./replaceFigureContract";

interface FigureInsertionDialogProps {
  subjectId: string;
  snapshot: EditorialWorkspaceSnapshot;
  figure: EditorialFigureCatalogItem;
  preferredBlockId?: string | null;
  onClose: () => void;
  onRefresh: () => void;
}

type InsertionStep = "placement" | "proposal";

function focusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      'button:not([disabled]), [href], input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  ).filter((element) => !element.hidden);
}

function paragraphExcerpt(block: EditorialWorkspaceBlock): string {
  const text = block.text?.trim() ?? "";
  if (!text) return "Paragraphe sans texte.";
  return text.length > 140 ? `${text.slice(0, 140).trimEnd()}…` : text;
}

function sectionHeading(
  block: EditorialWorkspaceBlock,
  snapshot: EditorialWorkspaceSnapshot,
): string {
  const blocksById = new Map(
    snapshot.blocks.map((candidate) => [candidate.block_id, candidate]),
  );
  const outlineById = new Map(
    snapshot.document_outline.map((node) => [node.block_id, node.label]),
  );
  const visited = new Set<string>();
  let parentId = block.parent_block_id;

  while (parentId && !visited.has(parentId)) {
    visited.add(parentId);
    const parent = blocksById.get(parentId);
    if (!parent) break;
    if (parent.kind === "section_heading") {
      return (
        outlineById.get(parent.block_id)?.trim() ||
        parent.text?.trim() ||
        "Section"
      );
    }
    parentId = parent.parent_block_id;
  }

  const precedingHeading = snapshot.blocks
    .filter(
      (candidate) =>
        candidate.kind === "section_heading" &&
        candidate.position <= block.position,
    )
    .sort((left, right) => left.position - right.position)
    .at(-1);
  if (precedingHeading) {
    return (
      outlineById.get(precedingHeading.block_id)?.trim() ||
      precedingHeading.text?.trim() ||
      "Section"
    );
  }
  return block.kind === "lead_paragraph" ? "Chapeau" : "Document";
}

function searchValue(value: string): string {
  return value.trim().toLocaleLowerCase();
}

export function FigureInsertionDialog({
  subjectId,
  snapshot,
  figure,
  preferredBlockId,
  onClose,
  onRefresh,
}: FigureInsertionDialogProps) {
  const headingId = useId();
  const searchId = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const changePlacementRef = useRef<HTMLButtonElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const preferredAnchorRef = useRef<HTMLButtonElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const refreshAfterAcceptanceRef = useRef(false);
  const [search, setSearch] = useState("");
  const [step, setStep] = useState<InsertionStep>("placement");
  const [selectedBlockId, setSelectedBlockId] = useState<string | null>(() =>
    preferredBlockId &&
    snapshot.blocks.some(
      (block) =>
        block.block_id === preferredBlockId &&
        block.kind !== "section_heading" &&
        block.revision_status === "ready" &&
        block.allowed_operations.includes("create_source_figure") &&
        isInsertionAnchor(block),
    )
      ? preferredBlockId
      : null,
  );
  const [accepted, setAccepted] = useState(false);
  const [imageViewerOpen, setImageViewerOpen] = useState(false);

  const capabilities = useMemo(
    () => ({
      read_only:
        snapshot.capabilities.read_only_reason != null ||
        snapshot.publication_kind === null,
      can_add_enrichment: snapshot.capabilities.can_add_enrichment,
    }),
    [
      snapshot.capabilities.can_add_enrichment,
      snapshot.capabilities.read_only_reason,
      snapshot.publication_kind,
    ],
  );
  const eligibleAnchors = useMemo(
    () =>
      snapshot.blocks.filter(
        (block) =>
          isInsertionAnchor(block) &&
          block.revision_status === "ready" &&
          block.allowed_operations.includes("create_source_figure"),
      ),
    [snapshot.blocks],
  );
  const selectedBlock =
    eligibleAnchors.find((block) => block.block_id === selectedBlockId) ?? null;
  const normalizedSearch = searchValue(search);
  const visibleAnchors = eligibleAnchors.filter((block) => {
    if (!normalizedSearch) return true;
    const searchable = searchValue(
      `${sectionHeading(block, snapshot)} ${block.text ?? ""}`,
    );
    return searchable.includes(normalizedSearch);
  });
  const thumbnailUrl = editorialFigureThumbnailUrl(subjectId, figure.figure_id);
  const imageAlt = figure.alt_text?.trim() || figure.original_name;
  const insertionAllowed = Boolean(
    figure.selectable &&
    selectedBlock &&
    selectedBlock.allowed_operations.includes("create_source_figure") &&
    canInsertAfter(selectedBlock, capabilities),
  );
  const insertionUnavailable = selectedBlock
    ? insertionUnavailableReason(selectedBlock, capabilities)
    : null;

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    openerRef.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    (searchInputRef.current ?? closeButtonRef.current)?.focus({
      preventScroll: true,
    });
    return () => {
      if (dialog.open && typeof dialog.close === "function") dialog.close();
      else dialog.removeAttribute("open");
      openerRef.current?.focus({ preventScroll: true });
    };
  }, []);

  useEffect(() => {
    const focusTarget =
      step === "proposal"
        ? changePlacementRef.current
        : (searchInputRef.current ?? closeButtonRef.current);
    focusTarget?.focus({ preventScroll: true });
  }, [step]);

  useEffect(() => {
    if (preferredBlockId !== selectedBlockId) return;
    preferredAnchorRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [preferredBlockId, search, selectedBlockId, visibleAnchors.length]);

  useEffect(() => {
    if (accepted) closeButtonRef.current?.focus({ preventScroll: true });
  }, [accepted]);

  const handleProposalStateChange = useCallback(
    (state: EditorialProposalState) => {
      if (state !== "accepted" || refreshAfterAcceptanceRef.current) return;
      refreshAfterAcceptanceRef.current = true;
      setAccepted(true);
      onRefresh();
    },
    [onRefresh],
  );

  const handleKeyDown = (event: KeyboardEvent<HTMLDialogElement>) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose();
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
    <dialog
      ref={dialogRef}
      className="editorial-figure-insertion-dialog"
      role="dialog"
      aria-modal="true"
      aria-labelledby={headingId}
      onKeyDown={handleKeyDown}
      onCancel={(event) => {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }}
    >
      <div className="editorial-figure-insertion-dialog__content">
        <header className="editorial-figure-insertion-dialog__header">
          <h2 id={headingId}>Insérer dans le document</h2>
          <button
            ref={closeButtonRef}
            className="button button--secondary"
            type="button"
            onClick={onClose}
          >
            Fermer
          </button>
        </header>

        {accepted ? (
          <p
            className="editorial-figure-insertion-dialog__confirmation"
            role="status"
          >
            La figure a été ajoutée au document.
          </p>
        ) : (
          <>
            <section
              className="editorial-figure-insertion-dialog__preview"
              aria-label="Aperçu de l’image à insérer"
            >
              <figure>
                <img src={thumbnailUrl} alt={imageAlt} />
                <figcaption>{figure.original_name}</figcaption>
              </figure>
              <button
                className="button button--secondary"
                type="button"
                onClick={() => setImageViewerOpen(true)}
              >
                Agrandir
              </button>
            </section>
            {imageViewerOpen ? (
              <DetailedImageViewer
                src={thumbnailUrl}
                alt={imageAlt}
                title={figure.original_name}
                onClose={() => setImageViewerOpen(false)}
              />
            ) : null}

            {!figure.selectable ? (
              <p
                className="editorial-figure-insertion-dialog__exclusion"
                role="alert"
              >
                {figure.exclusion_reason?.trim() ||
                  figureExclusionReason(figure) ||
                  "Cette image ne peut pas être insérée."}
              </p>
            ) : eligibleAnchors.length === 0 ? (
              <>
                <h3>Où insérer cette image ?</h3>
                <p className="editorial-figure-insertion-dialog__empty">
                  Aucun paragraphe de ce document n’accepte l’insertion d’image.
                </p>
              </>
            ) : step === "placement" ? (
              <section
                className="editorial-figure-insertion-dialog__placement"
                aria-labelledby={`${headingId}-placement`}
              >
                <h3 id={`${headingId}-placement`}>Où insérer cette image ?</h3>
                <label htmlFor={searchId}>Rechercher un paragraphe</label>
                <input
                  ref={searchInputRef}
                  id={searchId}
                  type="search"
                  value={search}
                  onChange={(event) => setSearch(event.currentTarget.value)}
                />
                {visibleAnchors.length === 0 ? (
                  <p className="editorial-figure-insertion-dialog__empty">
                    Aucun paragraphe ne correspond à cette recherche.
                  </p>
                ) : (
                  <ul className="editorial-figure-insertion-dialog__anchors">
                    {visibleAnchors.map((block) => {
                      const selected = block.block_id === selectedBlockId;
                      return (
                        <li key={block.block_id}>
                          <button
                            ref={
                              block.block_id === preferredBlockId
                                ? preferredAnchorRef
                                : undefined
                            }
                            className="editorial-figure-insertion-dialog__anchor"
                            type="button"
                            aria-pressed={selected}
                            onClick={() => setSelectedBlockId(block.block_id)}
                          >
                            <span className="editorial-figure-insertion-dialog__anchor-context">
                              {sectionHeading(block, snapshot)}
                            </span>
                            <span>{paragraphExcerpt(block)}</span>
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                )}
                {selectedBlock ? (
                  <p
                    className="editorial-figure-insertion-dialog__selected"
                    role="status"
                  >
                    Emplacement choisi :{" "}
                    {sectionHeading(selectedBlock, snapshot)}
                  </p>
                ) : null}
                <p className="editorial-figure-insertion-dialog__reminder">
                  L’image sera insérée après le paragraphe choisi et pourra être
                  déplacée plus tard.
                </p>
                {insertionUnavailable ? (
                  <p
                    className="editorial-figure-insertion-dialog__unavailable"
                    role="note"
                  >
                    {insertionUnavailable}
                  </p>
                ) : null}
                <div className="editorial-figure-insertion-dialog__actions">
                  <button
                    className="button"
                    type="button"
                    disabled={!selectedBlock || !insertionAllowed}
                    onClick={() => setStep("proposal")}
                  >
                    Choisir ce paragraphe
                  </button>
                </div>
              </section>
            ) : selectedBlock ? (
              <section
                className="editorial-figure-insertion-dialog__proposal-step"
                aria-label="Légende et proposition d’insertion"
              >
                <button
                  ref={changePlacementRef}
                  className="editorial-figure-insertion-dialog__change-placement"
                  type="button"
                  onClick={() => setStep("placement")}
                >
                  Changer d’emplacement
                </button>
                <FigureInsertionPanel
                  subjectId={subjectId}
                  snapshot={snapshot}
                  block={selectedBlock}
                  canCreateFigure={insertionAllowed}
                  onClose={onClose}
                  onRefresh={onRefresh}
                  onProposalStateChange={handleProposalStateChange}
                  initialSelectedFigures={[figure]}
                  initialGalleryOpen={false}
                />
              </section>
            ) : null}
          </>
        )}
      </div>
    </dialog>
  );
}
