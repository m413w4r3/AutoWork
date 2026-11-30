import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  InvestigationFinding,
  InvestigationObservation,
} from "../../../api/investigation";
import {
  FindingReferencePicker,
  ObservationSelectionSummary,
  ObservationReferencePicker,
} from "./ReferencePicker";

const FIRST_OBSERVATION_ID = "11111111-1111-4111-8111-111111111111";
const SECOND_OBSERVATION_ID = "22222222-2222-4222-8222-222222222222";
const FINDING_ID = "33333333-3333-4333-8333-333333333333";
const OBJECT_ID = "a".repeat(64);
const FIRST_SHA = "b".repeat(64);
const SECOND_SHA = "c".repeat(64);

function makeObservation(
  overrides: Partial<InvestigationObservation> = {},
): InvestigationObservation {
  return {
    id: FIRST_OBSERVATION_ID,
    kind: "vt_file_report",
    sha256: FIRST_SHA,
    source: "VirusTotal",
    source_version: "3",
    observed_at: "2026-11-24T09:00:00Z",
    object_type: "file",
    object_id: OBJECT_ID,
    limitations: [],
    invocation_ref: null,
    ...overrides,
  };
}

function makeFinding(): InvestigationFinding {
  return {
    id: FINDING_ID,
    logical_id: "44444444-4444-4444-8444-444444444444",
    current_version_id: "55555555-5555-4555-8555-555555555555",
    version: 2,
    revision_chain: [],
    kind: "new_sample",
    assessment: "supported",
    novelty: "new_to_article",
    statement: "Un échantillon distinct est étayé par les observations.",
    scope: "sample",
    limitations: [],
    observation_refs: [FIRST_OBSERVATION_ID],
    claim_refs: [],
    created_at: "2026-11-24T09:00:00Z",
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("reference pickers", () => {
  it("affiche une fois chaque observation cochée et expose un récapitulatif près de l’action Bridge", () => {
    const onClear = vi.fn();
    const onChange = vi.fn();
    const { rerender } = render(
      <div>
        <ObservationReferencePicker
          observations={[makeObservation()]}
          selectedIds={[FIRST_OBSERVATION_ID, FIRST_OBSERVATION_ID]}
          onChange={onChange}
        />
        <div aria-label="Action Bridge">
          <ObservationSelectionSummary
            selectedIds={[FIRST_OBSERVATION_ID, FIRST_OBSERVATION_ID]}
            onClear={onClear}
          />
          <button type="button">Demander à Bridge</button>
        </div>
      </div>,
    );

    expect(screen.getAllByRole("checkbox")).toHaveLength(1);
    expect(screen.getByRole("checkbox")).toBeChecked();
    expect(
      screen.getByText("1 observation sélectionnée"),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Demander à Bridge" }),
    ).toBeVisible();

    fireEvent.click(screen.getByRole("checkbox"));
    expect(onChange).toHaveBeenCalledWith([]);

    fireEvent.click(screen.getByRole("button", { name: "Tout retirer" }));
    expect(onClear).toHaveBeenCalledWith([]);

    rerender(
      <div>
        <ObservationReferencePicker
          observations={[makeObservation()]}
          selectedIds={[]}
          onChange={vi.fn()}
        />
        <div aria-label="Action Bridge">
          <ObservationSelectionSummary selectedIds={[]} onClear={onClear} />
          <button type="button">Demander à Bridge</button>
        </div>
      </div>,
    );
    expect(screen.getByText("0 observations sélectionnées")).toBeVisible();
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Tout retirer" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Tout retirer" })).toBeDisabled();
  });

  it("regroupe les observations par objet et affiche leur nature et leur provenance", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <ObservationReferencePicker
        observations={[
          makeObservation(),
          makeObservation({
            id: SECOND_OBSERVATION_ID,
            sha256: SECOND_SHA,
            observed_at: "2026-11-24T10:00:00Z",
          }),
        ]}
        selectedIds={[]}
        onChange={onChange}
      />,
    );

    expect(
      screen.getByRole("heading", { name: /Objet fichier · a{12}…/i }),
    ).toBeVisible();
    expect(
      screen.getAllByText(/Rapport VirusTotal · fichier · a{12}… · 24\/11/),
    ).toHaveLength(2);
    expect(screen.getByText("2 observations pour cet objet")).toBeVisible();
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(screen.getByText(FIRST_SHA).closest("details")?.open).toBe(false);
    expect(screen.getByText(SECOND_SHA).closest("details")?.open).toBe(false);

    const provenance = screen.getAllByText("Provenance technique", {
      selector: "summary",
    });
    const firstDetails = provenance[0]?.parentElement;
    expect(firstDetails).not.toBeNull();
    await user.click(provenance[0] as HTMLElement);
    expect(
      within(firstDetails as HTMLElement).getByText(OBJECT_ID),
    ).toBeVisible();
    expect(
      within(firstDetails as HTMLElement).getByText(FIRST_SHA),
    ).toBeVisible();
    expect(
      within(firstDetails as HTMLElement).queryByText(SECOND_OBSERVATION_ID),
    ).toBeNull();

    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    await user.click(
      within(firstDetails as HTMLElement).getByRole("button", {
        name: "Copier SHA-256 de l’observation",
      }),
    );
    expect(writeText).toHaveBeenCalledWith(FIRST_SHA);

    await user.click(screen.getAllByRole("checkbox")[0] as HTMLElement);
    expect(onChange).toHaveBeenCalledWith([FIRST_OBSERVATION_ID]);
  });

  it("affiche la source quand le type API est seulement ‘other’", () => {
    render(
      <ObservationReferencePicker
        observations={[
          makeObservation({
            kind: "other",
            source: "vt.object_report",
            object_id: "3ac828391654" + "d".repeat(52),
          }),
        ]}
        selectedIds={[]}
        onChange={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("checkbox", {
        name: /vt object report · fichier · 3ac828391654/,
      }),
    ).toBeVisible();
    expect(screen.queryByText(/Autre observation/)).not.toBeInTheDocument();
  });

  it("recherche dans toute la liste par objet visible, préfixe de hash, outil, date et affiche la suite", () => {
    const md5ObjectId = "a1b2c3d4e5f60718" + "9".repeat(16);
    const sha1ObjectId = "deadbeef" + "c".repeat(32);
    const targetHash = "3ac828391654" + "d".repeat(52);
    const targetEvidenceHash = "9bcdef123456" + "e".repeat(52);
    const observations = Array.from({ length: 61 }, (_, index) =>
      makeObservation({
        id: `observation-${index}`,
        source: "VirusTotal",
        sha256: index === 60 ? targetEvidenceHash : FIRST_SHA,
        object_id:
          index === 60
            ? targetHash
            : index === 59
              ? sha1ObjectId
              : index === 58
                ? md5ObjectId
                : `object-${index}`,
        observed_at:
          index === 60 ? "2026-11-29T22:20:00Z" : "2026-11-24T09:00:00Z",
      }),
    );
    render(
      <ObservationReferencePicker
        observations={observations}
        selectedIds={[]}
        onChange={vi.fn()}
      />,
    );

    const search = screen.getByRole("searchbox", {
      name: "Rechercher une observation",
    });
    expect(screen.getAllByRole("checkbox")).toHaveLength(50);
    expect(screen.getByText(/50 sur 61 observations affichées/)).toBeVisible();

    fireEvent.change(search, { target: { value: "file/3ac82839" } });
    expect(
      screen.getByRole("checkbox", {
        name: /Rapport VirusTotal.*3ac828391654/,
      }),
    ).toBeVisible();
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);

    fireEvent.change(search, { target: { value: "a1b2c3d4" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);

    fireEvent.change(search, { target: { value: "deadbeef" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);

    fireEvent.change(search, { target: { value: "3ac82839" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);

    fireEvent.change(search, { target: { value: "9bcdef12" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);

    fireEvent.change(search, { target: { value: "virustotal" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(50);
    expect(
      screen.getByRole("button", { name: "Afficher plus d’observations" }),
    ).toBeVisible();

    fireEvent.change(search, { target: { value: "29/11/2026" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);

    fireEvent.change(search, { target: { value: "sample" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(50);
    fireEvent.click(
      screen.getByRole("button", { name: "Afficher plus d’observations" }),
    );
    expect(
      screen.getByRole("checkbox", { name: /3ac828391654/ }),
    ).toBeVisible();

    fireEvent.change(search, { target: { value: "" } });
    expect(screen.getAllByRole("checkbox")).toHaveLength(50);
    fireEvent.click(
      screen.getByRole("button", { name: "Afficher plus d’observations" }),
    );
    expect(screen.getAllByRole("checkbox")).toHaveLength(61);
    expect(screen.getByText(/61 sur 61 observations affichées/)).toBeVisible();
  });

  it("garde les identifiants finding repliés et permet la recherche", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <FindingReferencePicker
        findings={[makeFinding()]}
        selectedIds={[]}
        onChange={onChange}
      />,
    );

    expect(screen.getByText(/Un échantillon distinct/)).toBeVisible();
    expect(screen.getByText(FINDING_ID).closest("details")?.open).toBe(false);
    await user.type(
      screen.getByRole("searchbox", { name: "Rechercher un finding" }),
      "distinct",
    );
    expect(screen.getByText(/Un échantillon distinct/)).toBeVisible();
    await user.click(
      screen.getByText("Provenance technique", { selector: "summary" }),
    );
    expect(screen.getByText(FINDING_ID)).toBeVisible();
  });
});
