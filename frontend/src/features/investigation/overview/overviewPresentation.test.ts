import { describe, expect, it } from "vitest";

import type { TaskView } from "../api/tasks";
import {
  BOOTSTRAP_LIMIT_SOURCE_LABELS,
  EXTERNAL_MODEL_POLICY_SOURCE_LABELS,
  HASH_TYPE_LABELS,
  bootstrapProviderLabel,
  bootstrapRunBlockedReason,
  deriveNextSteps,
  deriveOverviewDecisions,
  verificationLabel,
  type NextStep,
  type NextStepsInput,
} from "./overviewPresentation";

const task = {
  id: "task-1",
  title: "Vérifier l’infrastructure",
  status: "ready",
  result_verification_status: "unverified",
  result_refs: [] as TaskView["result_refs"],
} as const;

describe("labels de source bootstrap", () => {
  it("traduit les sources et fournisseurs techniques en libellés français", () => {
    expect(BOOTSTRAP_LIMIT_SOURCE_LABELS.settings_cap).toBe(
      "Plafond de configuration",
    );
    expect(EXTERNAL_MODEL_POLICY_SOURCE_LABELS.article_policy).toBe(
      "Politique de l’article",
    );
    expect(bootstrapProviderLabel("vt")).toBe("VirusTotal");
    expect(bootstrapProviderLabel("future_provider")).toBe("Autre fournisseur");
    expect(HASH_TYPE_LABELS.sha256).toBe("SHA-256");
  });
});

describe("bootstrapRunBlockedReason", () => {
  it("n’autorise le lancement que sur un plan prêt", () => {
    expect(bootstrapRunBlockedReason({ state: "ready" })).toBeNull();
    expect(bootstrapRunBlockedReason({ state: "empty" })).toMatch(
      /L’inventaire IOC est vide/,
    );
    expect(bootstrapRunBlockedReason({ state: "awaiting_g2" })).toMatch(
      /Enveloppe G2 non approuvée/,
    );
    expect(bootstrapRunBlockedReason({ state: "blocked" })).toMatch(
      /plan de bootstrap est bloqué/,
    );
    expect(bootstrapRunBlockedReason({ state: "unavailable" })).toMatch(
      /plan de bootstrap est indisponible/,
    );
  });
});

describe("deriveOverviewDecisions", () => {
  it("ne dérive aucune décision quand les projections sont vides", () => {
    expect(
      deriveOverviewDecisions({
        tasks: [],
        proposals: [],
        conflicts: [],
      }),
    ).toEqual([]);
  });

  it("lie une tâche en attente au plan et à son identifiant", () => {
    const decisions = deriveOverviewDecisions({
      tasks: [{ ...task, status: "awaiting_review" }],
      workspaceViewsAvailable: true,
    });

    expect(decisions).toEqual([
      {
        key: "task:task-1",
        label: "Examiner une tâche",
        detail: "Vérifier l’infrastructure",
        href: "?vue=plan&task=task-1",
      },
    ]);
  });

  it("oriente une proposition Bridge vers la revue de note", () => {
    const decisions = deriveOverviewDecisions({
      proposals: [
        {
          id: "proposal-1",
          task_id: "task-1",
          anchor: "Résumé",
          status: "proposed",
          proposed_text: "Résumé proposé par Bridge",
        },
      ],
    });

    expect(decisions[0]).toMatchObject({
      label: "Examiner une proposition Bridge",
      href: "?vue=opinion",
    });
  });

  it("oriente un conflit workspace vers sa résolution", () => {
    const decisions = deriveOverviewDecisions({
      conflicts: [
        {
          conflict_id: "conflict-1",
          path: "notes/hypothese.md",
          task_id: "task-1",
        },
      ],
    });

    expect(decisions[0]).toMatchObject({
      label: "Résoudre un conflit de note ou fichier",
      href: "?vue=workspace",
    });
  });

  it("propose le G2 initial seulement si la proposition est approuvable", () => {
    const decisions = deriveOverviewDecisions({
      workspace: { workspace_state: "bound", workspace_available: true },
      envelopeProposal: {
        already_approved: false,
        plan_state: "ready",
        covered_operations: 2,
      },
      envelopeAccessKind: "never_approved",
    });

    expect(decisions[0]).toMatchObject({
      label: "Examiner et approuver l’enveloppe G2",
      href: "#overview-g2-details",
    });
    expect(
      deriveOverviewDecisions({
        workspace: { workspace_state: "bound", workspace_available: true },
        envelopeProposal: {
          already_approved: false,
          plan_state: "awaiting_g2",
          covered_operations: 2,
        },
        envelopeAccessKind: "inactive",
      }),
    ).toEqual([]);
  });
});

function nextStepsInput(
  overrides: Partial<NextStepsInput> = {},
): NextStepsInput {
  return {
    agentStatus: "available",
    workspace: { workspace_state: "bound", workspace_available: true },
    envelopeProposal: { already_approved: false },
    envelopeAccessKind: "never_approved",
    hasBootstrapSnapshot: false,
    planCount: 0,
    taskCount: 0,
    hasActiveSession: false,
    ...overrides,
  };
}

