import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  ProductionRoutingProjection,
  ProductionRoutingSource,
} from "../../api/production";
import * as collectionApi from "../../api/collection";
import * as productionApi from "../../api/production";
import { ProductionRoutingDetails } from "./ProductionRoutingDetails";

function routing(
  overrides: Partial<ProductionRoutingProjection> = {},
): ProductionRoutingProjection {
  return {
    status: "decided",
    publication_kind: "article",
    reason_code: "subject_ioc_confirmed",
    policy_version: "routing-policy-v1",
    confirmed_ioc_count: 2,
    contextual_ioc_count: 0,
    ambiguous_ioc_count: 0,
    extraction_verification_state: "verified",
    sources: [],
    ...overrides,
  };
}

function routingSource(
  overrides: Partial<ProductionRoutingSource> = {},
): ProductionRoutingSource {
  return {
    source_id: "source-1",
    source_url: "https://source.example/report",
    failure_code: "critical_source_inaccessible",
    tier: "core",
    criticality: "critical",
    criticality_reason: "required_source_missing",
    policy_version: "source-policy-v1",
    repair_key: "repair-1",
    editorial_role: "primary",
    acquisition_method: "http",
    collection_state: "blocked",
    error_code: "http_403",
    remaining_control_code: "human_review_required",
    human_waiver_path: "not_consumed_by_routing",
    ...overrides,
  };
}

const routingFences = {
  decision_id: "routing-decision-1",
  decision_hash: "hash-1",
  pipeline_generation: 7,
  run_version: 3,
};

