import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  bodyOf,
  createTestQueryClient,
  errorResponse,
  headersOf,
  installFetch,
  jsonResponse,
  wrapperFor,
} from "../api/testSupport";
import { PlanPanel } from "./PlanPanel";
import { INVESTIGATION_ID, makeTask } from "../tasks/testFixtures";

afterEach(() => {
  vi.unstubAllGlobals();
});

const PLAN_V1_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const PLAN_V2_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const INVOCATION_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
const DECISION_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const PLAN_SHA = "f".repeat(64);

const LEADS = [
  {
    title: "Analyser le dropper",
    objective: "Identifier le packer du binaire.",
    cti_justification: "Le claim 1 décrit un chargeur non documenté.",
    claim_refs: ["claim-1"],
    start_evidence_refs: ["obs-1"],
    sample_refs: ["a".repeat(64)],
    tools: ["floss", "ghidra"],
    preconditions: ["Échantillon en quarantaine"],
    interest: "Découvrir le protocole C2.",
    conclusion_criteria: "Chaîne d’infection établie.",
    limits: "Pas d’exécution sur l’hôte.",
    depends_on: [],
    lead_id: "lead-a",
  },
  {
    title: "Pivoter sur le domaine",
    objective: "",
    cti_justification: "",
    claim_refs: [],
    start_evidence_refs: [],
    sample_refs: [],
    tools: [],
    preconditions: [],
    interest: "",
    conclusion_criteria: "",
    limits: "",
    depends_on: ["lead-a"],
  },
];

function planSummary(version: number, versionId: string, current: boolean) {
  return {
    plan_version_id: versionId,
    investigation_id: INVESTIGATION_ID,
    version,
    schema_version: "investigation-plan.v1",
    content_sha256: PLAN_SHA,
    parse_status: "partially_parsed",
    source_invocation_id: INVOCATION_ID,
    source_observation_id: "ffffffff-ffff-4fff-8fff-ffffffffffff",
    supersedes_id: null,
    created_at: "2026-11-22T10:00:00Z",
    lead_count: LEADS.length,
    current,
  };
}

function planDetail(version: number, versionId: string, current: boolean) {
  return {
    ...planSummary(version, versionId, current),
    content: {
      schema_version: "investigation-plan.v1",
      investigation_id: INVESTIGATION_ID,
      version,
      leads: LEADS,
    },
  };
}

function emptyPage() {
  return { items: [], total: 0 };
}

function consultationRow(overrides: Partial<Record<string, unknown>> = {}) {
  return {
    investigation_id: INVESTIGATION_ID,
    invocation_id: INVOCATION_ID,
    operation_key: "advisor.consult:test",
    consultation_type: "draft_text",
    invocation_status: "failed",
    invocation_version: 1,
    visible_recovery_eligible: false,
    visible_recovery_disabled_reason: "L'invocation n'est pas récupérable.",
    requester_actor_kind: "human",
    requester_actor_id: "analyst",
    task_id: null,
    agent_session_id: null,
    call_observation_id: null,
    response_observation_id: null,
    parse_status: "unparsed",
    readable: false,
    usable: false,
    advisory_only: true,
    editorial_target: null,
    is_evidence: false,
    extracted_elements: [],
    contributions: [],
    limitations: [],
    reconciliation_state: "not_required",
    irrecoverable_declared: false,
    created_at: "2026-11-22T10:00:00Z",
    updated_at: "2026-11-22T10:00:00Z",
    response_observed_at: null,
    ...overrides,
  };
}

function renderPanel() {
  return render(<PlanPanel investigationId={INVESTIGATION_ID} />, {
    wrapper: wrapperFor(createTestQueryClient()),
  });
}