function nextStep(steps: readonly NextStep[], key: NextStep["key"]): NextStep {
  const step = steps.find((candidate) => candidate.key === key);
  if (step === undefined) throw new Error(`missing next step ${key}`);
  return step;
}

describe("deriveNextSteps", () => {
  it("ordonne les cinq étapes et les marque terminées quand tout est prêt", () => {
    const steps = deriveNextSteps(
      nextStepsInput({
        envelopeProposal: { already_approved: true },
        envelopeAccessKind: "active",
        hasBootstrapSnapshot: true,
        planCount: 1,
        taskCount: 2,
        hasActiveSession: true,
      }),
    );

    expect(steps.map((step) => step.key)).toEqual([
      "host_workspace",
      "g2_envelope",
      "vt_reads",
      "bridge_plan",
      "operator_session",
    ]);
    expect(steps.map((step) => step.state)).toEqual([
      "done",
      "done",
      "done",
      "done",
      "done",
    ]);
  });

  it("bloque l’atelier quand l’agent hôte est indisponible", () => {
    const steps = deriveNextSteps(
      nextStepsInput({
        agentStatus: "unavailable",
        workspace: {
          workspace_state: "unbound",
          workspace_available: false,
        },
      }),
    );

    expect(nextStep(steps, "host_workspace")).toEqual({
      key: "host_workspace",
      label: "Agent hôte joignable et workspace lié",
      detail:
        "L’agent hôte du workspace ne répond pas : démarrez-le (docs/operations/workspace-agent.md) puis utilisez « Créer le workspace »",
      state: "blocked",
    });
  });

  it("demande de lier le workspace quand l’agent répond mais qu’il est absent", () => {
    const steps = deriveNextSteps(
      nextStepsInput({
        workspace: {
          workspace_state: "unbound",
          workspace_available: false,
        },
      }),
    );

    const workspaceStep = nextStep(steps, "host_workspace");
    expect(workspaceStep.state).toBe("todo");
    expect(workspaceStep.detail).toContain("« Créer le workspace »");
  });

  it("marque l’enveloppe G2 à faire tant qu’elle n’est pas active", () => {
    const neverApproved = nextStep(
      deriveNextSteps(nextStepsInput()),
      "g2_envelope",
    );
    expect(neverApproved.state).toBe("todo");
    expect(neverApproved.detail).toContain("Autorisations / budgets G2");

    const active = nextStep(
      deriveNextSteps(
        nextStepsInput({
          envelopeProposal: { already_approved: true },
          envelopeAccessKind: "active",
        }),
      ),
      "g2_envelope",
    );
    expect(active.state).toBe("done");
  });

  it("explique qu’une enveloppe révoquée exige une nouvelle décision", () => {
    const revoked = nextStep(
      deriveNextSteps(
        nextStepsInput({
          envelopeProposal: { already_approved: true },
          envelopeAccessKind: "revoked",
        }),
      ),
      "g2_envelope",
    );

    expect(revoked.state).toBe("todo");
    expect(revoked.detail).toContain("révoquée");
  });

  it("suit le lot de lectures VT par l’existence d’un snapshot", () => {
    const waiting = nextStep(deriveNextSteps(nextStepsInput()), "vt_reads");
    expect(waiting.state).toBe("todo");
    expect(waiting.detail).toContain("Bootstrap et inventaire IOC");

    const executed = nextStep(
      deriveNextSteps(nextStepsInput({ hasBootstrapSnapshot: true })),
      "vt_reads",
    );
    expect(executed.state).toBe("done");
  });

  it("exige un plan Bridge puis des tâches créées", () => {
    const withoutPlan = nextStep(
      deriveNextSteps(nextStepsInput()),
      "bridge_plan",
    );
    expect(withoutPlan.state).toBe("todo");
    expect(withoutPlan.detail).toContain("Demandez un plan à Bridge");

    const planOnly = nextStep(
      deriveNextSteps(nextStepsInput({ planCount: 1 })),
      "bridge_plan",
    );
    expect(planOnly.state).toBe("todo");
    expect(planOnly.detail).toContain("Acceptez le plan Bridge");

    const withTasks = nextStep(
      deriveNextSteps(nextStepsInput({ planCount: 1, taskCount: 2 })),
      "bridge_plan",
    );
    expect(withTasks.state).toBe("done");
  });

  it("attend une session opérateur active", () => {
    expect(
      nextStep(deriveNextSteps(nextStepsInput()), "operator_session").state,
    ).toBe("todo");
    expect(
      nextStep(
        deriveNextSteps(nextStepsInput({ hasActiveSession: true })),
        "operator_session",
      ).state,
    ).toBe("done");
  });
});

describe("verificationLabel", () => {
  it("n’appelle jamais une contribution non reliée à une tâche une preuve vérifiée", () => {
    expect(verificationLabel(undefined)).toBe("Non vérifié");
  });
});
