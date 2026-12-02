import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  InvestigationFinding,
  InvestigationObservation,
} from "../../api/investigation";
import {
  createTestQueryClient,
  bodyOf,
  errorResponse,
  headersOf,
  installFetch,
  jsonResponse,
  type FetchRecorder,
  wrapperFor,
} from "./api/testSupport";
import { InvestigationFindings } from "./InvestigationPanels";

const INVESTIGATION_ID = "11111111-1111-4111-8111-111111111111";
const FINDING_ID = "22222222-2222-4222-8222-222222222222";
const LOGICAL_ID = "33333333-3333-4333-8333-333333333333";
const OBSERVATION_ID = "44444444-4444-4444-8444-444444444444";

function makeObservation(): InvestigationObservation {
  return {
    id: OBSERVATION_ID,
    kind: "binary_analysis",
    sha256: "a".repeat(64),
    source: "Analyse locale",
    source_version: "1",
    observed_at: "2026-11-24T09:00:00Z",
    object_type: "file",
    object_id: "b".repeat(64),
    limitations: [],
    invocation_ref: null,
  };
}

function makeFinding(
  overrides: Partial<InvestigationFinding> = {},
): InvestigationFinding {
  return {
    id: FINDING_ID,
    logical_id: LOGICAL_ID,
    current_version_id: FINDING_ID,
    version: 3,
    revision_chain: [],
    kind: "capability",
    assessment: "qualified",
    novelty: "already_documented_but_new_detail",
    statement: "La configuration ajoute un détail observé.",
    scope: "client Windows",
    limitations: ["Échantillon unique"],
    observation_refs: [OBSERVATION_ID],
    claim_refs: ["claim-7"],
    created_at: "2026-11-24T09:00:00Z",
    ...overrides,
  };
}

function observationsPage(): Response {
  return jsonResponse({
    investigation_id: INVESTIGATION_ID,
    items: [makeObservation()],
    total: 1,
    next_cursor: null,
    has_more: false,
  });
}

function findingWriteResponse(
  status: "succeeded" | "failed" = "succeeded",
  errorCode: string | null = null,
  action: "propose" | "revise" = "propose",
): Response {
  return jsonResponse({
    schema: "investigation-operator-tool-invocation.v1",
    investigation_id: INVESTIGATION_ID,
    working_state_version: 8,
    working_state_sha256: "c".repeat(64),
    idempotent_replay: false,
    invocation: {
      id: "55555555-5555-4555-8555-555555555555",
      tool_name: action === "propose" ? "finding.propose" : "finding.revise",
      schema_version: "finding.v1",
      status,
      version: 1,
      response_refs: [],
      error_code: errorCode,
    },
    job_id: null,
    advisor_output: null,
    advisor_output_not_replayed: false,
    output: {
      kind: "operator_tool",
      status,
      data: {
        result: {
          finding_id: "66666666-6666-4666-8666-666666666666",
          finding_version: 1,
          assessment_recorded: "supported",
        },
        ...(errorCode === null ? {} : { error_code: errorCode }),
      },
    },
    reconciliation: null,
  });
}

function installFindingFetch(
  postResponse: () => Response | Promise<Response>,
): FetchRecorder {
  return installFetch(({ url }) => {
    if (
      url.startsWith(
        `/api/investigations/${INVESTIGATION_ID}/evidence-observations`,
      )
    ) {
      return observationsPage();
    }
    if (url === `/api/investigations/${INVESTIGATION_ID}/findings`) {
      return postResponse();
    }
    return errorResponse(404, "unexpected_test_request");
  });
}

