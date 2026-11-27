import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ApiError } from "../../api/editions";
import {
  EditorialManualEditApiError,
  type EditorialUnsupportedLiteral,
} from "../../api/editorialWorkspace";
import {
  InlineTextEditor,
  type InlineTextEditorProps,
} from "./InlineTextEditor";
import type { AdmittedEvidence } from "./insertionEvidence";

interface HarnessProps {
  initialText: string;
  literals: EditorialUnsupportedLiteral[];
  terms?: string[];
  structure?: { message: string; reason: string; label: string };
  onAskBridge?: (message: string) => void;
  onShowSources?: () => void;
  onSave?: NonNullable<InlineTextEditorProps["onSave"]>;
  editOperation?: InlineTextEditorProps["editOperation"];
  admittedEvidence?: AdmittedEvidence[];
}

function EditorHarness({
  initialText,
  literals,
  terms,
  structure,
  onAskBridge,
  onShowSources,
  onSave,
  editOperation,
  admittedEvidence,
}: HarnessProps) {
  const [text, setText] = useState(initialText);
  return (
    <InlineTextEditor
      blockId="block-1"
      value={text}
      hasLocalDraft
      staleDraft={false}
      onChange={setText}
      onCancel={() => undefined}
      onSave={
        onSave ??
        (() => {
          if (terms) {
            throw new EditorialManualEditApiError(
              "Les éléments ne sont pas étayés.",
              "manual_edit_terms_not_evidenced",
              422,
              null,
              [],
              terms,
            );
          }
          if (structure) {
            throw new EditorialManualEditApiError(
              structure.message,
              "manual_edit_structure_forbidden",
              422,
              null,
              [],
              [],
              {
                structure_reason: structure.reason,
                structure_label: structure.label,
              },
            );
          }
          throw new EditorialManualEditApiError(
            "Refus synthétique",
            "manual_edit_new_fact_unadmitted",
            422,
            null,
            literals,
          );
        })
      }
      onAskBridge={onAskBridge}
      onShowSources={onShowSources}
      editOperation={editOperation}
      admittedEvidence={admittedEvidence}
    />
  );
}

async function triggerRefusal(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Enregistrer" }));
  return screen.findByRole("alert");
}

const admittedProof: AdmittedEvidence = {
  reference: {
    source_document_id: "source-1",
    kind: "fact",
    evidence_key: "a".repeat(64),
  },
  identity: `source-1:fact:${"a".repeat(64)}`,
  label: "Rapport initial — fact",
  passage: "Connexion observée depuis 203.0.113.8",
};

const unsupportedIp = (text: string, value: string) => {
  const start = text.indexOf(value);
  return [{ kind: "ipv4" as const, value, start, end: start + value.length }];
};

