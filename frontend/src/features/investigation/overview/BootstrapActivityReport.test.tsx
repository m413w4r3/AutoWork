import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { BootstrapActivityV1 } from "../api/bootstrap";
import { BootstrapActivityReport } from "./BootstrapActivityReport";

const counts = {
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

const activity: BootstrapActivityV1 = {
  schema_version: "vt-bootstrap-activity.v2",
  generated_at: "2026-12-01T10:00:00Z",
  investigation_id: "00000000-0000-4000-8000-000000000001",
  plan_state: "ready",
  batch_state: "completed",
  operations_planned: 0,
  operations_covered: 0,
  operations_recorded: 0,
  operations_remaining: 0,
  operations: counts,
  iocs_planned: 1,
  iocs: counts,
  last_activity_at: null,
  latest_snapshot_at: "2026-12-01T10:00:00Z",
  latest_snapshot_stopped_reason: null,
  pcap_phase: {
    present: 2,
    eligible: 2,
    planned: 2,
    processed: 2,
    outcomes: {
      no_capture: 0,
      evidence_unavailable: 0,
      capability_disabled: 0,
      route_unavailable: 0,
      quota: 0,
      policy_denied: 0,
      fetch_failed: 0,
      sandbox_not_found: 1,
      acquired: 1,
    },
    limitations: [],
  },
  attention: [],
  limitations: [],
};

describe("BootstrapActivityReport PCAP phase", () => {
  it("shows announced candidates separately from verified quarantined acquisitions", () => {
    render(
      <BootstrapActivityReport
        activity={activity}
        running={false}
        coveredFallback={0}
        onRefresh={vi.fn()}
        refreshing={false}
      />,
    );

    const phase = screen.getByRole("region", {
      name: "Phase de récupération des PCAP",
    });
    expect(within(phase).getByText(/Captures acquises et vérifiées : 1/)).toBeInTheDocument();
    expect(
      within(phase).getByText(/Sandbox introuvable \(lecture échouée\) : 1/),
    ).toBeInTheDocument();
    expect(
      within(phase).getByText(/Une acquisition est comptée après la lecture/),
    ).toBeInTheDocument();
  });
});