describe("PlanPanel request", () => {
  it("demande un plan avec la version d’état, l’idempotence et le libellé avis", async () => {
    const user = userEvent.setup();
    const recorder = installFetch(({ url, init }) => {
      const method = init?.method ?? "GET";
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans/request") && method === "POST") {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          invocation_id: INVOCATION_ID,
          invocation_status: "succeeded",
          idempotent_replay: false,
          advisor_parse_status: "unparsed",
          plan_parse_status: "unparsed",
          plan_version_id: null,
          plan_version: null,
          missing_fields: ["leads"],
          advice_only: true,
        });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [],
        });
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();

    await screen.findByText(/Aucun plan pour cette enquête/);
    await user.type(
      screen.getByLabelText(/Question facultative pour Bridge/),
      "Priorise le PCAP.",
    );
    await user.click(
      screen.getByRole("button", { name: "Demander un plan à Bridge" }),
    );

    expect(
      await screen.findByText(/Aucune version de plan n’a été créée/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Bridge a répondu par un avis non parsé/),
    ).toBeInTheDocument();
    const request = recorder.calls.find((call) =>
      call.url.endsWith("/plans/request"),
    );
    expect(request).toBeDefined();
    if (request === undefined) throw new Error("plan request was not sent");
    expect(bodyOf(request.init)).toEqual({
      expected_version: 7,
      question: "Priorise le PCAP.",
    });
    expect(headersOf(request.init)["Idempotency-Key"]).toBeTruthy();
  });

  it("signale un échec d’invocation au lieu d’un avis non parsé et laisse relancer", async () => {
    const user = userEvent.setup();
    const recorder = installFetch(({ url, init }) => {
      const method = init?.method ?? "GET";
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans/request") && method === "POST") {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          invocation_id: INVOCATION_ID,
          invocation_status: "failed",
          idempotent_replay: false,
          advisor_parse_status: "unparsed",
          plan_parse_status: "unparsed",
          plan_version_id: null,
          plan_version: null,
          missing_fields: [],
          advice_only: true,
        });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [],
        });
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();

    await screen.findByText(/Aucun plan pour cette enquête/);
    await user.click(
      screen.getByRole("button", { name: "Demander un plan à Bridge" }),
    );

    expect(
      await screen.findByText(
        /La demande n’a pas abouti : Bridge n’a pas été sollicité ou n’a pas répondu/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Bridge a répondu par un avis non parsé/),
    ).toBeNull();
    expect(screen.queryByText(/avis non probant/)).toBeNull();

    const requestCalls = () =>
      recorder.calls.filter(
        (call) =>
          call.url.endsWith("/plans/request") && call.init?.method === "POST",
      );
    // The first click submits exactly once; no automatic replay.
    expect(requestCalls()).toHaveLength(1);
    // The button stays available for a deliberate relaunch.
    await user.click(
      screen.getByRole("button", { name: "Demander un plan à Bridge" }),
    );
    await waitFor(() => expect(requestCalls()).toHaveLength(2));
    expect(
      await screen.findByText(/La demande n’a pas abouti/),
    ).toBeInTheDocument();
  });
});

