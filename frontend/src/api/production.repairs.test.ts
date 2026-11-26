import { afterEach, describe, expect, it, vi } from "vitest";

import {
  decideSubjectProductionRepair,
  promoteSubjectSourceAdditions,
  redecideSubjectProductionRouting,
  type PromoteSubjectSourceAdditionsRequest,
  type SubjectProductionRepairDecisionRequest,
  type SubjectProductionRoutingRedecisionRequest,
} from "./production";

interface FetchCall {
  input: RequestInfo | URL;
  init: RequestInit | undefined;
}

const calls: FetchCall[] = [];

function stubFetch(response: Response): void {
  vi.stubGlobal(
    "fetch",
    (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      calls.push({ input, init });
      return Promise.resolve(response);
    },
  );
}

afterEach(() => {
  calls.length = 0;
  vi.unstubAllGlobals();
});

function onlyCall(): FetchCall {
  const call = calls[0];
  if (call === undefined || calls.length !== 1) {
    throw new Error(
      `expected exactly one fetch call, received ${calls.length}`,
    );
  }
  return call;
}

function jsonBody(call: FetchCall): unknown {
  const body = call.init?.body;
  if (typeof body !== "string") {
    throw new Error("expected a JSON string request body");
  }
  return JSON.parse(body);
}

describe("production repair and routing requests", () => {
  it("posts a repair decision with an encoded repair key", async () => {
    stubFetch(Response.json({}));
    const body: SubjectProductionRepairDecisionRequest = {
      action: "replace",
      observed_artifact_id: "artifact-1",
      observed_pipeline_generation: 4,
      expected_effective_decision_id: null,
      reason: "Replacement source is verified",
      replacement_value: "https://example.test/source",
    };

    await decideSubjectProductionRepair("subject 1", "repair/key", body);

    const call = onlyCall();
    expect(call.input).toBe(
      "/api/subjects/subject%201/production/repairs/repair%2Fkey/decision",
    );
    expect(call.init?.method).toBe("POST");
    expect(jsonBody(call)).toEqual(body);
  });

  it("posts the routing redecision fence", async () => {
    stubFetch(
      Response.json({
        routing: { status: "decided" },
        resumed: false,
        resume: null,
      }),
    );
    const body: SubjectProductionRoutingRedecisionRequest = {
      expected_routing_decision_id: "decision-1",
      expected_decision_hash: "hash-1",
      expected_pipeline_generation: 4,
      expected_run_version: 8,
    };

    await redecideSubjectProductionRouting("subject-1", body);

    const call = onlyCall();
    expect(call.input).toBe(
      "/api/subjects/subject-1/production/routing/redecide",
    );
    expect(call.init?.method).toBe("POST");
    expect(jsonBody(call)).toEqual(body);
  });

  it("posts source addition promotion with its base artifact fence", async () => {
    stubFetch(
      Response.json({
        production_run_id: "run-1",
        request_id: "request-1",
        source_additions_hash: "manifest-hash",
        already_promoted: false,
        routing: null,
        resumed: true,
        resume: null,
      }),
    );
    const body: PromoteSubjectSourceAdditionsRequest = {
      production_run_id: "run-1",
      request_id: "request-1",
      expected_pipeline_generation: 4,
      base_artifacts: [
        {
          stage: "references",
          artifact_id: "artifact-1",
          canonical_sha256: "sha-1",
        },
        {
          stage: "extraction",
          artifact_id: "artifact-2",
          canonical_sha256: "sha-2",
        },
        {
          stage: "relevance_projection",
          artifact_id: "artifact-3",
          canonical_sha256: "sha-3",
        },
      ],
      manifest_hash: "manifest-hash",
    };

    await promoteSubjectSourceAdditions("subject-1", body);

    const call = onlyCall();
    expect(call.input).toBe(
      "/api/subjects/subject-1/production/source-additions/promote",
    );
    expect(call.init?.method).toBe("POST");
    expect(jsonBody(call)).toEqual(body);
  });

  it("preserves backend 409 detail codes for callers", async () => {
    stubFetch(
      Response.json(
        {
          detail: {
            code: "production_routing_redecision_stale",
            message: "Stale",
          },
        },
        { status: 409 },
      ),
    );

    await expect(
      redecideSubjectProductionRouting("subject-1", {
        expected_routing_decision_id: "decision-1",
        expected_decision_hash: "hash-1",
        expected_pipeline_generation: 4,
        expected_run_version: 8,
      }),
    ).rejects.toMatchObject({
      code: "production_routing_redecision_stale",
      status: 409,
    });
  });
});
