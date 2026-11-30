import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  BootstrapActivityV1,
  BootstrapPlanState,
  BootstrapPlanV1,
  BootstrapSnapshotV1,
  IOCInventoryV1,
} from "../api/bootstrap";
import { BootstrapSection } from "./BootstrapSection";

const INVESTIGATION_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const SUBJECT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const RUN_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const SYNTHESIS_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
const DECISION_ID = "88888888-8888-4888-8888-888888888888";
const SNAPSHOT_ID = "99999999-9999-4999-8999-999999999999";
const CORRELATION_ID = "11111111-1111-4111-8111-111111111111";
const SHA256 = "a".repeat(64);

const URLS = {
  inventory: `/api/investigations/${INVESTIGATION_ID}/bootstrap/inventory`,
  plan: `/api/investigations/${INVESTIGATION_ID}/bootstrap/plan`,
  snapshot: `/api/investigations/${INVESTIGATION_ID}/bootstrap/snapshot`,
  activity: `/api/investigations/${INVESTIGATION_ID}/bootstrap/activity`,
  run: `/api/investigations/${INVESTIGATION_ID}/bootstrap/run`,
};

function makeInventory(): IOCInventoryV1 {
  return {
    schema_version: "vt-bootstrap-inventory.v1",
    generated_at: "2026-11-27T09:00:00Z",
    investigation_id: INVESTIGATION_ID,
    subject_id: SUBJECT_ID,
    production_run_id: RUN_ID,
    synthesis_artifact_id: SYNTHESIS_ID,
    pinned_synthesis_sha256: SHA256,
    workspace_binding_id: null,
    workspace_synthesis_sha256: null,
    seeds: [],
    discovered: [],
    limits: {
      max_iocs: 50,
      max_sources_per_ioc: 5,
      max_claims_per_ioc: 5,
      iocs_considered: 0,
      truncated: false,
    },
    limitations: [],
  };
}

function makePlan(state: BootstrapPlanState): BootstrapPlanV1 {
  const ready = state === "ready";
  return {
    schema_version: "vt-bootstrap-plan.v1",
    generated_at: "2026-11-27T09:30:00Z",
    investigation_id: INVESTIGATION_ID,
    state,
    envelope_version: ready ? 1 : null,
    envelope_approval_decision_id: ready ? DECISION_ID : null,
    disclosure_tlp: "amber",
    budget: { vt_units_remaining: 6, downloads_remaining: 1 },
    operations: [
      {
        operation_key: "op-1",
        ioc_id: "ioc-1",
        tool_name: "vt.object_report",
        schema_version: "1",
        arguments: {},
        status: "pending",
        reason: ready ? "pending" : "awaiting_g2",
        reserved_vt_units: 1,
        reserved_downloads: 0,
        requires_batch_evidence: false,
        route_status: "configured",
        limitations: [],
      },
    ],
    coverage: [],
    limits: {
      max_operations: 20,
      operations_planned: 1,
      operations_truncated: false,
      max_relationships_per_object: 10,
    },
    limitations: [],
  };
}

function makeSnapshot(): BootstrapSnapshotV1 {
  return {
    schema_version: "vt-bootstrap-snapshot.v1",
    snapshot_id: SNAPSHOT_ID,
    investigation_id: INVESTIGATION_ID,
    pinned_synthesis_sha256: SHA256,
    workspace_id: null,
    generated_at: "2026-11-27T10:00:00Z",
    plan_state: "ready",
    envelope_version: 1,
    inventory_sha256: "b".repeat(64),
    plan_sha256: "c".repeat(64),
    iocs: [],
    coverage: [],
    limits: {
      max_iocs: 50,
      iocs_included: 0,
      inventory_truncated: false,
      max_operations: 20,
      operations_recorded: 1,
      operations_truncated: false,
      stopped_reason: null,
    },
    limitations: [],
  };
}

function zeroCounts() {
  return {
    succeeded: 0,
    partial: 0,
    failed: 0,
    empty: 0,
    needs_review: 0,
    unavailable: 0,
    policy_denied: 0,
    running: 0,
    pending: 0,
  };
}

function makeActivity(
  overrides: Partial<BootstrapActivityV1> = {},
): BootstrapActivityV1 {
  return {
    schema_version: "vt-bootstrap-activity.v1",
    generated_at: "2026-11-27T10:05:00Z",
    investigation_id: INVESTIGATION_ID,
    plan_state: "ready",
    batch_state: "not_started",
    operations_planned: 1,
    operations_covered: 0,
    operations_recorded: 0,
    operations_remaining: 0,
    operations: zeroCounts(),
    iocs_planned: 0,
    iocs: zeroCounts(),
    last_activity_at: null,
    latest_snapshot_at: null,
    latest_snapshot_stopped_reason: null,
    attention: [],
    limitations: [],
    ...overrides,
  };
}

