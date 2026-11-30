import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { WorkshopCockpit } from "./WorkshopCockpit";

// The four lot views are covered by their own suites: the shell test only
// proves navigation and mounting, so each view is replaced by a stub heading.
vi.mock("../plan", () => ({
  PlanTasksView: () => <h3>Plan et tâches</h3>,
}));
vi.mock("../samples", () => ({
  SamplesResultsView: () => <h3>Échantillons et résultats</h3>,
}));
vi.mock("../workspace", () => ({
  WorkspaceNotesView: () => <h3>Workspace et notes</h3>,
}));
vi.mock("../opinion", () => ({
  OpinionNotesView: () => <h3>Note de l’analyste</h3>,
}));

const INVESTIGATION_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const SUBJECT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const PATH = "/subjects/subject-1";

beforeEach(() => {
  window.history.replaceState({}, "", `${PATH}?vue=plan`);
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL) => {
      if (
        String(input).endsWith(
          `/api/investigations/${INVESTIGATION_ID}/detections`,
        )
      ) {
        return Promise.resolve(
          Response.json({ investigation_id: INVESTIGATION_ID, versions: [] }),
        );
      }
      return Promise.resolve(
        Response.json(
          { detail: { code: "workspace_error", message: "Indisponible" } },
          { status: 503 },
        ),
      );
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

function renderCockpit() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <WorkshopCockpit
        investigationId={INVESTIGATION_ID}
        subjectId={SUBJECT_ID}
      />
    </QueryClientProvider>,
  );
}

describe("WorkshopCockpit", () => {
  it("expose les six vues et suit la vue portée par l’URL", async () => {
    renderCockpit();

    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((tab) => tab.textContent)).toEqual([
      "Vue d’ensemble",
      "Plan et tâches",
      "Échantillons et résultats",
      "Détections",
      "Workspace et notes",
      "Note de l’analyste",
    ]);
    expect(screen.getByRole("tab", { name: "Plan et tâches" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(
      await screen.findByRole("heading", { name: "Plan et tâches" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tabpanel")).toBeInTheDocument();
  });

  it("ouvre le panneau de revue des règles dans l’onglet Détections", async () => {
    const user = userEvent.setup();
    renderCockpit();

    const tab = screen.getByRole("tab", { name: "Détections" });
    await user.click(tab);

    expect(tab).toHaveAttribute("aria-selected", "true");
    expect(tab).toHaveAttribute("aria-controls", "workshop-view-panel");
    expect(tab).toHaveAttribute("tabindex", "0");
    expect(screen.getByRole("tabpanel")).toHaveAttribute(
      "aria-labelledby",
      tab.id,
    );
    expect(
      await screen.findByRole("heading", {
        name: "Règles et essais facultatifs",
      }),
    ).toBeInTheDocument();
    expect(window.location.search).toBe("?vue=detections");
  });

  it("navigue dans le tablist aux flèches, Home et End", async () => {
    const user = userEvent.setup();
    renderCockpit();

    screen.getByRole("tab", { name: "Plan et tâches" }).focus();
    await user.keyboard("{ArrowRight}");
    expect(
      screen.getByRole("tab", { name: "Échantillons et résultats" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("tab", { name: "Échantillons et résultats" }),
    ).toHaveFocus();
    expect(window.location.search).toBe("?vue=samples");

    await user.keyboard("{End}");
    expect(
      screen.getByRole("tab", { name: "Note de l’analyste" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(window.location.search).toBe("?vue=opinion");

    await user.keyboard("{Home}");
    expect(screen.getByRole("tab", { name: "Vue d’ensemble" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(window.location.search).toBe("?vue=overview");

    await user.keyboard("{ArrowLeft}");
    expect(
      screen.getByRole("tab", { name: "Note de l’analyste" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(window.location.search).toBe("?vue=opinion");
  });

  it("écrit la vue au clic, préserve les autres paramètres et suit popstate", async () => {
    const user = userEvent.setup();
    window.history.replaceState(
      {},
      "",
      `${PATH}?edition=E1&task=task-9&custom=keep&vue=plan`,
    );
    renderCockpit();

    await user.click(screen.getByRole("tab", { name: "Workspace et notes" }));
    expect(window.location.search).toBe(
      "?edition=E1&task=task-9&custom=keep&vue=workspace",
    );

    act(() => {
      window.history.pushState(
        {},
        "",
        `${PATH}?edition=E1&task=task-9&custom=keep&vue=samples`,
      );
      window.dispatchEvent(new PopStateEvent("popstate"));
    });

    expect(
      await screen.findByRole("heading", { name: "Échantillons et résultats" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Échantillons et résultats" }),
    ).toHaveAttribute("aria-selected", "true");
  });
});