describe("PlanPanel consultation ledger", () => {
  it("libelle un échec avant réponse au lieu d’un avis non parsé", async () => {
    const user = userEvent.setup();
    installFetch(({ url }) => {
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [
            consultationRow(),
            consultationRow({
              invocation_id: "99999999-9999-4999-8999-999999999999",
              operation_key: "advisor.consult:answered",
              invocation_status: "succeeded",
              parse_status: "unparsed",
              readable: true,
            }),
          ],
        });
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();

    await user.click(
      await screen.findByText(/Registre des consultations Bridge \(2\)/),
    );

    const failedRow = screen.getByText(/Échec avant réponse/).closest("li");
    expect(failedRow).not.toBeNull();
    expect(
      within(failedRow as HTMLElement).getByText(/Échec · Échec avant réponse/),
    ).toBeVisible();
    expect(
      within(failedRow as HTMLElement).queryByText(
        /Non parsé — avis seulement/,
      ),
    ).toBeNull();

    // A succeeded invocation with an unreadable answer keeps the old wording.
    const answeredRow = screen
      .getByText(/Non parsé — avis seulement/)
      .closest("li");
    expect(answeredRow).not.toBeNull();
    expect(
      within(answeredRow as HTMLElement).getByText(/Réussi · Non parsé/),
    ).toBeVisible();
  });

  it("explique une récupération Bridge impossible et permet la décision irrécoverable", async () => {
    const user = userEvent.setup();
    const archiveId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    let declaredIrrecoverable = false;
    const recorder = installFetch(({ url, init }) => {
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [
            consultationRow({
              invocation_status: declaredIrrecoverable
                ? "failed"
                : "needs_review",
              invocation_version: declaredIrrecoverable ? 5 : 4,
              visible_recovery_eligible: !declaredIrrecoverable,
              visible_recovery_disabled_reason: null,
              call_observation_id: archiveId,
              reconciliation_state: declaredIrrecoverable
                ? "recorded"
                : "required",
              irrecoverable_declared: declaredIrrecoverable,
            }),
          ],
        });
      }
      if (
        url.endsWith(
          `/operator/invocations/${INVOCATION_ID}/recovery/visible`,
        ) &&
        init?.method === "POST"
      ) {
        return errorResponse(409, "bridge_run_unresolved");
      }
      if (
        url.endsWith(`/invocations/${INVOCATION_ID}/reconcile`) &&
        init?.method === "POST"
      ) {
        declaredIrrecoverable = true;
        return jsonResponse({
          invocation_id: INVOCATION_ID,
          status: "failed",
          version: 5,
          outcome: "declare_irrecoverable",
          response_refs: [],
        });
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();
    await user.click(
      await screen.findByText(/Registre des consultations Bridge \(1\)/),
    );

    const reviewRow = screen.getByText(/Récupération à tenter/).closest("li");
    expect(reviewRow).not.toBeNull();
    expect(
      within(reviewRow as HTMLElement).getByText(
        /Revue humaine requise · Récupération à tenter/,
      ),
    ).toBeVisible();
    expect(
      within(reviewRow as HTMLElement).queryByText(/Échec avant réponse/),
    ).toBeNull();
    expect(
      within(reviewRow as HTMLElement).getByText(archiveId),
    ).toBeVisible();

    const recoveryForm = screen
      .getByRole("button", { name: "Récupérer la réponse visible" })
      .closest("form");
    if (!(recoveryForm instanceof HTMLFormElement)) {
      throw new Error("the recovery control should belong to a form");
    }
    await user.type(
      within(recoveryForm).getByLabelText("Motif de récupération"),
      "Vérifier si Bridge a capturé la réponse.",
    );
    await user.click(within(recoveryForm).getByRole("checkbox"));
    await user.click(
      within(recoveryForm).getByRole("button", {
        name: "Récupérer la réponse visible",
      }),
    );
    expect(
      await screen.findByText(/le run Bridge associé n'a pas pu être résolu/i),
    ).toBeVisible();
    expect(
      screen.getByText(/Relancez cette consultation depuis le registre/),
    ).toBeVisible();

    const decisionForm = screen
      .getByRole("button", { name: "Déclarer la consultation irrécupérable" })
      .closest("form");
    if (!(decisionForm instanceof HTMLFormElement)) {
      throw new Error("the irrecoverable decision should belong to a form");
    }
    await user.type(
      within(decisionForm).getByLabelText("Motif de déclaration irrécupérable"),
      "Bridge ne fournit aucun aperçu récupérable.",
    );
    await user.click(
      within(decisionForm).getByRole("button", {
        name: "Déclarer la consultation irrécupérable",
      }),
    );

    expect(
      await screen.findByText(
        /Consultation déclarée irrécupérable.*sans conclure au résultat de Bridge/,
      ),
    ).toBeVisible();
    expect(
      await screen.findByText(/Décision humaine : consultation irrécupérable/),
    ).toBeVisible();
    expect(screen.getByText(archiveId)).toBeVisible();
    const decisionCall = recorder.calls.find((call) =>
      call.url.endsWith(`/invocations/${INVOCATION_ID}/reconcile`),
    );
    expect(bodyOf(decisionCall?.init)).toEqual({
      expected_version: 4,
      outcome: "declare_irrecoverable",
      reason: "Bridge ne fournit aucun aperçu récupérable.",
      response_refs: [],
    });
    expect(headersOf(decisionCall?.init)["Idempotency-Key"]).toBeTruthy();
  });

  it("explique quand Bridge ne fournit aucun aperçu récupérable", async () => {
    const user = userEvent.setup();
    installFetch(({ url, init }) => {
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [
            consultationRow({
              invocation_status: "needs_review",
              invocation_version: 4,
              visible_recovery_eligible: true,
              visible_recovery_disabled_reason: null,
            }),
          ],
        });
      }
      if (
        url.endsWith(
          `/operator/invocations/${INVOCATION_ID}/recovery/visible`,
        ) &&
        init?.method === "POST"
      ) {
        return errorResponse(409, "recovery_unavailable");
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();
    await user.click(
      await screen.findByText(/Registre des consultations Bridge \(1\)/),
    );
    const recoveryForm = screen
      .getByRole("button", { name: "Récupérer la réponse visible" })
      .closest("form");
    if (!(recoveryForm instanceof HTMLFormElement)) {
      throw new Error("the recovery control should belong to a form");
    }
    await user.type(
      within(recoveryForm).getByLabelText("Motif de récupération"),
      "Vérifier si Bridge a capturé la réponse.",
    );
    await user.click(within(recoveryForm).getByRole("checkbox"));
    await user.click(
      within(recoveryForm).getByRole("button", {
        name: "Récupérer la réponse visible",
      }),
    );

    expect(
      await screen.findByText(
        /Bridge n'a pas fourni d'aperçu textuel récupérable/,
      ),
    ).toBeVisible();
    expect(screen.queryByText(/Avis Bridge récupéré/)).toBeNull();
    expect(
      screen.getByText(/Relancez cette consultation depuis le registre/),
    ).toBeVisible();
  });

  it("demande un motif et une confirmation avant de récupérer un texte non probant", async () => {
    const user = userEvent.setup();
    const recoverySha = "a".repeat(64);
    const recorder = installFetch(({ url, init }) => {
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [
            consultationRow({
              invocation_status: "running",
              invocation_version: 4,
              visible_recovery_eligible: true,
              visible_recovery_disabled_reason: null,
            }),
            consultationRow({
              invocation_id: "99999999-9999-4999-8999-999999999999",
            }),
          ],
        });
      }
      if (
        url.endsWith(
          `/operator/invocations/${INVOCATION_ID}/recovery/visible`,
        ) &&
        init?.method === "POST"
      ) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          invocation_id: INVOCATION_ID,
          status: "succeeded",
          version: 5,
          text: "Réponse capturée dans Bridge.",
          sha256: recoverySha,
          response_observation_id: "ffffffff-ffff-4fff-8fff-ffffffffffff",
          provenance: "visible_recovery",
          actor_id: "human:analyst",
          reason: "Le texte restait visible dans Bridge",
          idempotent_replay: false,
          non_probative: true,
          is_evidence: false,
          canonical_promotion: false,
        });
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();
    await user.click(
      await screen.findByText(/Registre des consultations Bridge \(2\)/),
    );

    const button = screen.getAllByRole("button", {
      name: "Récupérer la réponse visible",
    });
    const recoveryButton = button[0];
    const ineligibleButton = button[1];
    if (recoveryButton === undefined || ineligibleButton === undefined) {
      throw new Error("both consultation recovery controls should be rendered");
    }
    expect(recoveryButton).toBeDisabled();
    expect(ineligibleButton).toBeDisabled();
    expect(
      screen.getByText(
        /Récupération désactivée : L'invocation n'est pas récupérable/,
      ),
    ).toBeVisible();

    const form = recoveryButton.closest("form");
    if (!(form instanceof HTMLFormElement)) {
      throw new Error("the recovery button should belong to a form");
    }
    await user.type(
      within(form).getByLabelText("Motif de récupération"),
      "Le texte restait visible dans Bridge",
    );
    expect(recoveryButton).toBeDisabled();
    await user.click(within(form).getByRole("checkbox"));
    expect(recoveryButton).toBeEnabled();
    await user.click(recoveryButton);

    expect(
      await screen.findByText("Avis Bridge récupéré — non probant"),
    ).toBeVisible();
    expect(screen.getByText(recoverySha)).toBeVisible();
    expect(screen.getByText("Réponse capturée dans Bridge.")).toBeVisible();
    const request = recorder.calls.find((item) =>
      item.url.endsWith(
        `/operator/invocations/${INVOCATION_ID}/recovery/visible`,
      ),
    );
    expect(request).toBeDefined();
    expect(bodyOf(request?.init)).toEqual({
      expected_version: 4,
      reason: "Le texte restait visible dans Bridge",
    });
    expect(headersOf(request?.init)["Idempotency-Key"]).toBeTruthy();
  });
});