function interruptedActivity(): BootstrapActivityV1 {
  return makeActivity({
    batch_state: "interrupted",
    operations_planned: 10,
    operations_covered: 10,
    operations_recorded: 4,
    operations_remaining: 6,
    operations: {
      ...zeroCounts(),
      succeeded: 2,
      failed: 1,
      empty: 1,
      pending: 6,
    },
    iocs_planned: 10,
    iocs: {
      ...zeroCounts(),
      succeeded: 2,
      failed: 1,
      pending: 7,
    },
    last_activity_at: "2026-11-27T10:20:00Z",
    attention: [
      {
        operation_key: "op-failed",
        ioc_id: "ioc-failed",
        tool_name: "vt.object_report",
        status: "failed",
        invocation_id: "77777777-7777-4777-8777-777777777777",
        updated_at: "2026-11-27T10:19:00Z",
      },
    ],
  });
}

interface HarnessOptions {
  plan?: BootstrapPlanV1 | { status: number; code: string };
  runError?: { status: number; code: string };
  deferRun?: boolean;
  activity?: BootstrapActivityV1 | { status: number; code: string };
}

type PlanResponse = BootstrapPlanV1 | { status: number; code: string };
type ActivityResponse = BootstrapActivityV1 | { status: number; code: string };

function urlOf(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.toString();
  return input.url;
}

function errorResponse(status: number, code: string) {
  return Response.json(
    { detail: { code, message: `Refus simulé ${code}` } },
    { status },
  );
}

function createHarness(options: HarnessOptions = {}) {
  const requests: Array<{
    url: string;
    method: string;
    idempotencyKey: string | null;
    body: string | undefined;
  }> = [];
  let hasSnapshot = false;
  let runCount = 0;
  let pendingRun: (() => void) | null = null;
  let activityResponse: ActivityResponse = options.activity ?? makeActivity();

  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = urlOf(input);
    const method = init?.method ?? "GET";
    requests.push({
      url,
      method,
      idempotencyKey: new Headers(init?.headers).get("Idempotency-Key"),
      body: typeof init?.body === "string" ? init.body : undefined,
    });

    if (url === URLS.inventory) {
      return Promise.resolve(Response.json(makeInventory()));
    }
    if (url === URLS.plan) {
      const plan: PlanResponse = options.plan ?? makePlan("awaiting_g2");
      if ("status" in plan) {
        return Promise.resolve(errorResponse(plan.status, plan.code));
      }
      return Promise.resolve(Response.json(plan));
    }
    if (url === URLS.activity && method === "GET") {
      const activity: ActivityResponse = activityResponse;
      if ("status" in activity) {
        return Promise.resolve(errorResponse(activity.status, activity.code));
      }
      return Promise.resolve(Response.json(activity));
    }
    if (url === URLS.snapshot && method === "GET") {
      if (!hasSnapshot) {
        return Promise.resolve(
          errorResponse(404, "bootstrap_snapshot_not_found"),
        );
      }
      return Promise.resolve(Response.json(makeSnapshot()));
    }
    if (url === URLS.run && method === "POST") {
      runCount += 1;
      if (options.runError) {
        return Promise.resolve(
          errorResponse(options.runError.status, options.runError.code),
        );
      }
      hasSnapshot = true;
      if (options.deferRun) {
        return new Promise<Response>((resolve) => {
          pendingRun = () => resolve(Response.json(makeSnapshot()));
        });
      }
      return Promise.resolve(Response.json(makeSnapshot()));
    }
    return Promise.resolve(errorResponse(500, "unexpected_request"));
  });

  return {
    fetchMock,
    requests,
    runCount: () => runCount,
    resolveRun: () => pendingRun?.(),
    setActivity: (next: ActivityResponse) => {
      activityResponse = next;
    },
  };
}

