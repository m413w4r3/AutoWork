import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  ExtractionProgress,
  ProductionRoutingProjection,
} from "../api/production";
import { shouldPollProduction } from "../api/production";
import { SubjectProduction } from "./SubjectProduction";

const SUBJECT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const EDITION_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const CORE_DOCUMENT_ID = "11111111-1111-4111-8111-111111111111";
const ATTACHMENT_A_URL =
  "https://www.whisper.security/attachment-a-reserve-domains.csv";
const ATTACHMENT_B_URL =
  "https://www.whisper.security/attachment-b-live-server.csv";

function fetchInputUrl(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.href;
  return input.url;
}

function extractionProgress(
  sources: ExtractionProgress["sources"],
): ExtractionProgress {
  return {
    total_sources: sources.length,
    completed_sources: sources.filter((source) =>
      ["cached", "succeeded"].includes(source.status),
    ).length,
    full_total: sources.filter((source) => source.profile === "full").length,
    full_completed: 0,
    ioc_rules_total: sources.filter((source) => source.profile === "ioc_rules")
      .length,
    ioc_rules_completed: 0,
    cache_hits: sources.filter((source) => source.status === "cached").length,
    model_calls: 0,
    skipped_sources: sources.filter((source) =>
      ["failed", "omitted"].includes(source.status),
    ).length,
    confirmed_iocs: 0,
    contextual_iocs: 0,
    rules_total: 0,
    yara_rules: 0,
    sigma_rules: 0,
    suricata_rules: 0,
    snort_rules: 0,
    sources,
  };
}

function renderProduction(routing?: ProductionRoutingProjection) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <SubjectProduction
        subjectId={SUBJECT_ID}
        editionId={EDITION_ID}
        routing={routing}
      />
    </QueryClientProvider>,
  );
}

function status(
  runStatus: "queued" | "running" | "ready" | "needs_review" | "failed",
  currentStage = "extraction",
) {
  return {
    subject_id: SUBJECT_ID,
    title: "TAG-182 et MarkiRAT",
    status: runStatus,
    current_stage: currentStage,
    progress_current: 2,
    progress_total: 5,
    run_id: "r-1",
    pipeline_generation: 3,
    created_at: "2026-08-10T10:00:00Z",
    started_at: "2026-08-10T10:00:00Z",
    finished_at: runStatus === "running" ? null : "2026-08-10T10:00:00Z",
    error_code: null,
    error_message: null,
    error_details: null,
    warnings: [],
    stages: {
      sources: {
        status: "succeeded",
        version: null,
        error_code: null,
        error_message: null,
      },
      references: {
        status: "succeeded",
        version: null,
        error_code: null,
        error_message: null,
      },
      extraction: {
        status:
          runStatus === "failed"
            ? "failed"
            : runStatus === "needs_review"
              ? "needs_review"
              : "succeeded",
        version: null,
        error_code:
          runStatus === "failed"
            ? "extraction_failed"
            : runStatus === "needs_review"
              ? "needs_review_code"
              : null,
        error_message: null,
      },
      synthesis: {
        status: "pending",
        version: null,
        error_code: null,
        error_message: null,
      },
      assembly: {
        status: "pending",
        version: null,
        error_code: null,
        error_message: null,
      },
    },
    recovery_disposition: "auto",
  };
}

afterEach(() => vi.unstubAllGlobals());

