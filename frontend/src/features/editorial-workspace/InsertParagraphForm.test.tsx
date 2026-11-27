import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import {
  EditorialManualInsertParagraphApiError,
  type EditorialEvidenceReference,
  type EditorialWorkspaceBlock,
} from "../../api/editorialWorkspace";
import { InsertParagraphForm } from "./InsertParagraphForm";

const evidenceReference: EditorialEvidenceReference = {
  source_document_id: "source-1",
  kind: "fact",
  evidence_key: "a".repeat(64),
  source_title: "Rapport synthétique",
  passage: "Le fait cité est observé.",
};

function block(
  kind: EditorialWorkspaceBlock["kind"] = "paragraph",
  allowedOperations: string[] = ["insert_paragraph"],
): EditorialWorkspaceBlock {
  return {
    block_id: "block-1",
    kind,
    parent_block_id: null,
    position: 0,
    text: "Paragraphe actuel.",
    evidence_refs: [evidenceReference],
    chart: null,
    revision_target: { block_id: "block-1", legacy_target_id: null },
    before_hash: "b".repeat(64),
    allowed_operations: allowedOperations,
    revision_status: "ready",
  };
}

function renderForm(
  options: {
    target?: EditorialWorkspaceBlock;
    onInsert?: (input: {
      occurrenceId: string;
      snapshotId: string;
      position: "before" | "after" | "end";
      text: string;
      evidenceRefs: EditorialEvidenceReference[];
    }) => Promise<unknown>;
  } = {},
) {
  const onInsert = options.onInsert ?? vi.fn(() => Promise.resolve({}));
  const target = options.target ?? block();
  render(
    <InsertParagraphForm
      block={target}
      snapshotId="snapshot-1"
      admittedEvidence={[
        {
          reference: evidenceReference,
          identity: "source-1:fact:" + "a".repeat(64),
          label: "Rapport synthétique",
          passage: "Le fait cité est observé.",
        },
      ]}
      onInsert={onInsert}
    />,
  );
  return onInsert;
}

async function fillRequiredInputs(text = "Un nouveau paragraphe étayé.") {
  await userEvent.type(
    screen.getByRole("textbox", { name: "Texte du nouveau paragraphe" }),
    text,
  );
  await userEvent.click(screen.getByRole("checkbox"));
}

describe("InsertParagraphForm", () => {
  it("requires non-empty text and at least one admitted evidence reference", async () => {
    renderForm();
    await userEvent.click(
      screen.getByRole("button", { name: "Ajouter un paragraphe" }),
    );

    const submit = screen.getByRole("button", {
      name: "Ajouter le paragraphe",
    });
    expect(submit).toBeDisabled();
    await userEvent.type(
      screen.getByRole("textbox", { name: "Texte du nouveau paragraphe" }),
      "Texte ajouté",
    );
    expect(submit).toBeDisabled();
    await userEvent.click(screen.getByRole("checkbox"));
    expect(submit).toBeEnabled();
  });

  it("sends the chosen position, text, and evidence, then closes on success", async () => {
    const onInsert = renderForm({ target: block("lead_paragraph") });
    await userEvent.click(
      screen.getByRole("button", { name: "Ajouter un paragraphe" }),
    );
    await fillRequiredInputs();
    await userEvent.selectOptions(
      screen.getByRole("combobox", {
        name: "Emplacement du nouveau paragraphe",
      }),
      "before",
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Ajouter le paragraphe" }),
    );

    expect(onInsert).toHaveBeenCalledWith({
      occurrenceId: "block-1",
      snapshotId: "snapshot-1",
      position: "before",
      text: "Un nouveau paragraphe étayé.",
      evidenceRefs: [evidenceReference],
    });
    expect(
      screen.queryByRole("textbox", { name: "Texte du nouveau paragraphe" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Ajouter un paragraphe" }),
    ).toBeInTheDocument();
  });

  it("offers only backend-valid positions for paragraph and section anchors", async () => {
    const { unmount } = render(
      <InsertParagraphForm
        block={block("paragraph")}
        snapshotId="snapshot-1"
        admittedEvidence={[]}
        onInsert={() => Promise.resolve({})}
      />,
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Ajouter un paragraphe" }),
    );
    expect(
      screen.getByRole("option", { name: "Avant ce paragraphe" }),
    ).toBeVisible();
    expect(
      screen.getByRole("option", { name: "Après ce paragraphe" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("option", { name: "À la fin de la section" }),
    ).not.toBeInTheDocument();
    unmount();

    render(
      <InsertParagraphForm
        block={block("section_heading")}
        snapshotId="snapshot-1"
        admittedEvidence={[]}
        onInsert={() => Promise.resolve({})}
      />,
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Ajouter un paragraphe" }),
    );
    expect(
      screen.getByRole("option", { name: "À la fin de la section" }),
    ).toBeVisible();
    expect(
      screen.queryByRole("option", { name: "Avant ce paragraphe" }),
    ).not.toBeInTheDocument();
  });

  it("does not render for kinds or blocks without the advertised operation", () => {
    const { rerender } = render(
      <InsertParagraphForm
        block={block("paragraph", [])}
        snapshotId="snapshot-1"
        admittedEvidence={[]}
        onInsert={() => Promise.resolve({})}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Ajouter un paragraphe" }),
    ).not.toBeInTheDocument();

    rerender(
      <InsertParagraphForm
        block={block("title")}
        snapshotId="snapshot-1"
        admittedEvidence={[]}
        onInsert={() => Promise.resolve({})}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Ajouter un paragraphe" }),
    ).not.toBeInTheDocument();
  });

  it.each([
    "manual_insert_evidence_required",
    "manual_insert_anchor_invalid",
    "manual_edit_evidence_not_admitted",
    "manual_edit_new_fact_unadmitted",
    "manual_edit_stale",
    "manual_edit_target_ambiguous",
    "manual_edit_target_mismatch",
    "manual_edit_idempotency_conflict",
  ])("keeps the draft and renders the French refusal for %s", async (code) => {
    const message = `Refus du serveur : ${code}`;
    const unsupported =
      code === "manual_edit_new_fact_unadmitted"
        ? [
            {
              kind: "ipv4" as const,
              value: "203.0.113.8",
              start: 0,
              end: 12,
            },
          ]
        : [];
    const error = new EditorialManualInsertParagraphApiError(
      message,
      code,
      409,
      null,
      unsupported,
    );
    const onInsert = vi.fn(() => Promise.reject(error));
    renderForm({ onInsert });
    await userEvent.click(
      screen.getByRole("button", { name: "Ajouter un paragraphe" }),
    );
    await fillRequiredInputs("203.0.113.8 dans le brouillon");
    await userEvent.click(
      screen.getByRole("button", { name: "Ajouter le paragraphe" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(
      screen.getByRole("textbox", { name: "Texte du nouveau paragraphe" }),
    ).toHaveValue("203.0.113.8 dans le brouillon");
    if (unsupported.length > 0) {
      expect(screen.getByText("adresse IPv4 :")).toBeVisible();
      expect(screen.getByText("203.0.113.8")).toBeVisible();
    }
    if (code === "manual_edit_stale") {
      expect(
        screen.getByText("Actualisez l’atelier avant de réessayer."),
      ).toBeVisible();
    }
  });
});
