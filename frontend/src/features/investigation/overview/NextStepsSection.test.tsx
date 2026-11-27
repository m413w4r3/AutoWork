import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { NextStepsSection } from "./NextStepsSection";
import type { NextStep } from "./overviewPresentation";

const steps: NextStep[] = [
  {
    key: "host_workspace",
    label: "Agent hôte joignable et workspace lié",
    detail: "L’agent hôte répond.",
    state: "done",
  },
  {
    key: "g2_envelope",
    label: "Enveloppe G2 approuvée",
    detail: "Approuvez l’enveloppe.",
    state: "todo",
  },
  {
    key: "operator_session",
    label: "Session opérateur active",
    detail: "Ouvrez une session.",
    state: "blocked",
  },
];

describe("NextStepsSection", () => {
  it("affiche les étapes ordonnées et leur état en texte", () => {
    render(<NextStepsSection steps={steps} />);

    expect(
      screen.getByRole("heading", {
        name: "Prochaines étapes de l’atelier",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Rien ne s’exécute automatiquement : chaque étape ci-dessous demande une action humaine.",
      ),
    ).toBeVisible();

    const list = screen.getByRole("list");
    expect(list.tagName).toBe("OL");
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveTextContent("Agent hôte joignable et workspace lié");
    expect(items[0]).toHaveTextContent("Terminé");
    expect(items[1]).toHaveTextContent("Enveloppe G2 approuvée");
    expect(items[1]).toHaveTextContent("À faire");
    expect(items[2]).toHaveTextContent("Session opérateur active");
    expect(items[2]).toHaveTextContent("Bloqué");
    expect(items[2]).toHaveTextContent("Ouvrez une session.");
  });
});