function renderSection(options: HarnessOptions = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  vi.stubGlobal("crypto", { randomUUID: () => CORRELATION_ID });
  const harness = createHarness(options);
  vi.stubGlobal("fetch", harness.fetchMock);
  const result = render(
    <QueryClientProvider client={client}>
      <BootstrapSection investigationId={INVESTIGATION_ID} />
    </QueryClientProvider>,
  );
  return { ...result, ...harness };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("BootstrapSection — lancement du lot de lectures VT", () => {
  it.each([
    ["awaiting_g2", /Enveloppe G2 non approuvée/],
    ["empty", /L’inventaire IOC est vide/],
    ["blocked", /Le plan de bootstrap est bloqué/],
    ["unavailable", /Le plan de bootstrap est indisponible/],
  ] as const)(
    "désactive le lancement avec une raison quand le plan est %s",
    async (state, reason) => {
      const { requests } = renderSection({ plan: makePlan(state) });

      const start = await screen.findByRole("button", {
        name: "Lancer le lot de lectures VT",
      });
      expect(start).toBeDisabled();
      expect(screen.getByText(reason)).toBeInTheDocument();
      expect(
        requests.filter((request) => request.method === "POST"),
      ).toHaveLength(0);
    },
  );

  it("active le lancement quand le plan est prêt", async () => {
    renderSection({ plan: makePlan("ready") });

    expect(
      await screen.findByRole("button", {
        name: "Lancer le lot de lectures VT",
      }),
    ).toBeEnabled();
    expect(screen.getByText("Prêt")).toBeInTheDocument();
    expect(screen.queryByText(/Enveloppe G2 non approuvée/)).toBeNull();
  });

  it("confirme puis appelle POST /bootstrap/run une seule fois avec la clé d’idempotence", async () => {
    const user = userEvent.setup();
    const harness = renderSection({
      plan: makePlan("ready"),
      deferRun: true,
    });

    await user.click(
      await screen.findByRole("button", {
        name: "Lancer le lot de lectures VT",
      }),
    );

    expect(
      screen.getByText(/lectures et téléchargements VirusTotal réels/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Opérations couvertes : 1 sur 1 planifiée\(s\)/),
    ).toBeInTheDocument();
    const confirm = screen.getByRole("button", {
      name: "Confirmer le lancement",
    });
    expect(confirm).toBeDisabled();
    await user.click(
      screen.getByLabelText(/Je confirme lancer le lot de lectures VT/),
    );
    expect(confirm).toBeEnabled();

    const form = confirm.closest("form");
    if (!form) throw new Error("confirmation form missing");
    fireEvent.submit(form);
    fireEvent.submit(form);

    await waitFor(() => expect(harness.runCount()).toBe(1));
    expect(
      screen.getByRole("button", { name: "Lancement en cours…" }),
    ).toBeDisabled();

    harness.resolveRun();

    expect(
      await screen.findByText("Lot de lectures VT exécuté"),
    ).toBeInTheDocument();
    await waitFor(() => expect(harness.runCount()).toBe(1));
    const posts = harness.requests.filter(
      (request) => request.method === "POST",
    );
    expect(posts).toHaveLength(1);
    const post = posts[0];
    if (!post) throw new Error("run request missing");
    expect(post.url).toBe(URLS.run);
    expect(post.idempotencyKey).toBe(CORRELATION_ID);
    expect(post.body).toBeUndefined();
  });

  it("affiche l’erreur typée quand le lancement est refusé", async () => {
    const user = userEvent.setup();
    renderSection({
      plan: makePlan("ready"),
      runError: { status: 422, code: "bootstrap_state_unavailable" },
    });

    await user.click(
      await screen.findByRole("button", {
        name: "Lancer le lot de lectures VT",
      }),
    );
    await user.click(
      screen.getByLabelText(/Je confirme lancer le lot de lectures VT/),
    );
    await user.click(
      screen.getByRole("button", { name: "Confirmer le lancement" }),
    );

    expect(
      await screen.findByText("Lot de lectures VT refusé"),
    ).toBeInTheDocument();
    expect(screen.getByText("bootstrap_state_unavailable")).toBeInTheDocument();
    expect(
      screen.getByText(/Refus simulé bootstrap_state_unavailable/),
    ).toBeInTheDocument();
    expect(screen.queryByText("Lot de lectures VT exécuté")).toBeNull();
  });

  it("n’appelle pas le lot quand la confirmation est annulée", async () => {
    const user = userEvent.setup();
    const { requests } = renderSection({ plan: makePlan("ready") });

    await user.click(
      await screen.findByRole("button", {
        name: "Lancer le lot de lectures VT",
      }),
    );
    expect(
      screen.getByRole("button", { name: "Confirmer le lancement" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Annuler" }));

    expect(
      screen.queryByRole("button", { name: "Confirmer le lancement" }),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "Lancer le lot de lectures VT" }),
    ).toBeEnabled();
    expect(
      requests.filter((request) => request.method === "POST"),
    ).toHaveLength(0);
  });

  it("affiche l’erreur typée du plan sans proposer le lancement", async () => {
    renderSection({
      plan: { status: 409, code: "bootstrap_state_unavailable" },
    });

    expect(
      await screen.findByText("Plan de bootstrap indisponible"),
    ).toBeInTheDocument();
    expect(screen.getByText("bootstrap_state_unavailable")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Lancer le lot de lectures VT",
      }),
    ).toBeNull();
  });
});