function renderWithSubjectId(
  source: ProductionRoutingSource,
  overrides: Partial<ProductionRoutingProjection> = {},
  productionRunId?: string,
  repairIssueOverrides: Partial<{
    source_url: string;
    rebuild_required: boolean;
    resolved: boolean;
    recommended_action: string;
    repair_state: string;
  }> = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["production-repairs", "subject-1"], {
    subject_id: "subject-1",
    supplemental_source_issues: [
      {
        repair_key: source.repair_key ?? "repair-1",
        collection_id: "collection-1",
        repair_state: "unarchived",
        recommended_action: "archive_manual_content",
        source_url: source.source_url,
        ...repairIssueOverrides,
      },
    ],
  });
  return render(
    <QueryClientProvider client={client}>
      <ProductionRoutingDetails
        subjectId="subject-1"
        productionRunId={productionRunId}
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_inaccessible",
          sources: [source],
          ...overrides,
        })}
      />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("ProductionRoutingDetails", () => {
  it("indicates that the format is undetermined when no routing decision exists", () => {
    render(<ProductionRoutingDetails />);

    expect(screen.getByText("Format : à déterminer")).toBeInTheDocument();
  });

  it("only shows the source waiver action when a subject id is provided", () => {
    const source = routingSource({
      repair_key: "repair-1",
      observed_artifact_id: "artifact-1",
      observed_pipeline_generation: 4,
    });
    const routingWithSource = routing({
      status: "needs_review",
      publication_kind: null,
      reason_code: "critical_source_inaccessible",
      sources: [source],
    });

    const { unmount } = render(
      <ProductionRoutingDetails routing={routingWithSource} />,
    );
    expect(
      screen.queryByRole("button", {
        name: "Écarter cette source du routage",
      }),
    ).not.toBeInTheDocument();

    unmount();
    renderWithSubjectId(source);
    expect(
      screen.getByRole("button", {
        name: "Écarter cette source du routage",
      }),
    ).toBeInTheDocument();
  });

  it("shows both source actions on each blocking row", () => {
    const second = routingSource({
      source_id: "source-2",
      source_url: "https://source.example/second",
    });
    renderWithSubjectId(routingSource(), {
      sources: [routingSource(), second],
    });

    expect(
      screen.getAllByRole("button", {
        name: "Fournir le contenu de cette page",
      }),
    ).toHaveLength(2);
    expect(
      screen.getAllByRole("button", {
        name: "Remplacer par une autre source",
      }),
    ).toHaveLength(2);
    expect(
      screen.queryByText(/Du contenu a été archivé pour/),
    ).not.toBeInTheDocument();
  });

  it("shows the subject-level rebuild notice and resumes production", async () => {
    const user = userEvent.setup();
    const rebuild = vi
      .spyOn(productionApi, "rebuildSubjectReferences")
      .mockResolvedValue({
        references_artifact_id: "references-1",
        changed: true,
        restored_source_count: 1,
        recommended_retry_stage: "extraction",
        resume_error: null,
      });
    renderWithSubjectId(
      routingSource({
        repair_key: null,
        waiver_unavailable_reason: "no_current_repair_issue",
      }),
      {},
      undefined,
      {
        repair_state: "archived_pending_references",
        recommended_action: "rebuild_references",
      },
    );

    expect(
      screen.getByText(
        "Du contenu a été archivé pour 1 source : reconstruisez les références pour l’intégrer, puis la production reprendra.",
      ),
    ).toBeInTheDocument();
    const notice = screen
      .getByText(/Du contenu a été archivé pour 1 source/)
      .closest("aside");
    expect(notice).not.toBeNull();
    expect(
      within(notice as HTMLElement).getByRole("link", {
        name: "source.example/report",
      }),
    ).toHaveAttribute("href", "https://source.example/report");
    const rebuildButton = screen.getByRole("button", {
      name: "Reconstruire les références et reprendre",
    });
    expect(rebuildButton).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Fournir le contenu de cette page",
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Contenu archivé — en attente de reconstruction des références.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Aucune décision possible/),
    ).not.toBeInTheDocument();

    await user.click(rebuildButton);
    expect(rebuild).toHaveBeenCalledWith("subject-1", { resume: true });
    expect(
      await screen.findByText(
        "Références reconstruites ; la production reprend à l’extraction.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the rebuild notice for unresolved rebuild-required issues", () => {
    renderWithSubjectId(routingSource(), {}, undefined, {
      rebuild_required: true,
      resolved: false,
    });

    expect(
      screen.getByText(/Du contenu a été archivé pour 1 source/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "Reconstruire les références et reprendre",
      }),
    ).toBeInTheDocument();
  });

  it("prefills page content read-only and requires an uploaded file", async () => {
    const user = userEvent.setup();
    renderWithSubjectId(
      routingSource({ tier: "supporting", editorial_role: "context" }),
      {},
      "run-1",
    );

    await user.click(
      screen.getByRole("button", {
        name: "Fournir le contenu de cette page",
      }),
    );

    expect(screen.getByLabelText("URL")).toHaveValue(
      "https://source.example/report",
    );
    expect(screen.getByLabelText("URL")).toHaveAttribute("readOnly");
    expect(screen.queryByLabelText("Niveau")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Rôle éditorial")).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Enregistrez la page depuis votre navigateur (Fichier › Enregistrer sous) puis joignez-la ici.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByLabelText("Page enregistrée (HTML ou PDF)"),
    ).toHaveAttribute("required");
    expect(
      screen.getByRole("button", { name: "Envoyer le contenu" }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Annuler" }));
    expect(
      screen.getByRole("button", { name: "Remplacer par une autre source" }),
    ).toBeInTheDocument();
  });

  it("replaces unreadable Q2 source content and rebuilds references", async () => {
    const user = userEvent.setup();
    const archive = vi
      .spyOn(collectionApi, "archiveManualSourceContent")
      .mockResolvedValue({
        id: "collection-q2",
        state: "archived",
        error_reason: null,
      } as never);
    const rebuild = vi
      .spyOn(productionApi, "rebuildSubjectReferences")
      .mockResolvedValue({
        references_artifact_id: "references-1",
        changed: true,
        restored_source_count: 1,
        recommended_retry_stage: "extraction",
      });
    const source = routingSource({
      failure_code: "extraction_source_text_unreadable",
      error_code: "extraction_source_text_unreadable",
      collection_state: "archived",
      repair_key: "repair-q2",
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateQueries = vi.spyOn(client, "invalidateQueries");
    client.setQueryData(["production-repairs", "subject-1"], {
      subject_id: "subject-1",
      supplemental_source_issues: [],
      issues: [
        {
          repair_key: "repair-q2",
          kind: "source_extraction_failed",
          collection_id: "collection-q2",
          content_replaceable: true,
        },
      ],
    });
    render(
      <QueryClientProvider client={client}>
        <ProductionRoutingDetails
          subjectId="subject-1"
          routing={routing({
            status: "needs_review",
            publication_kind: null,
            reason_code: "critical_source_unreadable",
            sources: [source],
          })}
        />
      </QueryClientProvider>,
    );

    expect(
      screen.getByText(/collecte archivée mais illisible/),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        /collecte archivée mais illisible \(texte illisible\)/,
      ),
    ).toBeNull();
    await user.click(
      screen.getByRole("button", {
        name: "Fournir le contenu de cette page",
      }),
    );
    expect(
      screen.getByText(
        "La copie archivée de cette page est illisible. Enregistrez la page depuis votre navigateur (Fichier › Enregistrer sous) puis joignez-la ici ; l’ancienne copie reste dans l’historique.",
      ),
    ).toBeInTheDocument();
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

    expect(
      await screen.findByText(/Page archivée ; références reconstruites/),
    ).toBeInTheDocument();
    expect(archive).toHaveBeenCalledWith("subject-1", "collection-q2", {
      content: file,
      declaredMimeType: "text/html",
      finalUrl: "https://source.example/report",
    });
    expect(rebuild).toHaveBeenCalledWith("subject-1", { resume: true });
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["production", "subject-1"],
    });
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ["production-repairs", "subject-1"],
    });
  });

  it("keeps Q2 content replacement disabled when the issue forbids it", () => {
    const source = routingSource({ repair_key: "repair-q2" });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client.setQueryData(["production-repairs", "subject-1"], {
      subject_id: "subject-1",
      supplemental_source_issues: [],
      issues: [
        {
          repair_key: "repair-q2",
          kind: "source_extraction_failed",
          collection_id: "collection-q2",
          content_replaceable: false,
        },
      ],
    });
    render(
      <QueryClientProvider client={client}>
        <ProductionRoutingDetails
          subjectId="subject-1"
          routing={routing({
            status: "needs_review",
            publication_kind: null,
            reason_code: "critical_source_unreadable",
            sources: [source],
          })}
        />
      </QueryClientProvider>,
    );

    expect(
      screen.getByRole("button", {
        name: "Fournir le contenu de cette page",
      }),
    ).toBeDisabled();
    expect(
      screen.getByText("Remplacement non autorisé pour cette source."),
    ).toHaveStyle({ color: "var(--text-muted, #596579)" });
  });

  it("offers reference rebuilding when the matching issue is already archived", () => {
    const source = routingSource({ repair_key: "repair-archived" });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    client.setQueryData(["production-repairs", "subject-1"], {
      subject_id: "subject-1",
      supplemental_source_issues: [
        {
          repair_key: "repair-archived",
          collection_id: "collection-1",
          repair_state: "archived_pending_references",
          recommended_action: "rebuild_references",
        },
      ],
    });
    render(
      <QueryClientProvider client={client}>
        <ProductionRoutingDetails
          subjectId="subject-1"
          routing={routing({
            status: "needs_review",
            publication_kind: null,
            reason_code: "critical_source_inaccessible",
            sources: [source],
          })}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByText(
        "Le contenu de cette page est archivé ; il reste à reconstruire les références.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "Reconstruire les références et reprendre",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Fournir le contenu de cette page",
      }),
    ).not.toBeInTheDocument();
  });

  it("keeps only one inline source form open at a time", async () => {
    const user = userEvent.setup();
    renderWithSubjectId(routingSource(), {
      sources: [
        routingSource(),
        routingSource({
          source_id: "source-2",
          source_url: "https://source.example/second",
        }),
      ],
    });

    await user.click(
      screen.getAllByRole("button", {
        name: "Fournir le contenu de cette page",
      })[0]!,
    );
    expect(screen.getAllByLabelText("URL")).toHaveLength(1);
    expect(
      screen.getByLabelText("Page enregistrée (HTML ou PDF)"),
    ).toHaveAttribute("required");

    await user.click(
      screen.getByRole("button", {
        name: "Remplacer par une autre source",
      }),
    );
    expect(screen.getAllByLabelText("URL")).toHaveLength(1);
    expect(screen.getByLabelText("URL")).toHaveValue("");
    expect(
      screen.getByLabelText("Contenu fourni manuellement"),
    ).not.toHaveAttribute("required");
  });

  it("omits floating content guidance and keeps the consolidated footer", () => {
    renderWithSubjectId(routingSource());
    const review = within(screen.getByRole("status"));

    expect(
      review.queryByText(
        "Joignez le contenu de la page pour débloquer cette source.",
      ),
    ).not.toBeInTheDocument();
    expect(
      review.getByText(
        "Après une action, le routage est recalculé ; les sources archivées et l’historique sont conservés.",
      ),
    ).toBeInTheDocument();
    expect(
      review.queryByText(/Dans l’onglet Pipeline, étape Sources/),
    ).toBeNull();
  });

  it("requires a trimmed reason and sends the expected waiver decision", async () => {
    const fetchMock = vi.fn().mockResolvedValue(Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderWithSubjectId(
      routingSource({
        repair_key: "repair-1",
        observed_artifact_id: "artifact-1",
        observed_pipeline_generation: 4,
        expected_effective_decision_id: "decision-1",
      }),
    );

    await user.click(
      screen.getByRole("button", {
        name: "Écarter cette source du routage",
      }),
    );
    const reason = screen.getByLabelText("Motif (obligatoire)");
    expect(
      screen.getByText(
        "Pourquoi l’article peut-il être publié sans cette source ? Ce motif est conservé dans l’historique.",
      ),
    ).toBeInTheDocument();
    expect(reason).toHaveAttribute("maxLength", "500");
    await user.click(screen.getByRole("button", { name: "Confirmer" }));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Indiquez pourquoi l’article peut être publié sans cette source.",
    );
    expect(reason).toHaveFocus();
    expect(fetchMock).not.toHaveBeenCalled();

    await user.type(reason, "  Source non exploitable  ");
    await user.click(screen.getByRole("button", { name: "Confirmer" }));

    expect(
      await screen.findByText("Décision enregistrée."),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, request] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(request.body as string)).toEqual({
      action: "continue_without_source",
      observed_artifact_id: "artifact-1",
      observed_pipeline_generation: 4,
      expected_effective_decision_id: "decision-1",
      reason: "Source non exploitable",
    });
  });

  it("shows rerouting only with a subject, a review status, and all routing fences", () => {
    const eligibleRouting = routing({
      ...routingFences,
      status: "needs_review",
      publication_kind: null,
    });
    const { unmount } = render(
      <ProductionRoutingDetails routing={eligibleRouting} />,
    );
    expect(
      screen.queryByRole("button", { name: "Relancer le routage" }),
    ).not.toBeInTheDocument();

    unmount();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { unmount: unmountFenced } = render(
      <QueryClientProvider client={client}>
        <ProductionRoutingDetails
          subjectId="subject-1"
          routing={eligibleRouting}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("button", { name: "Relancer le routage" }),
    ).toBeInTheDocument();
    unmountFenced();
    render(
      <QueryClientProvider client={client}>
        <ProductionRoutingDetails
          subjectId="subject-1"
          routing={routing({ ...routingFences })}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.queryByRole("button", { name: "Relancer le routage" }),
    ).not.toBeInTheDocument();
    client.clear();
  });

  it("does not show rerouting when a routing fence is missing", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <ProductionRoutingDetails
          subjectId="subject-1"
          routing={{
            ...routing({ status: "needs_review", ...routingFences }),
            run_version: undefined,
          }}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.queryByRole("button", { name: "Relancer le routage" }),
    ).not.toBeInTheDocument();
    client.clear();
  });

  it("sends the routing fences and reports a resumed decided route", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      Response.json({
        routing: routing({ status: "decided", publication_kind: "article" }),
        resumed: true,
        resume: {},
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderWithSubjectId(routingSource(), routingFences);

    await user.click(
      screen.getByRole("button", { name: "Relancer le routage" }),
    );

    expect(
      await screen.findByText(
        "Routage débloqué : format article. La production reprend.",
      ),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, request] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(request.body as string)).toEqual({
      expected_routing_decision_id: "routing-decision-1",
      expected_decision_hash: "hash-1",
      expected_pipeline_generation: 7,
      expected_run_version: 3,
    });
  });

  it("offers recovery after dispatch failure and retries with response routing fences", async () => {
    const responseRouting = routing({
      ...routingFences,
      decision_id: "new-decision",
      decision_hash: "new-hash",
      pipeline_generation: 8,
      run_version: 4,
      status: "decided",
      publication_kind: "article",
    });
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json({
          routing: responseRouting,
          resumed: false,
          resume: { status: "dispatch_failed" },
        }),
      )
      .mockResolvedValueOnce(
        Response.json({
          routing: responseRouting,
          resumed: true,
          resume: { status: "resumed" },
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderWithSubjectId(routingSource(), routingFences);

    await user.click(
      screen.getByRole("button", { name: "Relancer le routage" }),
    );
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

    const [, recoveryRequest] = fetchMock.mock.calls[1] as [
      string,
      RequestInit,
    ];
    expect(JSON.parse(recoveryRequest.body as string)).toEqual({
      expected_routing_decision_id: "new-decision",
      expected_decision_hash: "new-hash",
      expected_pipeline_generation: 8,
      expected_run_version: 4,
    });
    expect(
      screen.queryByRole("button", { name: "Relancer la reprise" }),
    ).not.toBeInTheDocument();
  });

  it("reports when the route remains blocked", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          routing: routing({ status: "needs_review", publication_kind: null }),
          resumed: false,
          resume: null,
        }),
      ),
    );
    const user = userEvent.setup();
    renderWithSubjectId(routingSource(), routingFences);

    await user.click(
      screen.getByRole("button", { name: "Relancer le routage" }),
    );

    expect(
      await screen.findByText(
        "Le routage reste bloqué : vérifiez les sources restantes.",
      ),
    ).toBeInTheDocument();
    await user.click(
      screen.getByRole("button", { name: "Fournir le contenu de cette page" }),
    );
    expect(
      screen.queryByText(
        "Le routage reste bloqué : vérifiez les sources restantes.",
      ),
    ).not.toBeInTheDocument();
  });

  it("shows the stale redecision API detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json(
          {
            detail: {
              code: "production_routing_redecision_stale",
              message: "Stale routing",
            },
          },
          { status: 409 },
        ),
      ),
    );
    const user = userEvent.setup();
    renderWithSubjectId(routingSource(), routingFences);

    await user.click(
      screen.getByRole("button", { name: "Relancer le routage" }),
    );

    expect(await screen.findByText("Stale routing")).toBeInTheDocument();
  });

  it("automatically redecides once after recording a waiver", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json({}))
      .mockResolvedValueOnce(
        Response.json({
          routing: routing({ status: "decided", publication_kind: "brief" }),
          resumed: false,
          resume: null,
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderWithSubjectId(
      routingSource({
        repair_key: "repair-1",
        observed_artifact_id: "artifact-1",
        observed_pipeline_generation: 7,
      }),
      routingFences,
    );

    await user.click(
      screen.getByRole("button", { name: "Écarter cette source du routage" }),
    );
    await user.type(
      screen.getByLabelText("Motif (obligatoire)"),
      "Source non exploitable",
    );
    await user.click(screen.getByRole("button", { name: "Confirmer" }));

    expect(
      await screen.findByText(
        "Routage débloqué : format brève. Relancez la production depuis l'onglet.",
      ),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [, redecisionRequest] = fetchMock.mock.calls[1] as [
      string,
      RequestInit,
    ];
    expect(JSON.parse(redecisionRequest.body as string)).toEqual({
      expected_routing_decision_id: "routing-decision-1",
      expected_decision_hash: "hash-1",
      expected_pipeline_generation: 7,
      expected_run_version: 3,
    });
  });

  it.each([
    [409, "Conflit côté API", "Conflit côté API"],
    [422, "Raison refusée", "Raison refusée"],
  ])(
    "shows the appropriate API error for status %s",
    async (status, apiMessage, expected) => {
      vi.stubGlobal(
        "fetch",
        vi
          .fn()
          .mockResolvedValue(
            Response.json({ detail: { message: apiMessage } }, { status }),
          ),
      );
      const user = userEvent.setup();
      renderWithSubjectId(
        routingSource({
          repair_key: "repair-1",
          observed_artifact_id: "artifact-1",
          observed_pipeline_generation: 4,
        }),
      );
      await user.click(
        screen.getByRole("button", {
          name: "Écarter cette source du routage",
        }),
      );
      await user.type(
        screen.getByLabelText("Motif (obligatoire)"),
        "Source non exploitable",
      );
      await user.click(screen.getByRole("button", { name: "Confirmer" }));

      expect(await screen.findByRole("alert")).toHaveTextContent(expected);
    },
  );

  it.each([
    [
      "no_current_repair_issue",
      "Aucune décision possible : la source n’a pas de problème de réparation courant.",
    ],
    ["repair_issue_stale", "Diagnostic périmé : relancez le routage."],
    [
      "repair_issue_identity_mismatch",
      "Identité de la source incohérente : relancez le routage.",
    ],
  ] as const)("explains unavailable waiver reason %s", (code, message) => {
    renderWithSubjectId(routingSource({ waiver_unavailable_reason: code }));

    expect(screen.getByText(message)).toHaveStyle({
      color: "var(--text-muted, #596579)",
    });
    expect(
      screen.queryByRole("button", {
        name: "Écarter cette source du routage",
      }),
    ).not.toBeInTheDocument();
  });

  it("shows the recorded waiver actor and reason after routing consumed it", () => {
    renderWithSubjectId(
      routingSource({
        human_waiver_path: "consumed_by_routing",
        repair_decision_id: "repair-decision-1",
        repair_decision_actor_id: "analyst-1",
        repair_decision_reason: "Source non exploitable",
        repair_key: "repair-1",
        observed_artifact_id: "artifact-1",
        observed_pipeline_generation: 4,
      }),
    );

    expect(
      screen.getByText("Écartée par analyst-1 : Source non exploitable"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: "Écarter cette source du routage",
      }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["article", "Article"],
    ["brief", "Brève"],
  ] as const)("shows a decided %s format", (publicationKind, label) => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          publication_kind: publicationKind,
          sources: [
            {
              source_id: "source-1",
              source_url: "https://source.example/report",
              failure_code: "critical_source_incomplete",
              tier: "core",
              criticality: "critical",
              criticality_reason: "required_source_missing",
              policy_version: "source-policy-v1",
            },
          ],
        })}
      />,
    );

    expect(screen.getByText(`Format : ${label}`)).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { name: "Sources bloquant le routage" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Détail diagnostic"));
    expect(screen.getByText("subject_ioc_confirmed")).toBeInTheDocument();
    expect(screen.getByText("routing-policy-v1")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "source.example/report" }),
    ).toHaveAttribute("href", "https://source.example/report");
  });

  it("marks a route that needs review without predicting a publication kind", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "incomplete_extraction",
          confirmed_ioc_count: 0,
        })}
      />,
    );

    expect(
      screen.queryByText("Format : Qualification à revoir"),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Détail diagnostic"));
    expect(screen.getByText("incomplete_extraction")).toBeInTheDocument();
    expect(screen.getByText("0")).toBeInTheDocument();
  });

  it("explique une source critique inaccessible sans exposer sa query", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_inaccessible",
          sources: [
            routingSource({
              source_url:
                "https://analyst:password@source.example/report?uri=CELEX%3A32024R1234&X-Amz-Signature=signed-secret&api_key=api-secret#fragment",
            }),
          ],
        })}
      />,
    );

    const review = within(screen.getByRole("status"));
    expect(
      review.getByText(/source\.example\/report\?uri=CELEX/),
    ).toBeInTheDocument();
    expect(
      review.getByText(/CORE.*PRIMARY|PRIMARY.*CORE/i),
    ).toBeInTheDocument();
    expect(
      review.getByText(
        /Niveau CORE · rôle éditorial PRIMARY · collecte bloquée \(HTTP 403\)/i,
      ),
    ).toBeInTheDocument();
    expect(
      review.getByText(/réacquérir ou remplacer la source/i),
    ).toBeInTheDocument();
    expect(
      review.getByText(/routage.*extraction.*étapes suivantes/i),
    ).toBeInTheDocument();
    expect(
      review.getByText(/sources archivées.*empreintes.*historique/i),
    ).toBeInTheDocument();
    expect(
      review.queryByText(/signed-secret|api-secret|password|fragment/),
    ).toBeNull();
    expect(review.queryByRole("button")).toBeNull();
    const sourceLink = review.getByRole("link");
    const safeUrl = new URL(sourceLink.getAttribute("href") ?? "");
    expect(safeUrl.username).toBe("");
    expect(safeUrl.password).toBe("");
    expect(safeUrl.hash).toBe("");
    expect(safeUrl.searchParams.get("uri")).toBe("CELEX:32024R1234");
    expect(safeUrl.searchParams.get("X-Amz-Signature")).toBe("REDACTED");
    expect(safeUrl.searchParams.get("api_key")).toBe("REDACTED");

    fireEvent.click(screen.getByText("Détail diagnostic"));
    expect(
      screen.getAllByText("critical_source_inaccessible").length,
    ).toBeGreaterThan(0);
    expect(screen.getByText("http_403")).toBeInTheDocument();
  });

  it("explique une source critique archivée mais illisible", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_unreadable",
          sources: [
            routingSource({
              failure_code: "critical_source_unreadable",
              collection_state: "archived",
              error_code: "archive_unreadable",
            }),
          ],
        })}
      />,
    );

    expect(screen.getByText(/archivée mais illisible/i)).toBeInTheDocument();
    expect(
      screen.getByText(/réacquérir ou remplacer la source/i),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "provenance_mismatch",
      /lignée.*artefact.*ne correspond pas.*instantané/i,
      /dans l’onglet Pipeline.*relancez Extraction puis Périmètre des preuves.*rien n’a été publié/i,
    ],
    [
      "incomplete_extraction",
      /source d’extraction.*omise ou.*échoué/i,
      /relancez l’étape Extraction dans l’onglet Pipeline.*rien n’a été publié/i,
    ],
  ])("explique la cause et l’action pour %s", (reasonCode, cause, action) => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: reasonCode,
        })}
      />,
    );

    const review = within(screen.getByRole("status"));
    expect(review.getByText(cause)).toBeInTheDocument();
    expect(review.getByText(action)).toBeInTheDocument();
  });

  it("demande de vérifier la preuve d’une provenance alternative", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_alternative_provenance",
          sources: [
            routingSource({
              failure_code: "alternative_acquisition_provenance",
              acquisition_method: "manual_upload",
              collection_state: "archived",
            }),
          ],
        })}
      />,
    );

    expect(
      screen.getByText(/provenance alternative à vérifier/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/examiner le justificatif.*preuve d’acquisition/i),
    ).toBeInTheDocument();
  });

  it("liste les sources CORE/PRIMARY sans date vérifiée pour la chronologie", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "brief_evidence_chronology_missing",
          sources: [
            routingSource({
              source_url: "https://one.example/report",
              failure_code: "brief_chronology_source_undated",
            }),
            routingSource({
              source_id: "source-2",
              source_url: "https://two.example/report",
              failure_code: "brief_chronology_source_undated",
            }),
            routingSource({
              source_id: "unrelated-source",
              source_url: "https://unrelated.example/report",
              failure_code: "source_event_not_relevant",
              tier: "secondary",
              criticality: "non_critical",
              editorial_role: "contextual",
              remaining_control_code: "no_routing_block",
            }),
          ],
        })}
      />,
    );

    const review = within(screen.getByRole("status"));
    expect(
      review.getByText(/aucune date vérifiée n’est disponible/i),
    ).toBeInTheDocument();
    expect(review.getByText(/one\.example\/report/)).toBeInTheDocument();
    expect(review.getByText(/two\.example\/report/)).toBeInTheDocument();
    expect(review.queryByText(/unrelated\.example\/report/)).toBeNull();
    expect(
      screen.getByText(/acquisition datée est nécessaire/i),
    ).toBeInTheDocument();
    expect(review.queryByText(/brief_chronology_source_undated/)).toBeNull();
    fireEvent.click(screen.getByText("Détail diagnostic"));
    expect(screen.getAllByText("brief_chronology_source_undated")).toHaveLength(
      2,
    );
  });

  it("n’invente pas de source bloquante lorsque les événements ne donnent pas de chronologie admissible", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "brief_evidence_chronology_missing",
          sources: [
            routingSource({
              source_id: "dated-but-ineligible",
              source_url: "https://dated-but-ineligible.example/report",
              failure_code: "source_event_not_relevant",
            }),
          ],
        })}
      />,
    );

    const review = within(screen.getByRole("status"));
    expect(
      review.getByText(/événements extraits.*chronologie datée admissible/i),
    ).toBeInTheDocument();
    expect(
      review.getByText(
        /date vérifiée peut exister.*événement.*pas admissible pour la brève/i,
      ),
    ).toBeInTheDocument();
    expect(
      review.getByText(
        /acquisition de source datée.*date de publication admissible/i,
      ),
    ).toBeInTheDocument();
    expect(
      review.queryByText(/dated-but-ineligible\.example\/report/),
    ).toBeNull();
    expect(
      review.queryByText(/aucune date vérifiée n’est disponible/i),
    ).toBeNull();
  });

  it("conserve le diagnostic des sources pour les autres motifs de routage", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_inaccessible",
          sources: [
            routingSource({
              source_url: "https://critical.example/report",
            }),
          ],
        })}
      />,
    );

    const review = within(screen.getByRole("status"));
    expect(review.getByText(/critical\.example\/report/)).toBeInTheDocument();
    expect(
      review.getByText(/collecte bloquée \(HTTP 403\)/i),
    ).toBeInTheDocument();
  });

  it("garde un libellé lisible pour une ancienne source critique manquante", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_missing",
        })}
      />,
    );

    expect(
      screen.getByText(
        /source critique manquante ou non lisible \(décision antérieure\)/i,
      ),
    ).toBeInTheDocument();
  });

  it("présente les pertes non critiques comme des avertissements", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_inaccessible",
          sources: [
            routingSource(),
            routingSource({
              source_id: "secondary-1",
              source_url: "https://secondary.example/report",
              failure_code: "secondary_source_unreadable",
              tier: "secondary",
              criticality: "non_critical",
              editorial_role: "contextual",
              remaining_control_code: "no_routing_block",
              collection_state: "archived",
              error_code: "archive_unreadable",
            }),
          ],
        })}
      />,
    );

    expect(screen.getByText(/avertissement/i)).toBeInTheDocument();
    expect(
      within(screen.getByRole("status")).getByText(
        /secondary\.example\/report/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/continuer sans source/i)).toBeNull();
  });

  it("n’affiche pas comme lien une URL de source avec un schéma dangereux", () => {
    const { container } = render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_inaccessible",
          sources: [routingSource({ source_url: "javascript:alert(1)" })],
        })}
      />,
    );

    expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(container).toHaveTextContent("URL non affichable");
  });

  it.each([
    ["missing_extraction_artifact", "Extraction", "manquant"],
    ["invalid_extraction_artifact", "Extraction", "invalide ou obsolète"],
    ["missing_relevance_artifact", "Périmètre des preuves", "manquant"],
    [
      "invalid_relevance_artifact",
      "Périmètre des preuves",
      "invalide ou obsolète",
    ],
    ["incomplete_projection", "Périmètre des preuves", "incomplet"],
  ] as const)(
    "explique %s et nomme l’étape du Pipeline à relancer",
    (reasonCode, stage, cause) => {
      render(
        <ProductionRoutingDetails
          routing={routing({
            status: "needs_review",
            publication_kind: null,
            reason_code: reasonCode,
          })}
        />,
      );

      expect(screen.getByRole("status")).toHaveTextContent(
        new RegExp(`artefact.*étape ${stage}.*${cause}`, "i"),
      );
      expect(screen.getByRole("status")).toHaveTextContent(
        new RegExp(`Relancez l’étape ${stage} dans l’onglet Pipeline`),
      );
      expect(screen.getByRole("status")).toHaveTextContent(
        "rien n’a été publié",
      );
    },
  );

  it("nomme l’onglet Pipeline et l’étape Sources dans les actions de source", () => {
    render(
      <ProductionRoutingDetails
        routing={routing({
          status: "needs_review",
          publication_kind: null,
          reason_code: "critical_source_inaccessible",
          sources: [routingSource()],
        })}
      />,
    );

    expect(screen.getByRole("status")).toHaveTextContent(
      /onglet Pipeline, étape Sources/i,
    );
  });
});