describe("InlineTextEditor unsupported literal refusal", () => {
  it("keeps the draft, lists values, and highlights valid and fallback ranges accessibly", async () => {
    const user = userEvent.setup();
    const text = "🚨 Échanges avec 203.0.113.8 et CVE-2026-1234.";
    const ip = "203.0.113.8";
    const cve = "CVE-2026-1234";
    const ipStart = text.indexOf(ip);
    const cveStart = text.indexOf(cve);
    render(
      <EditorHarness
        initialText={text}
        literals={[
          {
            kind: "ipv4",
            value: ip,
            start: ipStart - 1,
            end: ipStart - 1 + ip.length,
          },
          {
            kind: "cve",
            value: cve,
            start: cveStart,
            end: cveStart + cve.length,
          },
        ]}
      />,
    );

    const alert = await triggerRefusal(user);
    expect(
      within(alert).getByRole("heading", {
        name: "Modification refusée : valeur technique non étayée",
      }),
    ).toBeVisible();
    expect(
      within(alert)
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([`adresse IPv4 : ${ip}`, `CVE : ${cve}`]);
    expect(
      within(alert).getByText(/AutoWork ne publie une valeur technique/),
    ).toHaveTextContent(
      "Ces valeurs ne figurent dans aucune preuve admise ; elles ne peuvent pas être ajoutées sans preuve.",
    );
    expect(screen.getByRole("textbox", { name: "Texte du bloc" })).toHaveValue(
      text,
    );
    const marks = alert.querySelectorAll("mark");
    expect([...marks].map((mark) => mark.textContent)).toEqual([ip, cve]);
    expect(
      [...marks].every(
        (mark) => mark.getAttribute("aria-label") === "non étayée",
      ),
    ).toBe(true);
    expect(
      within(alert).queryByRole("button", {
        name: "Demander au Bridge une réécriture étayée",
      }),
    ).not.toBeInTheDocument();
    expect(
      within(alert).queryByRole("button", { name: "Voir les sources du bloc" }),
    ).not.toBeInTheDocument();
  });

  it("removes only the reported occurrences and clears the refusal", async () => {
    const user = userEvent.setup();
    const text = "Adresse 192.0.2.9, CVE-2026-4321.";
    const ip = "192.0.2.9";
    const cve = "CVE-2026-4321";
    const ipStart = text.indexOf(ip);
    const cveStart = text.indexOf(cve);
    render(
      <EditorHarness
        initialText={text}
        literals={[
          {
            kind: "ipv4",
            value: ip,
            start: ipStart,
            end: ipStart + ip.length,
          },
          {
            kind: "cve",
            value: cve,
            start: cveStart,
            end: cveStart + cve.length,
          },
        ]}
      />,
    );

    const alert = await triggerRefusal(user);
    await user.click(
      within(alert).getByRole("button", {
        name: "Retirer ces valeurs du brouillon",
      }),
    );

    expect(screen.getByRole("textbox", { name: "Texte du bloc" })).toHaveValue(
      "Adresse , .",
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.getByRole("textbox", { name: "Texte du bloc" }),
    ).toBeEnabled();
  });

  it("prefills Bridge and opens sources only through provided callbacks", async () => {
    const user = userEvent.setup();
    const onAskBridge = vi.fn<(message: string) => void>();
    const onShowSources = vi.fn<() => void>();
    const text = "Connexion à 198.51.100.4";
    const ip = "198.51.100.4";
    const start = text.indexOf(ip);
    render(
      <EditorHarness
        initialText={text}
        literals={[{ kind: "ipv4", value: ip, start, end: start + ip.length }]}
        onAskBridge={onAskBridge}
        onShowSources={onShowSources}
      />,
    );
    const alert = await triggerRefusal(user);

    await user.click(
      within(alert).getByRole("button", {
        name: "Demander au Bridge une réécriture étayée",
      }),
    );
    expect(onAskBridge).toHaveBeenCalledWith(
      expect.stringContaining("«198.51.100.4»"),
    );
    expect(onAskBridge.mock.calls[0]?.[0]).toContain(
      "uniquement sur les preuves admises pour ce bloc",
    );
    expect(onAskBridge.mock.calls[0]?.[0]).toContain(
      "sauf si chacune est explicitement étayée par une preuve admise",
    );

    await user.click(
      within(alert).getByRole("button", { name: "Voir les sources du bloc" }),
    );
    expect(onShowSources).toHaveBeenCalledOnce();
  });

  it("shows the searchable evidence picker only for paragraph rewrites and retries the same draft with selected references", async () => {
    const user = userEvent.setup();
    const text = "Connexion à 203.0.113.8";
    const save = vi.fn<NonNullable<InlineTextEditorProps["onSave"]>>();
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Refus synthétique",
        "manual_edit_new_fact_unadmitted",
        422,
        null,
        unsupportedIp(text, "203.0.113.8"),
      ),
    );
    save.mockResolvedValueOnce(undefined);

    render(
      <EditorHarness
        initialText={text}
        literals={unsupportedIp(text, "203.0.113.8")}
        onSave={save}
        editOperation="rewrite_paragraph"
        admittedEvidence={[admittedProof]}
      />,
    );
    const alert = await triggerRefusal(user);
    await user.click(
      within(alert).getByRole("button", {
        name: "Joindre une preuve admise",
      }),
    );
    expect(
      within(alert).getByText(
        "La preuve jointe sera rattachée au paragraphe ; la valeur n’est acceptée que si elle figure dans la preuve choisie.",
      ),
    ).toBeVisible();
    await user.type(
      within(alert).getByRole("searchbox", {
        name: "Rechercher une preuve admise",
      }),
      "Connexion observée",
    );
    await user.click(
      within(alert).getByRole("checkbox", {
        name: /Rapport initial — fact.*Connexion observée/,
      }),
    );
    expect(
      within(alert).getByRole("button", {
        name: "Retirer la preuve Rapport initial — fact",
      }),
    ).toBeVisible();
    await user.click(
      within(alert).getByRole("button", {
        name: "Réessayer avec ces preuves",
      }),
    );

    await vi.waitFor(() =>
      expect(save).toHaveBeenNthCalledWith(2, "block-1", text, [
        admittedProof.reference,
      ]),
    );
    expect(screen.getByRole("textbox", { name: "Texte du bloc" })).toHaveValue(
      text,
    );
  });

  it("keeps selected evidence and replaces unsupported values after a second refusal", async () => {
    const user = userEvent.setup();
    const text = "Connexion à 203.0.113.8 puis 198.51.100.4";
    const save = vi.fn<NonNullable<InlineTextEditorProps["onSave"]>>();
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Refus initial",
        "manual_edit_new_fact_unadmitted",
        422,
        null,
        unsupportedIp(text, "203.0.113.8"),
      ),
    );
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Refus après preuve",
        "manual_edit_new_fact_unadmitted",
        422,
        null,
        unsupportedIp(text, "198.51.100.4"),
      ),
    );
    render(
      <EditorHarness
        initialText={text}
        literals={unsupportedIp(text, "203.0.113.8")}
        onSave={save}
        editOperation="rewrite_paragraph"
        admittedEvidence={[admittedProof]}
      />,
    );
    const initialAlert = await triggerRefusal(user);
    await user.click(
      within(initialAlert).getByRole("button", {
        name: "Joindre une preuve admise",
      }),
    );
    await user.click(
      within(initialAlert).getByRole("checkbox", {
        name: /Rapport initial — fact/,
      }),
    );
    await user.click(
      within(initialAlert).getByRole("button", {
        name: "Réessayer avec ces preuves",
      }),
    );

    const updatedAlert = screen.getByRole("alert");
    await vi.waitFor(() =>
      expect(within(updatedAlert).getAllByText("198.51.100.4")).toHaveLength(2),
    );
    expect(
      screen.getByRole("button", {
        name: "Retirer la preuve Rapport initial — fact",
      }),
    ).toBeVisible();
    expect(
      screen.queryByText("203.0.113.8", { selector: "code" }),
    ).not.toBeInTheDocument();
  });

  it("does not offer evidence attachment for non-paragraph edits", async () => {
    const user = userEvent.setup();
    const text = "Connexion à 203.0.113.8";
    render(
      <EditorHarness
        initialText={text}
        literals={unsupportedIp(text, "203.0.113.8")}
        editOperation="rewrite_title"
        admittedEvidence={[admittedProof]}
      />,
    );
    const alert = await triggerRefusal(user);
    expect(alert).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Joindre une preuve admise" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Texte du bloc" })).toHaveValue(
      text,
    );
  });

  it("clears the selected proof and explains when the server rejects its admission", async () => {
    const user = userEvent.setup();
    const text = "Connexion à 203.0.113.8";
    const save = vi.fn<NonNullable<InlineTextEditorProps["onSave"]>>();
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Refus initial",
        "manual_edit_new_fact_unadmitted",
        422,
        null,
        unsupportedIp(text, "203.0.113.8"),
      ),
    );
    save.mockRejectedValueOnce(
      new ApiError(
        "La preuve sélectionnée n’est pas admise pour ce sujet. Choisissez une preuve admise, puis réessayez.",
        "manual_edit_evidence_not_admitted",
        422,
      ),
    );
    render(
      <EditorHarness
        initialText={text}
        literals={unsupportedIp(text, "203.0.113.8")}
        onSave={save}
        editOperation="rewrite_paragraph"
        admittedEvidence={[admittedProof]}
      />,
    );
    const alert = await triggerRefusal(user);
    await user.click(
      within(alert).getByRole("button", {
        name: "Joindre une preuve admise",
      }),
    );
    await user.click(
      within(alert).getByRole("checkbox", {
        name: /Rapport initial — fact/,
      }),
    );
    await user.click(
      within(alert).getByRole("button", {
        name: "Réessayer avec ces preuves",
      }),
    );

    expect(
      await screen.findByText(
        "La preuve sélectionnée n’est pas admise pour ce sujet. Choisissez une preuve admise, puis réessayez.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", {
        name: "Retirer la preuve Rapport initial — fact",
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: /Rapport initial — fact/ }),
    ).not.toBeChecked();
    expect(screen.getByRole("textbox", { name: "Texte du bloc" })).toHaveValue(
      text,
    );
  });

  it("keeps the override form hidden until requested and gates submission on confirmations and reason length", async () => {
    const user = userEvent.setup();
    const text = "Connexion à 203.0.113.8";
    const literals = unsupportedIp(text, "203.0.113.8");
    const save = vi.fn<NonNullable<InlineTextEditorProps["onSave"]>>();
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Refus synthétique",
        "manual_edit_new_fact_unadmitted",
        422,
        null,
        literals,
      ),
    );
    save.mockResolvedValueOnce(undefined);
    render(
      <EditorHarness initialText={text} literals={literals} onSave={save} />,
    );

    const alert = await triggerRefusal(user);
    expect(
      within(alert).queryByRole("textbox", { name: "Motif de la dérogation" }),
    ).not.toBeInTheDocument();
    await user.click(
      within(alert).getByRole("button", {
        name: "Enregistrer avec une dérogation tracée…",
      }),
    );
    expect(
      within(alert).getByText(/AutoWork ne les ajoutera PAS aux preuves/),
    ).toBeVisible();

    const confirm = within(alert).getByRole("checkbox", {
      name: "Je confirme cette valeur",
    });
    const reason = within(alert).getByRole("textbox", {
      name: "Motif de la dérogation",
    });
    const submit = within(alert).getByRole("button", {
      name: "Enregistrer avec dérogation",
    });
    expect(submit).toBeDisabled();
    expect(reason).toHaveAttribute("minlength", "20");
    expect(reason).toHaveAttribute("maxlength", "1000");

    await user.click(confirm);
    await user.type(reason, "a".repeat(19));
    expect(submit).toBeDisabled();
    expect(
      within(alert).getByText("19 / 1000 caractères (20 minimum)"),
    ).toBeVisible();
    await user.type(reason, "a");
    expect(submit).toBeEnabled();
    expect(
      within(alert).getByText("20 / 1000 caractères (20 minimum)"),
    ).toBeVisible();
    fireEvent.change(reason, { target: { value: "b".repeat(1001) } });
    expect(submit).toBeDisabled();
    expect(
      within(alert).getByText("1001 / 1000 caractères (20 minimum)"),
    ).toBeVisible();
    fireEvent.change(reason, { target: { value: "b".repeat(1000) } });
    expect(submit).toBeEnabled();
    expect(
      within(alert).getByText("1000 / 1000 caractères (20 minimum)"),
    ).toBeVisible();

    await user.click(submit);
    await vi.waitFor(() =>
      expect(save).toHaveBeenNthCalledWith(2, "block-1", text, {
        unsupportedOverride: {
          reason: "b".repeat(1000),
          literals: [{ kind: "ipv4", value: "203.0.113.8" }],
        },
      }),
    );
    expect(screen.getByRole("textbox", { name: "Texte du bloc" })).toHaveValue(
      text,
    );
  });

  it("refreshes changed literals and requires every confirmation again after a mismatch", async () => {
    const user = userEvent.setup();
    const text = "Connexion de 203.0.113.8 vers 198.51.100.9";
    const initialLiterals = unsupportedIp(text, "203.0.113.8");
    const refreshedLiteral = {
      kind: "ipv4" as const,
      value: "198.51.100.9",
      start: null,
      end: null,
    };
    const reasonText = "Validation après revue humaine documentée.";
    const save = vi.fn<NonNullable<InlineTextEditorProps["onSave"]>>();
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Refus synthétique",
        "manual_edit_new_fact_unadmitted",
        422,
        null,
        initialLiterals,
      ),
    );
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Les valeurs non étayées ont changé.",
        "manual_edit_override_mismatch",
        422,
        null,
        [refreshedLiteral],
      ),
    );
    save.mockResolvedValueOnce(undefined);
    render(
      <EditorHarness
        initialText={text}
        literals={initialLiterals}
        onSave={save}
      />,
    );

    const alert = await triggerRefusal(user);
    await user.click(
      within(alert).getByRole("button", {
        name: "Enregistrer avec une dérogation tracée…",
      }),
    );
    await user.click(
      within(alert).getByRole("checkbox", {
        name: "Je confirme cette valeur",
      }),
    );
    await user.type(
      within(alert).getByRole("textbox", { name: "Motif de la dérogation" }),
      reasonText,
    );
    await user.click(
      within(alert).getByRole("button", {
        name: "Enregistrer avec dérogation",
      }),
    );

    expect(
      await screen.findByText(
        "Vérifiez les valeurs actualisées et confirmez-les à nouveau.",
        {
          exact: false,
        },
      ),
    ).toBeVisible();
    expect(
      screen.getAllByText("198.51.100.9", { selector: "code" }),
    ).toHaveLength(2);
    expect(
      screen.getByRole("checkbox", { name: "Je confirme cette valeur" }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("textbox", { name: "Motif de la dérogation" }),
    ).toHaveValue(reasonText);
    const refreshedSubmit = screen.getByRole("button", {
      name: "Enregistrer avec dérogation",
    });
    expect(refreshedSubmit).toBeDisabled();

    await user.click(
      screen.getByRole("checkbox", { name: "Je confirme cette valeur" }),
    );
    expect(refreshedSubmit).toBeEnabled();
    await user.click(refreshedSubmit);
    await vi.waitFor(() =>
      expect(save).toHaveBeenNthCalledWith(3, "block-1", text, {
        unsupportedOverride: {
          reason: reasonText,
          literals: [{ kind: "ipv4", value: "198.51.100.9" }],
        },
      }),
    );
  });

  it("offers a normal retry when the server says the override is no longer needed", async () => {
    const user = userEvent.setup();
    const text = "Connexion à 203.0.113.8";
    const literals = unsupportedIp(text, "203.0.113.8");
    const save = vi.fn<NonNullable<InlineTextEditorProps["onSave"]>>();
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Refus synthétique",
        "manual_edit_new_fact_unadmitted",
        422,
        null,
        literals,
      ),
    );
    save.mockRejectedValueOnce(
      new EditorialManualEditApiError(
        "Aucune valeur non étayée ne nécessite de dérogation.",
        "manual_edit_override_unneeded",
        422,
        null,
        [],
      ),
    );
    save.mockResolvedValueOnce(undefined);
    render(
      <EditorHarness initialText={text} literals={literals} onSave={save} />,
    );

    const alert = await triggerRefusal(user);
    await user.click(
      within(alert).getByRole("button", {
        name: "Enregistrer avec une dérogation tracée…",
      }),
    );
    await user.click(
      within(alert).getByRole("checkbox", {
        name: "Je confirme cette valeur",
      }),
    );
    await user.type(
      within(alert).getByRole("textbox", { name: "Motif de la dérogation" }),
      "Validation après revue humaine documentée.",
    );
    await user.click(
      within(alert).getByRole("button", {
        name: "Enregistrer avec dérogation",
      }),
    );

    expect(
      await screen.findByText(/Réessayez avec « Enregistrer » sans dérogation/),
    ).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Enregistrer" }));
    await vi.waitFor(() =>
      expect(save).toHaveBeenNthCalledWith(3, "block-1", text),
    );
  });
});

