import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { DeleteParagraphDialog } from "./DeleteParagraphDialog";

describe("DeleteParagraphDialog", () => {
  it("shows the paragraph, explains the history entry, and confirms deletion", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <DeleteParagraphDialog
        text="Le paragraphe à supprimer."
        saving={false}
        error={null}
        onConfirm={onConfirm}
        onCancel={onCancel}
      />,
    );

    expect(
      screen.getByRole("dialog", { name: "Supprimer ce paragraphe ?" }),
    ).toHaveAttribute("aria-modal", "true");
    expect(
      screen.getByText(
        "Le paragraphe sera retiré du document. L’action est enregistrée dans l’historique.",
      ),
    ).toBeVisible();
    expect(screen.getByText("Le paragraphe à supprimer.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Annuler" })).toHaveFocus();

    await user.click(screen.getByRole("button", { name: "Supprimer" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onCancel).not.toHaveBeenCalled();
  });

  it("cancels on Escape and displays the server refusal", () => {
    const onCancel = vi.fn();
    const { rerender } = render(
      <DeleteParagraphDialog
        text="Texte source."
        saving={false}
        error={null}
        onConfirm={vi.fn()}
        onCancel={onCancel}
      />,
    );
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);

    rerender(
      <DeleteParagraphDialog
        text="Texte source."
        saving={false}
        error="Cette section a une structure fixe."
        onConfirm={vi.fn()}
        onCancel={onCancel}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Cette section a une structure fixe.",
    );
  });
});
