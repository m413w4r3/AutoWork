import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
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

interface HarnessOptions {
  plan?: BootstrapPlanV1 | { status: number; code: string };
  runError?: { status: number; code: string };
  deferRun?: boolean;
}

type PlanResponse = BootstrapPlanV1 | { status: number; code: string };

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