describe("SubjectProduction retry from stage", () => {
  it.each([
    "publication_routing_needs_review",
    "brief_chronology_unavailable",
    "model_submission_reconciliation_required",
  ])("ne propose pas de retry générique pour %s", async (errorCode) => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("needs_review"),
          error_code: errorCode,
        }),
      ),
    );
    renderProduction();

    await screen.findByText("TAG-182 et MarkiRAT");
    expect(
      screen.queryByRole("button", { name: "Relancer cette étape" }),
    ).toBeNull();
    expect(
      screen.queryByText("Relancer depuis une étape précédente"),
    ).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it.each([
    [
      "synthesis_output_invalid",
      /proposition de synthèse.*pas pu être validée.*relue depuis son archive/i,
    ],
    [
      "synthesis_correction_context_too_large",
      /512 Kio.*aucun contenu n’a été tronqué.*aucun second appel/i,
    ],
    [
      "synthesis_correction_changed_untargeted_content",
      /tour correctif.*affirmations.*visées.*refusé/i,
    ],
    [
      "synthesis_corrective_parent_identity_mismatch",
      /identité.*run initial.*vérifiée.*aucun appel correctif n’a été envoyé/i,
    ],
    [
      "synthesis_corrective_parent_raw_output_hash_mismatch",
      /empreinte.*sortie brute.*run initial.*vérifiée.*aucun appel correctif n’a été envoyé/i,
    ],
  ])(
    "explique l’erreur %s et borne la correction à un tour",
    async (errorCode, message) => {
      const user = userEvent.setup();
      const base = status("needs_review", "synthesis");
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue(
          Response.json({
            ...base,
            error_code: errorCode,
            stages: {
              ...base.stages,
              synthesis: {
                status: "needs_review",
                version: null,
                error_code: errorCode,
                error_message: null,
              },
            },
          }),
        ),
      );
      renderProduction();

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(message);
      expect(alert).toHaveTextContent(
        /une relance ouvre une nouvelle génération/i,
      );
      expect(alert).toHaveTextContent(/nouvel appel modèle facturable/i);
      expect(
        screen.getByRole("button", { name: "Relancer cette étape" }),
      ).toBeEnabled();
      expect(
        screen.queryByText("Relancer depuis une étape précédente"),
      ).toBeNull();
      await user.click(screen.getByText("Détail diagnostic"));
      expect(alert).toHaveTextContent(`Code : ${errorCode}`);
    },
  );

  it("place le lien de l’atelier près de l’aperçu publié", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.href
            : input.url;
      return Promise.resolve(
        url.endsWith("/production/runs")
          ? Response.json([])
          : Response.json(status("ready", "assembly")),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    renderProduction();

    const links = await screen.findByRole("navigation", {
      name: "Détail des étapes",
    });
    expect(
      within(links).getByRole("link", { name: "Aperçu" }),
    ).toBeInTheDocument();
    expect(
      within(links).getByRole("link", {
        name: "Ouvrir l’atelier éditorial",
      }),
    ).toHaveAttribute("href", `/subjects/${SUBJECT_ID}/editor`);
  });

  it("explique le rejet de toutes les propositions d’enrichissement", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("needs_review", "editorial_enrichment"),
          error_code: "editorial_enrichment_empty_after_rejections",
          error_message:
            "Every proposed table, diagram, or figure was rejected after the bounded repair attempt.",
        }),
      ),
    );
    renderProduction();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Toutes les tables, tous les diagrammes et toutes les figures proposés ont été rejetés.",
    );
    expect(alert).toHaveTextContent(
      "editorial_enrichment_empty_after_rejections",
    );
  });

  it("démarre un run via le batch et réutilise la même clé après une erreur réseau", async () => {
    const postCalls: RequestInit[] = [];
    let attempts = 0;
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.href
            : input.url;
      if (url.endsWith("/production/runs")) {
        return Promise.resolve(Response.json([]));
      }
      if (init?.method === "POST") {
        attempts += 1;
        postCalls.push(init);
        return attempts === 1
          ? Promise.reject(new Error("network failure"))
          : Promise.resolve(Response.json({ status: "queued" }));
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderProduction();

    await user.click(
      await screen.findByRole("button", { name: "Produire cet article" }),
    );
    // The mutation's first retry waits TanStack's default 1000 ms delay.
    await waitFor(() => expect(attempts).toBe(2), { timeout: 3000 });

    expect(postCalls).toHaveLength(2);
    expect(postCalls[0]?.headers).toEqual(postCalls[1]?.headers);
    const firstHeaders = postCalls[0]?.headers as Record<string, string>;
    expect(typeof firstHeaders["Idempotency-Key"]).toBe("string");
    expect(firstHeaders["Idempotency-Key"]).not.toBe("");
    expect(postCalls[0]?.body).toBe(
      JSON.stringify({ subject_ids: [SUBJECT_ID] }),
    );
    expect(postCalls[1]?.body).toBe(postCalls[0]?.body);
    expect(fetchMock).toHaveBeenCalledWith(
      `/api/editions/${EDITION_ID}/production/batches`,
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("affiche l’historique des runs sans l’ajouter au statut du sujet", async () => {
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.href
            : input.url;
      if (url.endsWith("/production/runs")) {
        return Promise.resolve(
          Response.json([
            {
              run_id: "run-history",
              edition_id: EDITION_ID,
              subject_id: SUBJECT_ID,
              run_number: 4,
              status: "ready",
              current_stage: "assembly",
              pipeline_generation: 0,
              research_date: "2026-09-21",
              created_at: "2026-09-21T10:00:00Z",
              started_at: "2026-09-21T10:01:00Z",
              finished_at: "2026-09-21T10:02:00Z",
              error_code: null,
              error_message: null,
            },
          ]),
        );
      }
      return Promise.resolve(Response.json(status("running")));
    });
    vi.stubGlobal("fetch", fetchMock);
    renderProduction();

    expect(await screen.findByText(/Run 4/)).toHaveTextContent(
      "Run 4 — Prêt — Assemblage",
    );
  });

  it.each(["failed", "needs_review"] as const)(
    "%s extraction affiche l’action prioritaire et appelle le retry générique",
    async (runStatus) => {
      const fetchMock = vi.fn(
        (_input: RequestInfo | URL, init?: RequestInit) =>
          init?.method === "POST"
            ? Promise.resolve(Response.json({ status: "running" }))
            : Promise.resolve(Response.json(status(runStatus))),
      );
      vi.stubGlobal("fetch", fetchMock);
      const user = userEvent.setup();
      renderProduction();
      expect(await screen.findByRole("alert")).toHaveTextContent("Extraction");
      expect(
        screen.getByRole("button", { name: "Relancer cette étape" }),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/toutes les étapes suivantes seront recalculées/),
      ).toBeInTheDocument();
      await user.click(
        screen.getByRole("button", { name: "Relancer cette étape" }),
      );
      await waitFor(() =>
        expect(fetchMock).toHaveBeenCalledWith(
          `/api/subjects/${SUBJECT_ID}/production/retry`,
          expect.objectContaining({
            method: "POST",
            body: JSON.stringify({ stage: "extraction" }),
          }),
        ),
      );
    },
  );

  it("place la source CORE bloquante avant le warning Attachment B", async () => {
    const warning = `supplemental_collection_failed:url=${ATTACHMENT_B_URL}:code=source_collection_no_success:blocked=1`;
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("needs_review"),
          error_code: "extraction_core_source_failed",
          error_message: "A CORE source has no verified FULL extraction",
          error_details: {
            source_document_id: CORE_DOCUMENT_ID,
            canonical_url:
              "https://analyst:secret@www.whisper.security/attachment-a-reserve-domains.csv?uri=CELEX%3A2026L1111&X-Amz-Signature=signed-secret#fragment",
            source_failure_code: "extraction_source_output_invalid",
          },
          warnings: [warning],
          extraction_progress: extractionProgress([
            {
              source_id: CORE_DOCUMENT_ID,
              title: "attachment-a-reserve-domains.csv",
              canonical_url: ATTACHMENT_A_URL,
              tier: "core",
              profile: "full",
              status: "failed",
              reuse_state: null,
              ioc_count: 0,
              rule_count: 0,
            },
          ]),
        }),
      ),
    );
    renderProduction();

    const alert = await screen.findByRole("alert");
    const warningSummary = screen.getByText("Avertissements non bloquants (1)");
    const warningSection = warningSummary.closest("section");
    if (!warningSection) throw new Error("Warning section not found");

    expect(alert).toHaveTextContent("Problème bloquant");
    expect(alert).toHaveTextContent("attachment-a-reserve-domains.csv");
    const sourceLink = within(alert).getByRole("link", {
      name: /attachment-a-reserve-domains\.csv\?uri=CELEX/,
    });
    const safeUrl = new URL(sourceLink.getAttribute("href") ?? "");
    expect(safeUrl.username).toBe("");
    expect(safeUrl.password).toBe("");
    expect(safeUrl.hash).toBe("");
    expect(safeUrl.searchParams.get("uri")).toBe("CELEX:2026L1111");
    expect(safeUrl.searchParams.get("X-Amz-Signature")).toBe("REDACTED");
    expect(alert).not.toHaveTextContent(/secret|signed-secret/);
    expect(alert).not.toHaveTextContent("attachment-b-live-server.csv");
    expect(
      alert.compareDocumentPosition(warningSection) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const recovery = screen.getByRole("button", {
      name: "Relancer cette étape",
    });
    expect(
      alert.compareDocumentPosition(recovery) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      recovery.compareDocumentPosition(warningSection) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(warningSection).toHaveAttribute("role", "note");
    expect(warningSection).toHaveTextContent(
      "Source supplémentaire non archivée",
    );
    expect(warningSection).toHaveTextContent("attachment-b-live-server.csv");
    expect(warningSection).not.toHaveTextContent(warning);

    const diagnostics = screen.getByText(warning).closest("details");
    expect(diagnostics).toBeInTheDocument();
    expect(diagnostics).not.toHaveAttribute("open");
  });

  it("nomme la source CORE bloquante sans restituer le dump JSON", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("needs_review"),
          error_code: "extraction_core_source_failed",
          error_details: {
            source_document_id: CORE_DOCUMENT_ID,
            canonical_url: ATTACHMENT_A_URL,
            source_failure_code: "extraction_source_text_unreadable",
          },
        }),
      ),
    );
    renderProduction();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("source CORE non analysée");
    expect(alert).toHaveTextContent(ATTACHMENT_A_URL);
    expect(alert).toHaveTextContent("extraction_source_text_unreadable");
    expect(alert).not.toHaveTextContent('"source_document_id"');
    expect(alert.querySelectorAll("li")).toHaveLength(1);
  });

  it("affiche une source complémentaire en échec comme warning non bloquant", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("running"),
          extraction_progress: extractionProgress([
            {
              source_id: CORE_DOCUMENT_ID,
              title: "Rapport CORE",
              canonical_url: "https://core.example/report",
              tier: "core",
              profile: "full",
              status: "succeeded",
              reuse_state: "fresh",
              ioc_count: 1,
              rule_count: 0,
            },
            {
              source_id: "22222222-2222-4222-8222-222222222222",
              title: "attachment-a-reserve-domains.csv",
              canonical_url: ATTACHMENT_A_URL,
              tier: "supporting",
              profile: "ioc_rules",
              status: "failed",
              reuse_state: null,
              ioc_count: 0,
              rule_count: 0,
            },
          ]),
        }),
      ),
    );
    renderProduction();

    expect(
      await screen.findByText("Source complémentaire omise de l’extraction"),
    ).toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent(
      "attachment-a-reserve-domains.csv",
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("affiche les règles rejetées avant les autres artefacts", async () => {
    const rejectedRule = {
      source_id: "S3",
      source_url: "https://example.test/source-3",
      batch_id: "B1",
      model_run_id: "model-1",
      proposal_index: 2,
      proposal_kind: "rule",
      artifact_type: "yara",
      reason_code: "source_rule_evidence_missing",
      value: "rule Lost { condition: true }",
      value_hash: "a".repeat(64),
    };
    const rejectedArtifact = {
      ...rejectedRule,
      proposal_index: 1,
      proposal_kind: "artifact",
      artifact_type: "domain",
      reason_code: "source_evidence_missing",
      value: "evil.example",
      value_hash: "b".repeat(64),
    };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("ready"),
          extraction_rejections: {
            q2_rejected_rules: [rejectedRule],
            q2_rejected_rule_count: 1,
            q2_rejected_artifact_count: 1,
            q2_source_evidence_rejections: [rejectedArtifact, rejectedRule],
          },
        }),
      ),
    );
    renderProduction();

    expect(
      await screen.findByRole("heading", {
        name: "Éléments écartés de la publication",
      }),
    ).toBeInTheDocument();
    const ruleRow = screen
      .getByText(/Règle de détection — non publiée/)
      .closest("tr");
    const artifactRow = screen.getByText("evil.example").closest("tr");
    expect(ruleRow).toHaveClass("verification-warning");
    expect(ruleRow).not.toBeNull();
    expect(artifactRow).not.toBeNull();
    if (!ruleRow || !artifactRow) throw new Error("Rejected rows not found");
    expect(
      ruleRow.compareDocumentPosition(artifactRow) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.getByRole("table")).toHaveTextContent(
      "source_rule_evidence_missing",
    );
    expect(screen.getByRole("table")).toHaveTextContent(
      "source_evidence_missing",
    );
  });

  it("ne plante pas avec des détails d’erreur nuls ou malformés", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("failed"),
          error_details: "unexpected legacy payload",
        }),
      ),
    );
    renderProduction();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Problème bloquant",
    );
  });

  it("failure terminale affiche le CTA avec la réserve de contrôle déterministe", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("failed"),
          recovery_disposition: "manual_only",
        }),
      ),
    );
    renderProduction();

    expect(await screen.findByRole("alert")).toHaveTextContent("Extraction");
    expect(
      screen.getByRole("button", { name: "Relancer cette étape" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/contrôle déterministe/)).toBeInTheDocument();
    expect(
      screen.getByText("Relancer depuis une étape précédente"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Relancer depuis Références" }),
    ).toBeInTheDocument();
  });

  it("permet de relancer l’assemblage en needs_review malgré manual_only", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
      init?.method === "POST"
        ? Promise.resolve(Response.json({ status: "running" }))
        : Promise.resolve(
            Response.json({
              ...status("needs_review", "assembly"),
              recovery_disposition: "manual_only",
            }),
          ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderProduction();

    expect(await screen.findByRole("alert")).toHaveTextContent("Assemblage");
    const retryButton = screen.getByRole("button", {
      name: "Relancer cette étape",
    });
    expect(retryButton).toBeInTheDocument();
    await user.click(retryButton);

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        `/api/subjects/${SUBJECT_ID}/production/retry`,
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ stage: "assembly" }),
        }),
      ),
    );
  });

  it("n’affiche pas l’étape courante dans le repli en plus du CTA principal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("needs_review", "assembly"),
          recovery_disposition: "manual_only",
        }),
      ),
    );
    renderProduction();

    expect(
      await screen.findByRole("button", { name: "Relancer cette étape" }),
    ).toBeInTheDocument();
    expect(screen.getAllByText("Relancer depuis Assemblage")).toHaveLength(1);
  });

  it.each([
    "bridge_timeout",
    "bridge_server_error",
    "bridge_ui_timeout",
    "bridge_idle_timeout",
    "bridge_total_timeout",
    "conversation_unavailable",
    "conversation_profile_mismatch",
    "conversation_busy",
  ])("décrit %s sans imposer une réconciliation", async (errorCode) => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("failed"),
          error_code: errorCode,
        }),
      ),
    );
    renderProduction();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "L’appel au modèle n’a pas abouti. Le système ne renvoie pas de lui-même une soumission dont l’état est incertain. Si un panneau de réconciliation apparaît, utilisez-le ; sinon, relancer l’étape est possible, et le système ne réémettra jamais de lui-même une soumission incertaine.",
    );
    expect(alert).not.toHaveTextContent("doit être réconciliée");
    expect(alert).not.toHaveTextContent("Réconcilier");
    expect(alert).not.toHaveTextContent("conversation ChatGPT");
  });

  it("n’affiche pas comme lien une URL de source avec un schéma dangereux", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("needs_review"),
          error_code: "extraction_core_source_failed",
          error_details: {
            source_document_id: CORE_DOCUMENT_ID,
            canonical_url: "javascript:alert(1)",
            source_failure_code: "extraction_source_output_invalid",
          },
        }),
      ),
    );
    renderProduction();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("URL non affichable");
    expect(alert.querySelector('a[href^="javascript:"]')).toBeNull();
  });

  it("propose la récupération explicite sans afficher le retry générique", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") {
        return Promise.resolve(
          Response.json({
            production_run_id: "r-1",
            model_run_id: "m-1",
            stage: "extraction",
            pipeline_generation: 3,
            bridge_response_id: "bridge-1",
            submission_state: "submitted_or_unknown",
            phase: "reconciliation",
            text: "# réponse récupérée",
            sha256: "a".repeat(64),
            chars: 19,
            metadata: {},
            visible_available: true,
          }),
        );
      }
      return Promise.resolve(
        Response.json({
          ...status("needs_review"),
          error_code: "model_submission_reconciliation_required",
          reconciliation: {
            production_run_id: "r-1",
            model_run_id: "m-1",
            bridge_response_id: "bridge-1",
            submission_state: "submitted_or_unknown",
            phase: "reconciliation",
            stage: "extraction",
            pipeline_generation: 3,
            output_sha256: null,
            provenance: null,
            visible_available: true,
            batch_id: null,
          },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    renderProduction();
    expect(
      await screen.findByRole("heading", {
        name: "Récupérer la réponse ChatGPT",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Relancer cette étape" }),
    ).toBeNull();
    // No generic retry survives: the earlier-stage escape hatch included.
    expect(
      screen.queryByText("Relancer depuis une étape précédente"),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: /^Relancer depuis / }),
    ).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("un run annulé propose la reprise et non une production isolée", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
      init?.method === "POST"
        ? Promise.resolve(
            Response.json({
              action: "production_resume_requested",
              run_id: "r-1",
              status: "running",
              job_id: "j-1",
              pipeline_generation: 4,
              resume_plan: {
                previous_status: "cancelled",
                resume_from_stage: "extraction",
                reused_artifacts: ["references"],
                model_calls_expected: 2,
              },
            }),
          )
        : Promise.resolve(
            Response.json({
              ...status("failed"),
              status: "cancelled",
              batch_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
              resume_plan: {
                previous_status: "cancelled",
                resume_from_stage: "extraction",
                reused_artifacts: ["references"],
                model_calls_expected: 2,
              },
            }),
          ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderProduction();

    const resume = await screen.findByRole("button", {
      name: "Reprendre la production",
    });
    // The batch no longer sends the analyst back to the edition review.
    expect(
      screen.queryByText(/appartient à une production d’édition/),
    ).toBeNull();
    expect(screen.getByText(/repart de l’étape/)).toHaveTextContent(
      /Extraction/,
    );
    expect(screen.getByText(/repart de l’étape/)).toHaveTextContent(
      /2 appel\(s\) modèle au plus/,
    );

    await user.click(resume);

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        `/api/subjects/${SUBJECT_ID}/production/resume`,
        expect.objectContaining({ method: "POST" }),
      ),
    );
  });

  it("sans plan de reprise, un run annulé d’un lot renvoie vers la revue", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("failed"),
          status: "cancelled",
          batch_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        }),
      ),
    );
    renderProduction();
    expect(
      await screen.findByText(/appartient à une production d’édition/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Relancer la production" }),
    ).toBeNull();
  });

  it("un run annulé hors lot garde la relance standalone", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          Response.json({ ...status("failed"), status: "cancelled" }),
        ),
    );
    renderProduction();
    expect(
      await screen.findByRole("button", { name: "Relancer la production" }),
    ).toBeInTheDocument();
  });

  it("READY affiche un menu avec les six étapes", async () => {
    const readyBase = status("ready", "assembly");
    const ready = {
      ...readyBase,
      stages: Object.fromEntries(
        Object.entries(readyBase.stages).map(([key, value]) => [
          key,
          { ...value, status: "succeeded" },
        ]),
      ),
    };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(ready)));
    renderProduction();
    const select = await screen.findByRole("combobox", {
      name: "Relancer depuis une étape",
    });
    expect(select).toHaveValue("");
    expect(screen.getAllByRole("option")).toHaveLength(8);
  });

  it("la synthèse n’est plus liée à une conversation", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(Response.json(status("ready", "assembly"))),
    );
    renderProduction();
    const references = await screen.findByRole("link", {
      name: "Voir les références",
    });
    expect(references).toHaveAttribute(
      "href",
      `/subjects/${SUBJECT_ID}/production/artifacts/references`,
    );
    expect(
      screen.queryByRole("link", { name: "Voir la recherche" }),
    ).toBeNull();
    expect(
      screen.getByRole("link", { name: "Voir la synthèse" }),
    ).toHaveAttribute(
      "href",
      `/subjects/${SUBJECT_ID}/production/artifacts/synthesis`,
    );
    expect(
      screen
        .getAllByRole("link")
        .filter((link) =>
          link.getAttribute("href")?.includes("#conversations"),
        ),
    ).toHaveLength(0);
  });

  it("RUNNING n’affiche aucune action retry", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(Response.json(status("running"))),
    );
    renderProduction();
    await screen.findByText("TAG-182 et MarkiRAT");
    expect(screen.queryByText("Relancer depuis…")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Relancer cette étape" }),
    ).toBeNull();
  });

  it("RUNNING annule la tentative exacte exposée par le statut", async () => {
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
      init?.method === "POST"
        ? Promise.resolve(
            Response.json({
              action: "cancel",
              run_id: "r-1",
              status: "cancelled",
            }),
          )
        : Promise.resolve(Response.json(status("running"))),
    );
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderProduction();
    await screen.findByText("TAG-182 et MarkiRAT");
    await user.click(screen.getByRole("button", { name: "Annuler" }));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/production/runs/r-1/cancel",
        expect.objectContaining({ method: "POST" }),
      ),
    );
  });

  it("après une relance refetch le nouveau run et reprend le polling", async () => {
    let reads = 0;
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST")
        return Promise.resolve(
          Response.json({ status: "running", pipeline_generation: 4 }),
        );
      reads += 1;
      return Promise.resolve(
        Response.json(
          reads === 1
            ? status("ready", "assembly")
            : { ...status("running"), pipeline_generation: 4 },
        ),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    renderProduction();
    await user.selectOptions(
      await screen.findByRole("combobox", {
        name: "Relancer depuis une étape",
      }),
      "extraction",
    );
    await waitFor(() =>
      expect(screen.getByText("En cours")).toBeInTheDocument(),
    );
    expect(shouldPollProduction("running")).toBe(true);
  });
});

