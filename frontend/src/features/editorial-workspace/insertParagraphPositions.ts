import type {
  EditorialManualInsertParagraphPosition,
  EditorialWorkspaceBlock,
} from "../../api/editorialWorkspace";

export interface InsertParagraphPositionOption {
  value: EditorialManualInsertParagraphPosition;
  label: string;
}

const BEFORE_AND_AFTER: InsertParagraphPositionOption[] = [
  { value: "before", label: "Avant ce paragraphe" },
  { value: "after", label: "Après ce paragraphe" },
];

const END_OF_SECTION: InsertParagraphPositionOption = {
  value: "end",
  label: "À la fin de la section",
};

/** Mirrors the server's insert-paragraph anchor-kind contract. */
export function insertParagraphPositionsFor(
  block: EditorialWorkspaceBlock,
): InsertParagraphPositionOption[] {
  if (!block.allowed_operations.includes("insert_paragraph")) return [];

  if (block.kind === "paragraph") return BEFORE_AND_AFTER;
  if (block.kind === "lead_paragraph") {
    return [...BEFORE_AND_AFTER, END_OF_SECTION];
  }
  if (block.kind === "section_heading") return [END_OF_SECTION];
  return [];
}