function renderFindings(
  client = createTestQueryClient(),
  findings: InvestigationFinding[] = [],
) {
  return {
    client,
    ...render(
      <InvestigationFindings
        investigationId={INVESTIGATION_ID}
        expectedVersion={7}
        findings={findings}
        observations={[makeObservation()]}
      />,
      { wrapper: wrapperFor(client) },
    ),
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("human finding proposal and revision", () => {
  it("proposes a finding with selected canonical observations and server-side human authorship", async () => {
    const user = userEvent.setup();
    const recorder = installFindingFetch(() => findingWriteResponse());
    const view = renderFindings();

    await screen.findByRole("checkbox");
    await user.type(
      screen.getByLabelText("Constat"),
      "Le client utilise une clé distincte.",
    );
    await user.click(screen.getByRole("checkbox"));
    await user.click(
      screen.getByRole("button", { name: "Proposer le finding" }),
    );

    const status = await screen.findByText(
      "Finding proposé par l’analyste humain vérifié par le serveur.",
    );
    expect(status).toHaveAttribute("role", "status");
    const request = recorder.calls.find((call) => call.init?.method === "POST");
    expect(request?.url).toBe(
      `/api/investigations/${INVESTIGATION_ID}/findings`,
    );
    expect(headersOf(request?.init)["Idempotency-Key"]).toBeTruthy();
    expect(headersOf(request?.init)["Content-Type"]).toBe("application/json");
    expect(bodyOf(request?.init)).toMatchObject({
      action: "propose",
      kind: "capability",
      expected_version: 7,
      assessment: "supported",
      statement: "Le client utilise une clé distincte.",
      observation_refs: [OBSERVATION_ID],
      claim_refs: [],
      novelty: null,
      scope: "",
      limitations: [],
    });
    expect(bodyOf(request?.init)).not.toHaveProperty("author_actor_id");
    view.rerender(
      <InvestigationFindings
        investigationId={INVESTIGATION_ID}
        expectedVersion={8}
        findings={[
          makeFinding({
            id: "66666666-6666-4666-8666-666666666666",
            logical_id: "66666666-6666-4666-8666-666666666666",
            current_version_id: "66666666-6666-4666-8666-666666666666",
          }),
        ]}
        observations={[makeObservation()]}
      />,
    );
    expect(
      screen
        .getAllByRole("listitem")
        .some((item) =>
          item.textContent?.includes(
            "Auteur : analyste humain vérifié par le serveur",
          ),
        ),
    ).toBe(true);
  });

  it("revises the selected finding with both investigation and finding version CAS", async () => {
    const user = userEvent.setup();
    const recorder = installFindingFetch(() =>
      findingWriteResponse("succeeded", null, "revise"),
    );
    renderFindings(createTestQueryClient(), [makeFinding()]);

    await screen.findByRole("checkbox");
    await user.click(
      screen.getByRole("button", { name: "Réviser ce finding" }),
    );
    const statement = screen.getByLabelText("Constat");
    await user.clear(statement);
    await user.type(statement, "La révision précise la portée observée.");
    await user.click(
      screen.getByRole("button", { name: "Enregistrer la révision" }),
    );

    const status = await screen.findByText(
      "Révision enregistrée par l’analyste humain vérifié par le serveur.",
    );
    expect(status).toHaveAttribute("role", "status");
    const request = recorder.calls.find((call) => call.init?.method === "POST");
    expect(bodyOf(request?.init)).toMatchObject({
      action: "revise",
      finding_id: FINDING_ID,
      expected_finding_version: 3,
      expected_version: 7,
      assessment: "qualified",
      statement: "La révision précise la portée observée.",
      observation_refs: [OBSERVATION_ID],
      claim_refs: ["claim-7"],
      novelty: "already_documented_but_new_detail",
      scope: "client Windows",
      limitations: ["Échantillon unique"],
    });
    expect(bodyOf(request?.init)).not.toHaveProperty("kind");
    expect(bodyOf(request?.init)).not.toHaveProperty("author_actor_id");
  });

  it("offers a reload after a stale working-state conflict", async () => {
    const user = userEvent.setup();
    const recorder = installFindingFetch(() =>
      errorResponse(409, "stale_working_state"),
    );
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderFindings(client);

    await screen.findByRole("checkbox");
    await user.type(screen.getByLabelText("Constat"), "Constat à soumettre.");
    await user.click(
      screen.getByRole("button", { name: "Proposer le finding" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Cette enquête ou ce finding a changé depuis son chargement.",
    );
    await user.click(
      screen.getByRole("button", { name: "Recharger l’enquête" }),
    );
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["investigation", INVESTIGATION_ID],
    });
    expect(recorder.calls.some((call) => call.init?.method === "POST")).toBe(
      true,
    );
  });

  it("explains why an observation refusal needs different evidence", async () => {
    const user = userEvent.setup();
    installFindingFetch(() =>
      findingWriteResponse("failed", "advisory_observation_not_evidence"),
    );
    renderFindings();

    await screen.findByRole("checkbox");
    await user.type(screen.getByLabelText("Constat"), "Constat étayé.");
    await user.click(screen.getByRole("checkbox"));
    await user.click(
      screen.getByRole("button", { name: "Proposer le finding" }),
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Une observation consultative ne constitue pas une preuve canonique.",
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "choisissez une observation admissible",
    );
  });

  it("shows a pending state while saving and clears it after a server error", async () => {
    const user = userEvent.setup();
    const pending: { resolve?: (response: Response) => void } = {};
    installFindingFetch(
      () =>
        new Promise<Response>((resolve) => {
          pending.resolve = resolve;
        }),
    );
    renderFindings();

    await screen.findByRole("checkbox");
    await user.type(screen.getByLabelText("Constat"), "Constat temporaire.");
    await user.click(
      screen.getByRole("button", { name: "Proposer le finding" }),
    );
    expect(
      screen.getByRole("button", { name: "Enregistrement…" }),
    ).toBeDisabled();
    await waitFor(() => expect(pending.resolve).toBeDefined());
    pending.resolve?.(errorResponse(422, "finding_invalid"));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Le finding ne respecte pas les règles de validation.",
    );
    expect(
      screen.getByRole("button", { name: "Proposer le finding" }),
    ).toBeEnabled();
  });
});