function consultationResponseFixture(
  overrides: Partial<Record<string, unknown>> = {},
) {
  return {
    investigation_id: INVESTIGATION_ID,
    invocation_id: INVOCATION_ID,
    consultation_type: "critique",
    invocation_status: "succeeded",
    parse_status: "parsed",
    readable: true,
    usable: true,
    advisory_only: true,
    is_evidence: false,
    output_sha256: "a".repeat(64),
    response_observed_at: "2026-11-30T02:01:00Z",
    created_at: "2026-11-30T02:01:00Z",
    summary: "Le domaine observé est un leurre.",
    advisory_sections: [
      { heading: "Avis", text: "La piste reste incertaine." },
    ],
    critique_sections: [
      { heading: "Critique", text: "La preuve citée est faible." },
    ],
    action_items: ["Vérifier le domaine"],
    limitations: ["Aucune preuve canonique."],
    contributions: ["La piste reste incertaine."],
    text: "Texte intégral de l’avis Bridge.",
    text_truncated: false,
    elements_truncated: false,
    ...overrides,
  };
}

describe("PlanPanel Bridge response", () => {
  it("déplie la réponse stockée et la libelle non probante", async () => {
    const user = userEvent.setup();
    installFetch(({ url }) => {
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [
            consultationRow({
              consultation_type: "critique",
              invocation_status: "succeeded",
              parse_status: "parsed",
              readable: true,
              usable: true,
            }),
          ],
        });
      }
      if (url.endsWith(`/consultations/${INVOCATION_ID}/response`)) {
        return jsonResponse(
          consultationResponseFixture({
            text: "Texte <script>alert(1)</script> de l’avis Bridge.",
          }),
        );
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    const view = renderPanel();

    await user.click(
      await screen.findByText(/Registre des consultations Bridge \(1\)/),
    );
    await user.click(screen.getByText("Lire la réponse"));

    expect(
      await screen.findByText("Le domaine observé est un leurre."),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Avis Bridge — non probant ; le texte n’est pas une preuve",
      ),
    ).toBeVisible();
    expect(screen.getByText("La preuve citée est faible.")).toBeVisible();
    expect(screen.getByText("Vérifier le domaine")).toBeVisible();
    expect(screen.getByText("Aucune preuve canonique.")).toBeVisible();
    expect(screen.getByText("a".repeat(64))).toBeVisible();
    await user.click(screen.getByText("Texte intégral de la réponse"));
    expect(
      await screen.findByText(
        "Texte <script>alert(1)</script> de l’avis Bridge.",
      ),
    ).toBeVisible();
    expect(view.container.querySelector("script")).toBeNull();
  });

  it("affiche un état d’erreur explicite quand la réponse est illisible", async () => {
    const user = userEvent.setup();
    installFetch(({ url }) => {
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [
            consultationRow({
              invocation_status: "succeeded",
              parse_status: "partially_parsed",
              readable: true,
              usable: true,
            }),
          ],
        });
      }
      if (url.endsWith(`/consultations/${INVOCATION_ID}/response`)) {
        return errorResponse(409, "consultation_response_unreadable");
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();

    await user.click(
      await screen.findByText(/Registre des consultations Bridge \(1\)/),
    );
    await user.click(screen.getByText("Lire la réponse"));

    expect(
      await screen.findByText(
        "Réponse illisible : Bridge n’a pas laissé de texte lisible.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/consultation_response_unreadable/)).toBeNull();
  });
});

describe("PlanPanel task context", () => {
  it("envoie la tâche choisie comme contexte et rejoue la même clé après un échec réseau", async () => {
    const user = userEvent.setup();
    const task = makeTask();
    let submits = 0;
    const recorder = installFetch(({ url, init }) => {
      const method = init?.method ?? "GET";
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans/request") && method === "POST") {
        submits += 1;
        if (submits === 1) throw new TypeError("Failed to fetch");
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          invocation_id: INVOCATION_ID,
          invocation_status: "succeeded",
          idempotent_replay: false,
          advisor_parse_status: "parsed",
          plan_parse_status: "parsed",
          plan_version_id: PLAN_V2_ID,
          plan_version: 2,
          missing_fields: [],
          advice_only: false,
        });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [],
        });
      }
      if (url.endsWith("/tasks")) {
        return jsonResponse({ items: [task], total: 1 });
      }
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();

    await screen.findByRole("option", {
      name: `${task.task_key} · ${task.title}`,
    });
    await user.selectOptions(
      screen.getByLabelText(/Tâche de contexte/),
      task.id,
    );
    await user.type(
      screen.getByLabelText(/Question facultative pour Bridge/),
      "Réviser le plan pour cette tâche.",
    );
    await user.click(
      screen.getByRole("button", { name: "Demander un plan à Bridge" }),
    );

    expect(await screen.findByText("État inconnu.")).toBeVisible();
    await user.click(
      screen.getByRole("button", { name: "Vérifier le registre" }),
    );
    await user.click(
      screen.getByRole("button", { name: "Réessayer avec la même clé" }),
    );

    expect(
      await screen.findByText(/Version 2 du plan enregistrée/),
    ).toBeVisible();
    const requests = recorder.calls.filter(
      (call) =>
        call.url.endsWith("/plans/request") && call.init?.method === "POST",
    );
    expect(requests).toHaveLength(2);
    const first = requests[0];
    const second = requests[1];
    if (first === undefined || second === undefined) {
      throw new Error("plan request was not sent twice");
    }
    expect(headersOf(first.init)["Idempotency-Key"]).toBeTruthy();
    expect(headersOf(second.init)["Idempotency-Key"]).toBe(
      headersOf(first.init)["Idempotency-Key"],
    );
    expect(bodyOf(second.init)).toEqual(bodyOf(first.init));
    expect(bodyOf(first.init)).toEqual({
      expected_version: 7,
      question: "Réviser le plan pour cette tâche.",
      context_task_id: task.id,
    });
  });

  it("présélectionne la tâche de contexte quand le lien de la carte navigue", async () => {
    const task = makeTask();
    installFetch(({ url }) => {
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({ current_version: null, plans: [] });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [],
        });
      }
      if (url.endsWith("/tasks")) {
        return jsonResponse({ items: [task], total: 1 });
      }
      return errorResponse(500, "unexpected_request");
    });

    try {
      renderPanel();
      await screen.findByRole("option", {
        name: `${task.task_key} · ${task.title}`,
      });

      window.history.pushState({}, "", `/?vue=plan&context_task_id=${task.id}`);
      act(() => {
        window.dispatchEvent(new PopStateEvent("popstate"));
      });

      await waitFor(() =>
        expect(screen.getByLabelText(/Tâche de contexte/)).toHaveValue(task.id),
      );
    } finally {
      window.history.pushState({}, "", "/");
    }
  });
});