describe("InlineTextEditor precise refusal panels", () => {
  it("highlights unsupported terms and offers evidence, Bridge, and source actions", async () => {
    const user = userEvent.setup();
    const bridge = vi.fn();
    const showSources = vi.fn();
    const text = "Cobalt Strike appeared in the report.";
    render(
      <EditorHarness
        initialText={text}
        literals={[]}
        terms={["Cobalt Strike"]}
        editOperation="rewrite_paragraph"
        admittedEvidence={[admittedProof]}
        onAskBridge={bridge}
        onShowSources={showSources}
      />,
    );

    const alert = await triggerRefusal(user);
    expect(
      within(alert).getByRole("heading", {
        name: "Modification refusée : éléments non étayés",
      }),
    ).toBeVisible();
    expect(within(alert).getAllByText("Cobalt Strike")).toHaveLength(2);
    expect(
      within(alert).getByLabelText(
        "Texte refusé avec les éléments non étayés mis en évidence",
      ),
    ).toContainHTML('<mark aria-label="non étayée">Cobalt Strike</mark>');

    await user.click(
      within(alert).getByRole("button", { name: "Joindre une preuve admise" }),
    );
    expect(
      screen.getByRole("group", { name: "Preuves admises pour le paragraphe" }),
    ).toBeVisible();
    await user.click(
      within(alert).getByRole("button", {
        name: "Demander au Bridge une réécriture étayée",
      }),
    );
    expect(bridge.mock.calls[0]?.[0]).toContain("Cobalt Strike");
    await user.click(
      within(alert).getByRole("button", { name: "Voir les sources du bloc" }),
    );
    expect(showSources).toHaveBeenCalledOnce();
    expect(
      within(alert).queryByRole("button", { name: /dérogation/i }),
    ).not.toBeInTheDocument();
  });

  it("shows structure details without a retry action", async () => {
    const user = userEvent.setup();
    render(
      <EditorHarness
        initialText="Victimologie : texte"
        literals={[]}
        structure={{
          message:
            "Cette section a une structure fixe : l'ajout ou la modification demandée n'est pas possible ici.",
          reason: "overview_field_count_invalid",
          label: "Nombre de champs invalide",
        }}
      />,
    );

    const alert = await triggerRefusal(user);
    expect(within(alert).getByText("Nombre de champs invalide")).toBeVisible();
    expect(
      within(alert).queryByRole("button", { name: "Enregistrer" }),
    ).not.toBeInTheDocument();
  });
});
