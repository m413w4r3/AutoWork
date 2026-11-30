import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { OpinionVersionV1 } from "./types";
import { OpinionCurrentPublicationRebaseAction } from "./OpinionCurrentPublicationRebaseAction";

const OPINION_ID = "22222222-2222-4222-8222-222222222222";
const INVESTIGATION_ID = "11111111-1111-4111-8111-111111111111";
const NOTE_ID = "55555555-5555-4555-8555-555555555555";

function makeOpinion(
  overrides: Partial<OpinionVersionV1> = {},
): OpinionVersionV1 {
  const opinion: OpinionVersionV1 = {
    schema: "analyst-opinion.v1",
    id: OPINION_ID,
    version: 3,
    investigation_id: INVESTIGATION_ID,
    synthesis_artifact_id: "33333333-3333-4333-8333-333333333333",
    synthesis_sha256: "a".repeat(64),
    base_publication_artifact_id: "44444444-4444-4444-8444-444444444444",
    base_publication_sha256: "b".repeat(64),
    blocks: [],
    unresolved_points: [],
    author_id: "editor:fixture",
    reviewer_id: null,
    status: "draft",
    created_at: "2026-11-30T00:00:00Z",
    content_sha256: "c".repeat(64),
    renderable_blocks: [],
    provenance: {
      investigation_id: INVESTIGATION_ID,
      synthesis_artifact_id: "33333333-3333-4333-8333-333333333333",
      synthesis_sha256: "a".repeat(64),
      base_publication_artifact_id: "44444444-4444-4444-8444-444444444444",
      base_publication_sha256: "b".repeat(64),
    },
    observations: [
      {
        id: NOTE_ID,
        anchor: "section:1:paragraph:0002",
        text: "La Note doit être relue après le changement d’ancre.",
        state: "unresolved",
        relation: "unresolved",
        finding_refs: [],
        evidence_refs: [],
      },
    ],
  };
  return {
    ...opinion,
    ...overrides,
    provenance: { ...opinion.provenance, ...overrides.provenance },
  };
}

function jsonResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    headers: { get: () => "application/json" },
    json: () => Promise.resolve(body),
  } as unknown as Response;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("OpinionCurrentPublicationRebaseAction", () => {
  it("confirms, sends the Opinion CAS and lists Notes returned for review", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      jsonResponse({
        draft: {
          id: OPINION_ID,
          version: 4,
          status: "draft",
          content_sha256: "d".repeat(64),
        },
        rebase: {
          corrected_anchor: null,
          analyst_observation_ids_requiring_review: [NOTE_ID],
          human_review_required: true,
        },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    const user = userEvent.setup();
    const opinion = makeOpinion();
    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <OpinionCurrentPublicationRebaseAction opinion={opinion} stale />
      </QueryClientProvider>,
    );

    await user.click(
      screen.getByRole("button", {
        name: "Actualiser l’Avis sur la publication courante",
      }),
    );
    expect(
      screen.getByText(/Elle ne l’approuve ni ne la publie/),
    ).toBeVisible();
    expect(fetchMock).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", { name: "Confirmer l’actualisation" }),
    );

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(url).toBe(`/api/opinions/${OPINION_ID}/rebase-current-publication`);
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body)) as unknown).toEqual({
      expected_version: 3,
      expected_sha256: "c".repeat(64),
    });

    const rebasedOpinion = makeOpinion({
      version: 4,
      content_sha256: "d".repeat(64),
      observations: [
        {
          id: NOTE_ID,
          anchor: "section:1:paragraph:0002",
          text: "La Note doit être relue après le changement d’ancre.",
          state: "unresolved",
          relation: "unresolved",
          finding_refs: [],
          evidence_refs: [],
          anchor_review_required: true,
        },
      ],
    });
    rerender(
      <QueryClientProvider client={queryClient}>
        <OpinionCurrentPublicationRebaseAction
          opinion={rebasedOpinion}
          stale={false}
        />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText("Avis v4 créé en brouillon.", { exact: false }),
    ).toBeVisible();
    expect(
      screen.getByRole("region", { name: "Notes à revoir" }),
    ).toHaveTextContent("section:1:paragraph:0002 · À revoir");
    expect(
      screen.getByText("La Note doit être relue après le changement d’ancre."),
    ).toBeVisible();
  });
});