describe("PlanPanel acceptance", () => {
  it("affiche les champs de piste et accepte la version courante sous CAS", async () => {
    const user = userEvent.setup();
    const recorder = installFetch(({ url, init }) => {
      const method = init?.method ?? "GET";
      if (url.endsWith(`/api/investigations/${INVESTIGATION_ID}`)) {
        return jsonResponse({ version: 7 });
      }
      if (url.endsWith(`/plans/${PLAN_V2_ID}/accept`) && method === "POST") {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          plan_version_id: PLAN_V2_ID,
          plan_version: 2,
          decision_id: DECISION_ID,
          tasks: [
            {
              task_id: "11111111-1111-4111-8111-111111111111",
              task_key: "lead-a",
              title: "Analyser le dropper",
              status: "ready",
              created: true,
            },
            {
              task_id: "22222222-2222-4222-8222-222222222222",
              task_key: "lead-b",
              title: "Pivoter sur le domaine",
              status: "proposed",
              created: true,
            },
          ],
          idempotent_replay: false,
        });
      }
      if (url.endsWith(`/plans/${PLAN_V1_ID}`)) {
        return jsonResponse(planDetail(1, PLAN_V1_ID, false));
      }
      if (url.endsWith(`/plans/${PLAN_V2_ID}`)) {
        return jsonResponse(planDetail(2, PLAN_V2_ID, true));
      }
      if (url.endsWith("/plans")) {
        return jsonResponse({
          current_version: 2,
          plans: [
            planSummary(1, PLAN_V1_ID, false),
            planSummary(2, PLAN_V2_ID, true),
          ],
        });
      }
      if (url.endsWith("/consultations")) {
        return jsonResponse({
          investigation_id: INVESTIGATION_ID,
          consultations: [],
        });
      }
      if (url.endsWith("/tasks")) return jsonResponse(emptyPage());
      return errorResponse(500, "unexpected_request");
    });

    renderPanel();

    expect(
      await screen.findByText("Piste 1 — Analyser le dropper"),
    ).toBeInTheDocument();
    const leadArticle = screen
      .getByText("Piste 1 — Analyser le dropper")
      .closest("article.m24-lead");
    expect(leadArticle).not.toBeNull();
    expect(
      within(leadArticle as HTMLElement).getByText("Floss · Ghidra"),
    ).toBeVisible();
    expect(
      within(leadArticle as HTMLElement).getByText("claim-1"),
    ).not.toBeVisible();
    await user.click(
      within(leadArticle as HTMLElement).getByText("Détails techniques", {
        selector: "summary",
      }),
    );
    expect(
      within(leadArticle as HTMLElement).getByText("claim-1"),
    ).toBeVisible();
    expect(
      within(leadArticle as HTMLElement).getByText("lead-a"),
    ).toBeVisible();
    for (const label of [
      "Objectif",
      "Justification CTI",
      "Références de claims",
      "Preuves de départ",
      "Échantillons",
      "Outils",
      "Préconditions",
      "Intérêt",
      "Critères de conclusion",
      "Limites",
      "Dépendances",
    ]) {
      expect(screen.getAllByText(label).length).toBeGreaterThan(0);
    }
    expect(screen.getAllByText("Non renseigné").length).toBeGreaterThan(0);

    await user.click(screen.getByRole("button", { name: /Version 1/ }));
    expect(
      await screen.findByText(/Version antérieure : lecture seule/),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Version 2/ }));
    await user.click(
      await screen.findByLabelText(
        /Je confirme l’acceptation de cette version/,
      ),
    );
    await user.click(
      screen.getByRole("button", {
        name: "Accepter le plan et créer les tâches",
      }),
    );

    expect(
      await screen.findByText(
        /Plan accepté : 2 tâche\(s\) créée\(s\), 0 déjà présente\(s\)/,
      ),
    ).toBeInTheDocument();
    const request = recorder.calls.find((call) =>
      call.url.endsWith(`/plans/${PLAN_V2_ID}/accept`),
    );
    expect(request).toBeDefined();
    if (request === undefined) throw new Error("accept was not sent");
    expect(bodyOf(request.init)).toEqual({ expected_sha256: PLAN_SHA });
    expect(headersOf(request.init)["Idempotency-Key"]).toBeTruthy();
  });
});