describe("SubjectProduction warnings", () => {
  it("offers manual archive only for exact current archive_manual_content matches", async () => {
    const archivableUrl = "https://example.test/archivable";
    const otherUrl = "https://example.test/other";
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = fetchInputUrl(input);
      if (url.endsWith("/production/repairs")) {
        return Promise.resolve(
          Response.json({
            subject_id: SUBJECT_ID,
            supplemental_source_issues: [
              {
                repair_key: "archive-one",
                collection_id: "collection-one",
                repair_state: "open",
                recommended_action: "archive_manual_content",
                source_url: archivableUrl,
              },
              {
                repair_key: "other-action",
                collection_id: "collection-two",
                repair_state: "open",
                recommended_action: "retry_collection",
                source_url: otherUrl,
              },
            ],
            has_more: false,
          }),
        );
      }
      if (url.endsWith("/production/runs"))
        return Promise.resolve(Response.json([]));
      return Promise.resolve(
        Response.json({
          ...status("ready"),
          warnings: [
            `supplemental_collection_failed:url=${archivableUrl}`,
            `supplemental_collection_failed:url=${otherUrl}`,
          ],
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    renderProduction();

    const action = await screen.findByRole("button", {
      name: "Fournir le contenu",
    });
    expect(action).toBeInTheDocument();
    const archivableWarning = action.closest("li");
    expect(archivableWarning).toHaveTextContent("archivable");
    const otherWarning = screen.getByText("other").closest("li");
    expect(otherWarning).not.toHaveTextContent("Fournir le contenu");
  });

  it("confirms and rebuilds references with resume on a ready run", async () => {
    const user = userEvent.setup();
    const sourceUrl = "https://example.test/archived";
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      void init;
      const url = fetchInputUrl(input);
      if (url.endsWith("/production/repairs/rebuild-references")) {
        return Promise.resolve(
          Response.json({
            references_artifact_id: "references-1",
            changed: true,
            restored_source_count: 1,
            recommended_retry_stage: "extraction",
          }),
        );
      }
      if (url.endsWith("/production/repairs")) {
        return Promise.resolve(
          Response.json({
            subject_id: SUBJECT_ID,
            supplemental_source_issues: [
              {
                repair_key: "rebuild-one",
                collection_id: null,
                repair_state: "open",
                recommended_action: "rebuild_references",
                source_url: sourceUrl,
              },
            ],
            has_more: false,
          }),
        );
      }
      if (url.endsWith("/production/runs"))
        return Promise.resolve(Response.json([]));
      return Promise.resolve(
        Response.json({
          ...status("ready"),
          warnings: [`supplemental_collection_failed:url=${sourceUrl}`],
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    renderProduction();

    await user.click(
      await screen.findByRole("button", {
        name: "Intégrer les sources archivées",
      }),
    );
    expect(
      screen.getByText(
        "La production sera relancée depuis l’extraction : la synthèse et l’enrichissement seront régénérés (appels au modèle). Continuer ?",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Relancer" }));

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([input, init]) =>
            fetchInputUrl(input).endsWith(
              "/production/repairs/rebuild-references",
            ) &&
            init?.method === "POST" &&
            init.body === JSON.stringify({ resume: true }),
        ),
      ).toBe(true),
    );
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Références reconstruites ; la production reprend à l’extraction.",
    );
  });

  it("does not show the rebuild notice for needs_review runs", async () => {
    const sourceUrl = "https://example.test/archived";
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        const url = fetchInputUrl(input);
        if (url.endsWith("/production/repairs")) {
          return Promise.resolve(
            Response.json({
              subject_id: SUBJECT_ID,
              supplemental_source_issues: [
                {
                  repair_key: "rebuild-one",
                  collection_id: null,
                  repair_state: "open",
                  recommended_action: "rebuild_references",
                  source_url: sourceUrl,
                },
              ],
              has_more: false,
            }),
          );
        }
        if (url.endsWith("/production/runs")) {
          return Promise.resolve(Response.json([]));
        }
        return Promise.resolve(
          Response.json({
            ...status("needs_review"),
            warnings: [`supplemental_collection_failed:url=${sourceUrl}`],
          }),
        );
      }),
    );
    renderProduction();

    await screen.findByText("Avertissements non bloquants (1)");
    expect(
      screen.queryByText(/source\(s\) archivée\(s\) en attente d’intégration/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Intégrer les sources archivées" }),
    ).not.toBeInTheDocument();
  });

  it("hides a stale supplemental warning when repairs show no current unarchived source", async () => {
    const staleWarning =
      "supplemental_collection_failed:url=https://example.test/archived-source";
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      const url = fetchInputUrl(input);
      if (url.endsWith("/production/repairs")) {
        return Promise.resolve(
          Response.json({
            subject_id: SUBJECT_ID,
            supplemental_source_issues: [],
            has_more: false,
          }),
        );
      }
      if (url.endsWith("/production/runs")) {
        return Promise.resolve(Response.json([]));
      }
      return Promise.resolve(
        Response.json({ ...status("ready"), warnings: [staleWarning] }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    renderProduction();

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([input]) =>
          fetchInputUrl(input).endsWith("/production/repairs"),
        ),
      ).toBe(true),
    );
    await waitFor(() => {
      expect(
        screen.queryByText("Source supplémentaire non archivée"),
      ).not.toBeInTheDocument();
    });
  });

  it("groups identical generic warning text with occurrence counts", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("ready"),
          warnings: [
            "source_collection_failure",
            "source_collection_failure",
            "source_collection_failure",
            "reference_not_eligible",
            "reference_not_eligible",
          ],
        }),
      ),
    );
    renderProduction();

    expect(
      await screen.findByText("Source collection failure × 3"),
    ).toBeInTheDocument();
    expect(screen.getByText("Reference not eligible × 2")).toBeInTheDocument();
    expect(screen.getAllByText("Source collection failure × 3")).toHaveLength(
      1,
    );
  });

  it("replie le détail par défaut au-delà de cinq avertissements", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("ready"),
          warnings: Array.from(
            { length: 6 },
            () => "source_collection_failure",
          ),
        }),
      ),
    );
    renderProduction();

    const summary = await screen.findByText("Avertissements non bloquants (6)");
    expect(summary.closest("details")).not.toHaveAttribute("open");
  });

  it("signale une source supplémentaire critique comme bloquante pour le routage", async () => {
    const sourceUrl = "https://example.test/critical-source";
    const routing: ProductionRoutingProjection = {
      status: "needs_review",
      publication_kind: null,
      reason_code: "critical_source_inaccessible",
      policy_version: "v1",
      confirmed_ioc_count: 0,
      contextual_ioc_count: 0,
      ambiguous_ioc_count: 0,
      extraction_verification_state: "needs_review",
      sources: [
        {
          source_id: "source-1",
          source_url: sourceUrl,
          failure_code: "source_collection_failed",
          tier: "critical",
          criticality: "critical",
          criticality_reason: "Required source",
          policy_version: "v1",
        },
      ],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        Response.json({
          ...status("ready"),
          warnings: [`supplemental_collection_failed:url=${sourceUrl}`],
        }),
      ),
    );
    renderProduction(routing);

    expect(
      await screen.findByText(
        "Cette source n’a pas pu être collectée et bloque le routage : voir « Sources bloquant le routage ».",
      ),
    ).toBeInTheDocument();
  });
});

it("polls only queued and running", () => {
  expect(shouldPollProduction("queued")).toBe(true);
  expect(shouldPollProduction("running")).toBe(true);
  expect(shouldPollProduction("ready")).toBe(false);
  expect(shouldPollProduction("failed")).toBe(false);
});
