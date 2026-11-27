import { render, screen, within } from "@testing-library/react";
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import {
  EditorialManualEditApiError,
  type EditorialUnsupportedLiteral,
} from "../../api/editorialWorkspace";
import { InlineTextEditor } from "./InlineTextEditor";

interface HarnessProps {
  initialText: string;
  literals: EditorialUnsupportedLiteral[];
  onAskBridge?: (message: string) => void;
  onShowSources?: () => void;
}

function EditorHarness({
  initialText,
  literals,
  onAskBridge,
  onShowSources,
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
      onSave={() => {
        throw new EditorialManualEditApiError(
          "Refus synthétique",
          "manual_edit_new_fact_unadmitted",
          422,
          null,
          literals,
        );
      }}
      onAskBridge={onAskBridge}
      onShowSources={onShowSources}
    />
  );
}

async function triggerRefusal(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Enregistrer" }));
  return screen.findByRole("alert");
}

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
});