describe("BootstrapSection — compte rendu du lot VT (M25-F23)", () => {
  it("affiche le compte rendu d’un lot interrompu et propose la reprise", async () => {
    const user = userEvent.setup();
    renderSection({ plan: makePlan("ready"), activity: interruptedActivity() });

    expect(
      await screen.findByText(
        /Lot interrompu à 4\/10 opérations consignées · 6 restante\(s\)/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /Réussies : 2 · Échouées : 1 · Vides : 1 · En attente : 6/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("IOC (10)")).toBeInTheDocument();
    expect(
      screen.getByText(/Réussis : 2 · Échoués : 1 · En attente : 7/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Dernière activité consignée/)).toBeInTheDocument();
    expect(screen.getByText("Opérations à revoir")).toBeInTheDocument();

    const resume = screen.getByRole("button", {
      name: "Reprendre les opérations restantes (6)",
    });
    expect(resume).toBeEnabled();
    await user.click(resume);

    expect(
      screen.getByText(
        /Le lot reprend 6 opération\(s\) restante\(s\) sur 10 couverte\(s\)/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /rejouées depuis le journal sans second appel VirusTotal/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Confirmer la reprise" }),
    ).toBeDisabled();
  });

  it("affiche une jauge dérivée des opérations journalisées pendant le lot", async () => {
    const user = userEvent.setup();
    const harness = renderSection({ plan: makePlan("ready"), deferRun: true });

    await user.click(
      await screen.findByRole("button", {
        name: "Lancer le lot de lectures VT",
      }),
    );
    await user.click(
      screen.getByLabelText(/Je confirme lancer le lot de lectures VT/),
    );
    const confirm = screen.getByRole("button", {
      name: "Confirmer le lancement",
    });
    const form = confirm.closest("form");
    if (!form) throw new Error("confirmation form missing");
    fireEvent.submit(form);
    await waitFor(() => expect(harness.runCount()).toBe(1));

    expect(
      await screen.findByText("Lot en cours : 0/1 opérations consignées"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Opérations consignées")).toBeInTheDocument();

    harness.setActivity(
      makeActivity({
        batch_state: "running_or_interrupted",
        operations_covered: 1,
        operations_recorded: 1,
        operations_remaining: 0,
        operations: { ...zeroCounts(), succeeded: 1 },
        iocs_planned: 1,
        iocs: { ...zeroCounts(), succeeded: 1 },
        last_activity_at: "2026-11-27T10:20:00Z",
      }),
    );
    await user.click(
      screen.getByRole("button", { name: "Actualiser le compte rendu" }),
    );

    expect(
      await screen.findByText("Lot en cours : 1/1 opérations consignées"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Réussies : 1/)).toBeInTheDocument();

    harness.setActivity(
      makeActivity({
        batch_state: "completed",
        operations_covered: 1,
        operations_recorded: 1,
        operations_remaining: 0,
        operations: { ...zeroCounts(), succeeded: 1 },
        iocs_planned: 1,
        iocs: { ...zeroCounts(), succeeded: 1 },
        last_activity_at: "2026-11-27T10:20:00Z",
        latest_snapshot_at: "2026-11-27T10:21:00Z",
      }),
    );
    harness.resolveRun();
    expect(
      await screen.findByText("Lot de lectures VT exécuté"),
    ).toBeInTheDocument();
  });

  it("désactive la reprise quand toutes les opérations couvertes sont consignées", async () => {
    renderSection({
      plan: makePlan("ready"),
      activity: makeActivity({
        batch_state: "completed",
        operations_covered: 1,
        operations_recorded: 1,
        operations_remaining: 0,
        operations: { ...zeroCounts(), succeeded: 1 },
        iocs_planned: 1,
        iocs: { ...zeroCounts(), succeeded: 1 },
        last_activity_at: "2026-11-27T10:20:00Z",
        latest_snapshot_at: "2026-11-27T10:21:00Z",
      }),
    });

    const resume = await screen.findByRole("button", {
      name: "Reprendre les opérations restantes (0)",
    });
    expect(resume).toBeDisabled();
    expect(
      screen.getByText(
        /Toutes les opérations couvertes ont déjà un résultat consigné/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Lot terminé · 1\/1 opérations consignées/),
    ).toBeInTheDocument();
  });

  it("ne prétend pas qu’aucun lot n’a été exécuté quand des opérations sont journalisées", async () => {
    renderSection({
      plan: makePlan("ready"),
      activity: interruptedActivity(),
    });

    expect(
      await screen.findByText(
        /Le lot n’a pas été terminé : 4 opération\(s\) journalisée\(s\) sur 10/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/n’a pas encore été exécuté/)).toBeNull();
  });
});
