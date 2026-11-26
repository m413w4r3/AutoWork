import {
  QueryClient,
  QueryClientProvider,
  useQueryClient,
} from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../api/editions";
import { archiveManualSourceContent } from "../../api/collection";
import {
  acquireSourceAddition,
  promoteSubjectSourceAdditions,
  recordSourceAdditionCandidate,
  redecideSubjectProductionRouting,
  selectSourceAddition,
  rebuildSubjectReferences,
} from "../../api/production";
import { RoutingSourceAdditionForm } from "./RoutingSourceAdditionForm";

vi.mock("../../api/collection", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/collection")>()),
  archiveManualSourceContent: vi.fn(),
}));

vi.mock("../../api/production", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/production")>();
  return {
    ...actual,
    acquireSourceAddition: vi.fn(),
    promoteSubjectSourceAdditions: vi.fn(),
    recordSourceAdditionCandidate: vi.fn(),
    redecideSubjectProductionRouting: vi.fn(),
    selectSourceAddition: vi.fn(),
    rebuildSubjectReferences: vi.fn(),
    usePromoteSubjectSourceAdditions: (subjectId: string) => {
      const queryClient = useQueryClient();
      return {
        mutateAsync: async (
          body: Parameters<typeof actual.promoteSubjectSourceAdditions>[1],
        ) => {
          const result = await vi.mocked(promoteSubjectSourceAdditions)(
            subjectId,
            body,
          );
          await queryClient.invalidateQueries({
            queryKey: ["production", subjectId],
          });
          return result;
        },
      };
    },
    useRedecideSubjectProductionRouting: (subjectId: string) => {
      const queryClient = useQueryClient();
      return {
        mutateAsync: async (
          body: Parameters<typeof actual.redecideSubjectProductionRouting>[1],
        ) => {
          const result = await vi.mocked(redecideSubjectProductionRouting)(
            subjectId,
            body,
          );
          await queryClient.invalidateQueries({
            queryKey: ["production", subjectId],
          });
          return result;
        },
      };
    },
  };
});

function renderForm(props: { subjectId?: string; productionRunId?: string }) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidateQueriesSpy = vi.spyOn(queryClient, "invalidateQueries");
  const result = render(
    <QueryClientProvider client={queryClient}>
      <RoutingSourceAdditionForm {...props} />
    </QueryClientProvider>,
  );
  return { ...result, queryClient, invalidateQueriesSpy };
}

const plan = {
  production_run_id: "run-1",
  subject_id: "subject-1",
  pipeline_generation: 12,
  source_additions_hash: "manifest-hash",
  base_artifacts: [
    {
      stage: "references" as const,
      artifact_id: "artifact-1",
      version: 3,
      input_hash: "input-hash",
      canonical_sha256: "sha256",
    },
  ],
  projected_artifacts: [],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("crypto", { randomUUID: () => "request-1" });
  vi.mocked(recordSourceAdditionCandidate).mockResolvedValue({ addition: {} });
  vi.mocked(selectSourceAddition).mockResolvedValue({ addition: {} });
  vi.mocked(acquireSourceAddition).mockResolvedValue({
    addition: {},
    promotion_plan: plan,
  });
  vi.mocked(promoteSubjectSourceAdditions).mockResolvedValue({
    production_run_id: "run-1",
    request_id: "request-1",
    source_additions_hash: "manifest-hash",
    already_promoted: false,
    resumed: true,
    resume: null,
    routing: {
      decision_id: "promotion-decision",
      decision_hash: "promotion-hash",
      pipeline_generation: 13,
      run_version: 5,
      status: "decided",
      publication_kind: "article",
      reason_code: null,
      policy_version: "v1",
      confirmed_ioc_count: 0,
      contextual_ioc_count: 0,
      ambiguous_ioc_count: 0,
      extraction_verification_state: "verified",
      sources: [],
    },
  });
  vi.mocked(redecideSubjectProductionRouting).mockResolvedValue({
    routing: {
      status: "decided",
      publication_kind: "article",
      reason_code: null,
      policy_version: "v1",
      confirmed_ioc_count: 0,
      contextual_ioc_count: 0,
      ambiguous_ioc_count: 0,
      extraction_verification_state: "verified",
      sources: [],
    },
    resumed: true,
    resume: { status: "resumed" },
  });
});

afterEach(() => vi.unstubAllGlobals());

describe("RoutingSourceAdditionForm", () => {
  it("is hidden without a subject id", () => {
    const { container } = renderForm({});
    expect(container).toBeEmptyDOMElement();
  });

  it("runs candidate, selection, acquisition, and promotion with one id and the plan fences", async () => {
    const user = userEvent.setup();
    const { invalidateQueriesSpy } = renderForm({
      subjectId: "subject-1",
      productionRunId: "run-1",
    });
    await user.type(
      screen.getByLabelText("URL"),
      "https://example.test/replacement",
    );
    await user.selectOptions(screen.getByLabelText("Niveau"), "supporting");
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));

    expect(
      await screen.findByText("Source ajoutée, routage débloqué."),
    ).toBeInTheDocument();
    expect(recordSourceAdditionCandidate).toHaveBeenCalledWith("subject-1", {
      production_run_id: "run-1",
      request_id: "request-1",
      url: "https://example.test/replacement",
      origin: "operator_url",
      kind: "publication",
      tier: "supporting",
      editorial_role: "primary",
    });
    expect(selectSourceAddition).toHaveBeenCalledWith("subject-1", {
      production_run_id: "run-1",
      request_id: "request-1",
      url: "https://example.test/replacement",
      criterion: "Source de remplacement fournie par l’opérateur",
    });
    expect(recordSourceAdditionCandidate).toHaveBeenCalledWith("subject-1", {
      production_run_id: "run-1",
      request_id: "request-1",
      url: "https://example.test/replacement",
      origin: "operator_url",
      kind: "publication",
      tier: "supporting",
      editorial_role: "primary",
    });
    expect(promoteSubjectSourceAdditions).toHaveBeenCalledWith("subject-1", {
      production_run_id: "run-1",
      request_id: "request-1",
      expected_pipeline_generation: 12,
      base_artifacts: [
        {
          stage: "references",
          artifact_id: "artifact-1",
          canonical_sha256: "sha256",
        },
      ],
      manifest_hash: "manifest-hash",
    });
    expect(invalidateQueriesSpy).toHaveBeenCalledWith({
      queryKey: ["production", "subject-1"],
    });
  });

  it("retries a failed promotion dispatch with the promoted routing fences", async () => {
    vi.mocked(promoteSubjectSourceAdditions).mockResolvedValueOnce({
      production_run_id: "run-1",
      request_id: "request-1",
      source_additions_hash: "manifest-hash",
      already_promoted: false,
      resumed: false,
      resume: { status: "dispatch_failed" },
      routing: {
        decision_id: "promotion-decision",
        decision_hash: "promotion-hash",
        pipeline_generation: 13,
        run_version: 5,
        status: "decided",
        publication_kind: "article",
        reason_code: null,
        policy_version: "v1",
        confirmed_ioc_count: 0,
        contextual_ioc_count: 0,
        ambiguous_ioc_count: 0,
        extraction_verification_state: "verified",
        sources: [],
      },
    });
    const user = userEvent.setup();
    const { invalidateQueriesSpy } = renderForm({
      subjectId: "subject-1",
      productionRunId: "run-1",
    });
    await user.type(
      screen.getByLabelText("URL"),
      "https://example.test/replacement",
    );
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));

    expect(
      await screen.findByText(
        "Routage débloqué, mais la reprise n'a pas pu être lancée.",
      ),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Relancer la reprise" }),
    );
    expect(
      await screen.findByText("La production reprend."),
    ).toBeInTheDocument();
    expect(redecideSubjectProductionRouting).toHaveBeenCalledWith("subject-1", {
      expected_routing_decision_id: "promotion-decision",
      expected_decision_hash: "promotion-hash",
      expected_pipeline_generation: 13,
      expected_run_version: 5,
    });
    expect(invalidateQueriesSpy).toHaveBeenCalledWith({
      queryKey: ["production", "subject-1"],
    });
  });

  it("sends a selected file as base64 with its MIME type and source URL", async () => {
    const user = userEvent.setup();
    renderForm({ subjectId: "subject-1", productionRunId: "run-1" });
    await user.type(screen.getByLabelText("URL"), "https://example.test/page");
    const file = new File(["<html>contenu</html>"], "page.html", {
      type: "text/html",
    });
    await user.upload(
      screen.getByLabelText("Contenu fourni manuellement"),
      file,
    );
    expect(
      screen.getByText(`page.html — ${file.size} octets`),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));

    expect(
      await screen.findByText("Source ajoutée, routage débloqué."),
    ).toBeInTheDocument();
    expect(recordSourceAdditionCandidate).toHaveBeenCalledWith("subject-1", {
      production_run_id: "run-1",
      request_id: "request-1",
      url: "https://example.test/page",
      origin: "manual_archive",
      kind: "publication",
      tier: "core",
      editorial_role: "primary",
    });
    expect(acquireSourceAddition).toHaveBeenCalledWith("subject-1", {
      production_run_id: "run-1",
      request_id: "request-1",
      url: "https://example.test/page",
      manual_content_base64: btoa("<html>contenu</html>"),
      declared_mime_type: "text/html",
      final_url: "https://example.test/page",
    });
  });

  it("archives an existing collection then rebuilds references without source addition calls", async () => {
    vi.mocked(archiveManualSourceContent).mockResolvedValue({
      id: "collection-1",
      state: "archived",
      error_reason: null,
    } as never);
    vi.mocked(rebuildSubjectReferences).mockResolvedValue({
      references_artifact_id: "artifact-refs",
      changed: true,
      restored_source_count: 1,
      recommended_retry_stage: "extraction",
    });
    const user = userEvent.setup();
    const queryClient = new QueryClient();
    const invalidateQueriesSpy = vi.spyOn(queryClient, "invalidateQueries");
    render(
      <QueryClientProvider client={queryClient}>
        <RoutingSourceAdditionForm
          subjectId="subject-1"
          productionRunId="run-1"
          initialUrl="https://example.test/page"
          mode="content"
          collectionId="collection-1"
          requireManualFile
        />
      </QueryClientProvider>,
    );
    const file = new File(["<html>page</html>"], "page.html", {
      type: "text/html",
    });
    await user.upload(
      screen.getByLabelText("Page enregistrée (HTML ou PDF)"),
      file,
    );
    fireEvent.submit(
      screen
        .getByRole("button", { name: "Envoyer le contenu" })
        .closest("form")!,
    );
    expect(archiveManualSourceContent).toHaveBeenCalled();
    expect(
      await screen.findByText(/Page archivée ; références reconstruites/),
    ).toBeInTheDocument();
    expect(archiveManualSourceContent).toHaveBeenCalledWith(
      "subject-1",
      "collection-1",
      {
        content: file,
        declaredMimeType: "text/html",
        finalUrl: "https://example.test/page",
      },
    );
    expect(rebuildSubjectReferences).toHaveBeenCalledWith("subject-1", {
      resume: true,
    });
    expect(recordSourceAdditionCandidate).not.toHaveBeenCalled();
    expect(selectSourceAddition).not.toHaveBeenCalled();
    expect(acquireSourceAddition).not.toHaveBeenCalled();
    expect(invalidateQueriesSpy).toHaveBeenCalledWith({
      queryKey: ["production", "subject-1"],
    });
    expect(invalidateQueriesSpy).toHaveBeenCalledWith({
      queryKey: ["production-repairs", "subject-1"],
    });
  });

  it("does not rebuild references when manual content was not readable", async () => {
    vi.mocked(archiveManualSourceContent).mockResolvedValue({
      id: "collection-1",
      state: "failed_terminal",
      error_reason: "PDF parsing exceeded its time limit",
    } as never);
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RoutingSourceAdditionForm
          subjectId="subject-1"
          productionRunId="run-1"
          initialUrl="https://example.test/page"
          mode="content"
          collectionId="collection-1"
          requireManualFile
        />
      </QueryClientProvider>,
    );
    await user.upload(
      screen.getByLabelText("Page enregistrée (HTML ou PDF)"),
      new File(["pdf"], "page.pdf", { type: "application/pdf" }),
    );
    fireEvent.submit(
      screen
        .getByRole("button", { name: "Envoyer le contenu" })
        .closest("form")!,
    );

    expect(
      await screen.findByText(/Le fichier n’a pas pu être lu/),
    ).toBeInTheDocument();
    expect(rebuildSubjectReferences).not.toHaveBeenCalled();
    expect(
      screen.getByLabelText("Page enregistrée (HTML ou PDF)"),
    ).toBeInTheDocument();
  });

  it("keeps the URL after a collection refusal and retries with a new request id and file", async () => {
    let requestIndex = 0;
    vi.stubGlobal("crypto", {
      randomUUID: () => `request-${++requestIndex}`,
    });
    vi.mocked(acquireSourceAddition)
      .mockRejectedValueOnce(new ApiError("Forbidden", "source_refused", 403))
      .mockResolvedValueOnce({ addition: {}, promotion_plan: null });
    const user = userEvent.setup();
    renderForm({ subjectId: "subject-1", productionRunId: "run-1" });
    await user.type(screen.getByLabelText("URL"), "https://example.test/page");
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));

    expect(await screen.findByText("Forbidden")).toBeInTheDocument();
    expect(screen.getByLabelText("URL")).toHaveValue(
      "https://example.test/page",
    );
    const file = new File(["<html>nouveau contenu</html>"], "page.html", {
      type: "text/html",
    });
    await user.upload(
      screen.getByLabelText("Contenu fourni manuellement"),
      file,
    );
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));

    expect(
      await screen.findByText("Source acquise, extraction en attente."),
    ).toBeInTheDocument();
    expect(recordSourceAdditionCandidate).toHaveBeenNthCalledWith(
      1,
      "subject-1",
      expect.objectContaining({ request_id: "request-1" }),
    );
    expect(recordSourceAdditionCandidate).toHaveBeenNthCalledWith(
      2,
      "subject-1",
      expect.objectContaining({ request_id: "request-2" }),
    );
    expect(acquireSourceAddition).toHaveBeenNthCalledWith(2, "subject-1", {
      production_run_id: "run-1",
      request_id: "request-2",
      url: "https://example.test/page",
      manual_content_base64: btoa("<html>nouveau contenu</html>"),
      declared_mime_type: "text/html",
      final_url: "https://example.test/page",
    });
  });

  it("shows the pending extraction message when the plan is null", async () => {
    vi.mocked(acquireSourceAddition).mockResolvedValue({
      addition: {},
      promotion_plan: null,
    });
    const user = userEvent.setup();
    renderForm({ subjectId: "subject-1", productionRunId: "run-1" });
    await user.type(screen.getByLabelText("URL"), "https://example.test");
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));
    expect(
      await screen.findByText("Source acquise, extraction en attente."),
    ).toBeInTheDocument();
    expect(promoteSubjectSourceAdditions).not.toHaveBeenCalled();
  });

  it("shows an acquisition refusal reason", async () => {
    vi.mocked(acquireSourceAddition).mockResolvedValue({
      addition: {},
      refusal: {
        code: "source_refused",
        reason: "Page incompatible",
        recommended_restart_stage: null,
        details: {},
      },
    });
    const user = userEvent.setup();
    renderForm({ subjectId: "subject-1", productionRunId: "run-1" });
    await user.type(screen.getByLabelText("URL"), "https://example.test");
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));
    expect(
      await screen.findByText("source_refused — Page incompatible"),
    ).toBeInTheDocument();
    expect(promoteSubjectSourceAdditions).not.toHaveBeenCalled();
  });

  it("shows the changed situation message on a 409", async () => {
    vi.mocked(recordSourceAdditionCandidate).mockRejectedValue(
      new ApiError("Stale", "source_addition_fence_conflict", 409),
    );
    const user = userEvent.setup();
    renderForm({ subjectId: "subject-1", productionRunId: "run-1" });
    await user.type(screen.getByLabelText("URL"), "https://example.test");
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));
    expect(await screen.findByText("Stale")).toBeInTheDocument();
  });

  it("shows an API detail message in place of the generic error", async () => {
    vi.mocked(recordSourceAdditionCandidate).mockRejectedValue(
      new ApiError("Fallback", "conflict", 409, {
        code: "production_reconciliation_required",
        message: "Réconciliation requise.",
      }),
    );
    const user = userEvent.setup();
    renderForm({ subjectId: "subject-1", productionRunId: "run-1" });
    await user.type(screen.getByLabelText("URL"), "https://example.test");
    await user.click(screen.getByRole("button", { name: "Ajouter la source" }));
    expect(
      await screen.findByText("Réconciliation requise."),
    ).toBeInTheDocument();
  });
});
